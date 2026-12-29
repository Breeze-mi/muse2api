"""muse2api — 把 Muse(muse.ai) 网页免费账号的对话/生图/生视频额度反代成 API。

OpenAI 兼容:
  POST /v1/chat/completions          （文本 / 代码问答，支持 stream，不支持结构化工具调用）
  POST /v1/images/generations
  POST /v1/videos  +  GET /v1/videos/{task_id}
  GET  /v1/models
  GET  /v1/media/{name}

管理（前端账号池管理页面在 GET /）:
  GET    /admin/status
  GET    /admin/accounts
  POST   /admin/accounts            （单条 / 批量文本 / 批量数组）
  PATCH  /admin/accounts/{id}       （改标签、启用/禁用）
  DELETE /admin/accounts/{id}
  POST   /admin/accounts/{id}/test  （真实打开 muse.ai 验证会话是否有效）
  POST   /admin/accounts/{id}/relogin
  GET    /admin/tasks               （任务记录）
  DELETE /admin/tasks/{id}  |  POST /admin/tasks/clear
  GET    /admin/media  |  POST /admin/media/delete  |  DELETE /admin/media/{name}
  GET    /admin/extension           （浏览器扩展 zip，用来取 cookie）
  GET    /admin/cookie-helper       （命令行取 cookie 脚本，进阶）
"""
from __future__ import annotations

from typing import Any, Literal
from urllib.parse import quote

import asyncio
import copy
from contextlib import contextmanager
import base64
import collections
import binascii
import io
import hashlib
import json
import logging
import os
import secrets
import tempfile
import re
import queue
import threading
import time
import uuid
import zipfile

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               Response, StreamingResponse)
from pydantic import model_validator, BaseModel, Field, SecretStr, field_validator, ValidationError

from config import API_KEY_FROM_ENV, CFG
from engine import (ESSENTIAL_COOKIES, MAX_REFERENCE_IMAGE_BYTES,
                    MAX_REFERENCE_IMAGES, MAX_REFERENCE_TOTAL_BYTES,
                    REFERENCE_MIME_EXT, MuseAttachmentRejectedError, MuseAuthError,
                    MuseEngine, MuseGenerationError,
                    MuseModelRefusalError, RefImageSafetyError, reference_kind)
from engine import MuseDeliveryError, MuseProxyError, MuseQuotaExhaustedError, MuseServiceBusyError, MuseSessionUnavailable
import shutil
from store import (
    TaskRunningError,
    EPHEMERAL_AUTH_COOKIES,
    Store,
    account_expiry,
    clean_auth_cookies,
    min_expiry,
    needs_one_tap_renewal,
)
from generation_timing import QueuePolicy, QueueSettings, TaskTiming
from proxy import normalize_server, request_proxy_context, split_proxy_url
from thumbnails import (VIDEO_FORMATS, ThumbnailUnavailable, clear_thumbnail,
                        source_version, video_thumbnail)

import sys
log = logging.getLogger("muse2api")

# Muse media-backend outages ("视频服务过载（503）") are retried; see _run_generation_locked.
BUSY_RETRIES = max(0, int(os.environ.get("MUSE2API_BUSY_RETRIES", "3")))
QUOTA_RETRIES = max(1, int(os.environ.get("MUSE2API_QUOTA_RETRIES", "4")))
DELIVERY_RETRIES = max(0, int(os.environ.get("MUSE2API_DELIVERY_RETRIES", "1")))
BUSY_RETRY_DELAY = max(0.0, float(os.environ.get("MUSE2API_BUSY_RETRY_DELAY", "20")))
BUSY_RETRY_MIN_REMAINING = max(0.0, float(os.environ.get("MUSE2API_BUSY_RETRY_MIN_REMAINING", "180")))
# While muse.ai is overloaded a failed video turn costs 6-7 minutes before it says so.
# For a while after any overload reply, video tasks run on two accounts at once and the
# first finished video wins; the other attempt is cancelled.
VIDEO_HEDGE = os.environ.get("MUSE2API_VIDEO_HEDGE", "1") != "0"
VIDEO_HEDGE_WINDOW = max(0.0, float(os.environ.get("MUSE2API_VIDEO_HEDGE_WINDOW", "1200")))
VIDEO_HEDGE_LEASE_TIMEOUT = max(0.1, float(os.environ.get("MUSE2API_VIDEO_HEDGE_LEASE_TIMEOUT", "5")))
_OVERLOAD_LOCK = threading.Lock()
_last_overload = 0.0


def _note_overload():
    global _last_overload
    with _OVERLOAD_LOCK:
        _last_overload = time.monotonic()


def _overload_recent() -> bool:
    with _OVERLOAD_LOCK:
        return _last_overload > 0 and time.monotonic() - _last_overload <= VIDEO_HEDGE_WINDOW


def _seed_overload_from_tasks(tasks, now: float | None = None):
    """After a restart, remember an outage that recent tasks already ran into."""
    global _last_overload
    now = time.time() if now is None else now
    newest = 0.0
    for task in tasks:
        text = f"{task.get('error') or ''} {task.get('last_error') or ''}"
        if "媒体服务暂时不可用" not in text:
            continue
        try:
            newest = max(newest, float(task.get("updated_at") or 0))
        except (TypeError, ValueError):
            continue
    age = now - newest
    if newest and 0 <= age <= VIDEO_HEDGE_WINDOW:
        with _OVERLOAD_LOCK:
            _last_overload = max(_last_overload, time.monotonic() - age)
        return True
    return False


class MuseCancelledError(MuseGenerationError):
    """The parallel attempt was stopped because the other one already delivered."""
log.setLevel(logging.INFO)
if not log.handlers:
    _h = logging.StreamHandler(sys.stdout)
    _h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    log.addHandler(_h)

CFG.ensure_dirs()
app = FastAPI(title="muse2api", version="1.6.12")


class RequestTraceMiddleware:
    """Tag requests without consuming their bodies or buffering SSE responses."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        raw = next((value for key, value in scope.get("headers", []) if key.lower() == b"x-request-id"), b"")
        try:
            incoming = raw.decode("ascii")
        except UnicodeDecodeError:
            incoming = ""
        request_id = incoming if re.fullmatch(r"[A-Za-z0-9._:-]{1,80}", incoming) else uuid.uuid4().hex
        scope.setdefault("state", {})["request_id"] = request_id
        method = scope.get("method", "")
        path = scope.get("path", "").replace("\r", "\\r").replace("\n", "\\n")
        started = time.monotonic()
        status = None
        log.info("HTTP request_id=%s %s %s started", request_id, method, path)

        async def traced_send(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message = {**message, "headers": [
                    (key, value) for key, value in message.get("headers", []) if key.lower() != b"x-request-id"
                ] + [(b"x-request-id", request_id.encode("ascii"))]}
            await send(message)

        try:
            await self.app(scope, receive, traced_send)
        except Exception:
            if status is None:
                status = 500
            raise
        finally:
            log.info("HTTP request_id=%s %s %s status=%s elapsed=%.2fs", request_id, method,
                     path, status if status is not None else "disconnected", time.monotonic()-started)


def _normalize_json_encoding(body: bytes) -> tuple[bytes, str | None]:
    """Keep valid standard JSON unchanged; accept strictly decodable Windows Chinese JSON."""
    try:
        body.decode("utf-8")
    except UnicodeDecodeError:
        try:
            json.loads(body)  # Preserve standard UTF-16/32 JSON, including BOMs.
            return body, None
        except (UnicodeError, ValueError, RecursionError):
            pass
        try:
            text = body.decode("gb18030")
            json.loads(text)
        except (UnicodeError, ValueError, RecursionError):
            return body, None
        return text.encode("utf-8"), "gb18030"
    return body, None


class JSONRequestEncodingMiddleware:
    """Normalize only JSON input; relay multipart bodies and SSE output unchanged."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        headers = dict(scope.get("headers", []))
        mime = headers.get(b"content-type", b"").split(b";", 1)[0].strip().lower()
        if (scope["type"] != "http" or not scope.get("path", "").startswith("/v1/")
                or scope.get("method") not in ("POST", "PUT", "PATCH")
                or (mime and mime != b"application/json" and not mime.endswith(b"+json"))
                or headers.get(b"content-encoding", b"identity").lower() != b"identity"):
            return await self.app(scope, receive, send)
        messages, chunks = [], []
        encoding = None
        while True:
            message = await receive()
            messages.append(message)
            if message["type"] != "http.request":
                break  # Replay a disconnect; incomplete input never starts generation.
            chunks.append(message.get("body", b""))
            if not message.get("more_body", False):
                body, encoding = _normalize_json_encoding(b"".join(chunks))
                if encoding:
                    scope = {**scope, "headers": [
                        (k, v) for k, v in scope.get("headers", [])
                        if k.lower() not in (b"content-length", b"content-type", b"transfer-encoding")
                    ] + [(b"content-length", str(len(body)).encode("ascii")),
                         (b"content-type", (mime or b"application/json") + b"; charset=utf-8")]}
                    scope.setdefault("state", {})["request_encoding"] = encoding
                    messages = [{"type": "http.request", "body": body, "more_body": False}]
                    log.info("JSON request_id=%s normalized encoding=%s", scope.get("state", {}).get("request_id", ""), encoding)
                break
        replay = collections.deque(messages)
        messages.clear()
        chunks.clear()
        body = None  # Do not retain a duplicate large reference-image JSON buffer.

        async def replay_receive():
            return replay.popleft() if replay else await receive()

        async def encoding_send(message):
            if encoding and message["type"] == "http.response.start":
                message = {**message, "headers": message.get("headers", []) + [
                    (b"x-muse2api-request-encoding", encoding.encode("ascii"))]}
            await send(message)

        await self.app(scope, replay_receive, encoding_send)

# Cookie 助手脚本从 muse.ai 页面发起导入请求，需要放行该来源；
# 浏览器扩展从 chrome-extension:// 发起，也一并放行。
#
# 这里直接放行所有来源：本服务用 Bearer Key 鉴权、不依赖 Cookie，
# 放行来源不会带来越权风险；反之如果把来源限死，浏览器端的智能体
# （Open WebUI / LobeChat / 各种 Web 客户端）会被 CORS 拦住用不了。
_origins = [o.strip() for o in (CFG.cors_origins or "").split(",") if o.strip()]
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402

app.add_middleware(CORSMiddleware,
                   allow_origins=["*"],
                   allow_methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
                   allow_headers=["*"],
                   expose_headers=["*"],
                   max_age=600)
app.add_middleware(JSONRequestEncodingMiddleware)
app.add_middleware(RequestTraceMiddleware)

store = Store(CFG)
engine = MuseEngine(CFG)
engine.proxy_resolver = lambda aid: (store.get_account(aid) or {}).get("proxy")


class ConcurrencyLock:
    """多账号并发调度锁。
    由 CFG.max_concurrency 限制最大并发槽位；
    同时提供与标准 Lock 兼容的 acquire / release / locked 接口，
    确保向下兼容历史单锁断言与管理端操作。"""
    def __init__(self, limit: int = 2):
        self.limit = max(1, limit)
        self._sem = threading.Semaphore(self.limit)
        self._count_lock = threading.Lock()
        self._active_count = 0

    def acquire(self, blocking: bool = True, timeout: float | None = -1) -> bool:
        if timeout is None:
            timeout = -1
        if timeout < 0:
            ok = self._sem.acquire(blocking=blocking)
        else:
            ok = self._sem.acquire(blocking=blocking, timeout=timeout)
        if ok:
            with self._count_lock:
                self._active_count += 1
        return ok

    def release(self):
        with self._count_lock:
            if self._active_count > 0:
                self._active_count -= 1
        self._sem.release()

    def locked(self) -> bool:
        with self._count_lock:
            return self._active_count > 0

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.release()


class AccountPoolManager:
    """账号并发冲突管理器：确保同一账号不会同时被两个并发任务操作，多账号则并行执行。"""
    def __init__(self, store_instance):
        self.store = store_instance
        self.busy_accounts: set[str] = set()
        self.lease_info: dict[str, dict] = {}
        self.cond = threading.Condition()

    def acquire(self, account_id: str | None = None, preferred_id: str | None = None,
                rotate: bool = True, force_rotate: bool = False,
                timeout: float | None = 60.0, record_use: bool = True,
                kind: str | None = None, extra_exclude: set[str] | None = None,
                avoid_proxies: set[str] | None = None) -> dict:
        deadline = None if timeout is None else time.monotonic() + timeout
        extra = set(extra_exclude or ())
        with self.cond:
            while True:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise MuseGenerationError("等待空闲账号超时，当前所有账号均处于繁忙中")

                if account_id:
                    acc = self.store.get_account(account_id)
                    if not acc or not acc.get("enabled", True):
                        raise MuseAuthError(f"指定账号 {account_id} 不存在或已禁用")
                    if kind == "video" and self.store.is_video_cooling(acc):
                        raise MuseQuotaExhaustedError("指定账号的视频处于冷却中，请稍后再试")
                    if account_id not in self.busy_accounts:
                        self.busy_accounts.add(account_id)
                        self.lease_info[account_id] = {"kind": kind or "chat", "started_at": time.time()}
                        return acc
                else:
                    excl = self.busy_accounts | extra
                    pref = preferred_id if preferred_id not in excl else None
                    pick_kw = dict(
                        preferred_id=pref,
                        rotate=rotate,
                        force_rotate=force_rotate,
                        exclude_ids=excl,
                        record_use=record_use,
                    )
                    if kind is not None:
                        pick_kw["kind"] = kind
                    if avoid_proxies:
                        pick_kw["avoid_proxies"] = avoid_proxies
                    acc = self.store.pick_account(**pick_kw)
                    if acc:
                        self.busy_accounts.add(acc["id"])
                        self.lease_info[acc["id"]] = {"kind": kind or "chat", "started_at": time.time()}
                        return acc

                live = [a for a in self.store.accounts if a.get("enabled", True) and a.get("cookies")]
                if not live:
                    raise MuseAuthError("没有可用账号，请先在管理页面导入 cookie")
                # Busy leases may free up; IDs excluded for this attempt never will.
                if not account_id and extra and all(a["id"] in extra for a in live):
                    raise MuseGenerationError("本次任务没有其他可用账号")
                if not account_id and kind == "video" and not self.store.has_non_cooling_video_account(extra):
                    earliest = self.store.earliest_video_cooldown(extra)
                    if earliest and earliest > int(time.time()):
                        now_s = int(time.time())
                        left = max(60, earliest - now_s)
                        wake = self.store.format_cooldown_wake(earliest, now_s)
                        if left >= 86400:
                            days = round(left / 86400, 1)
                            span = f"约 {days} 天后"
                        elif left >= 3600:
                            hrs = round(left / 3600, 1)
                            span = f"约 {hrs} 小时后"
                        else:
                            mins = max(1, int(left / 60))
                            span = f"约 {mins} 分钟后"
                        raise MuseQuotaExhaustedError(
                            f"当前可用账号的视频额度均在冷却中，最早{span}（{wake}）可重试，实际额度以 Muse 为准"
                        )
                    raise MuseQuotaExhaustedError("暂无未冷却的可用视频账号，请稍后再试或导入新账号")

                self.cond.wait(timeout=0.5 if remaining is None else min(remaining, 0.5))

    def release(self, account_id: str | None):
        if not account_id:
            return
        with self.cond:
            self.busy_accounts.discard(account_id)
            self.lease_info.pop(account_id, None)
            self.cond.notify_all()


GEN_LOCK = ConcurrencyLock(limit=CFG.max_concurrency)
ACCOUNT_POOL = AccountPoolManager(store)
IMAGE_TASK_LOCK = threading.Lock()
VIDEO_TASK_LOCK = threading.Lock()
QUEUE_POLICY = QueuePolicy(os.path.join(CFG.data_dir, "generation-queue.json"))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _bind_account_proxy(account: dict):
    """Pin the selected account's route for the whole operation, including retries."""
    if hasattr(engine, "_ensure_local"):
        engine._ensure_local().proxy_snapshot = copy.deepcopy(account.get("proxy")) or None


def _clear_account_proxy():
    if hasattr(engine, "_ensure_local"):
        local = engine._ensure_local()
        if hasattr(local, "proxy_snapshot"):
            del local.proxy_snapshot


def _account_proxy(account: dict):
    if hasattr(engine, "_ensure_local"):
        local = engine._ensure_local()
        if hasattr(local, "proxy_snapshot"):
            return local.proxy_snapshot
    return account.get("proxy")


@contextmanager
def _account_operation(aid: str):
    """Maintenance and settings share the same account lease as generation."""
    with ACCOUNT_POOL.cond:
        account = store.get_account(aid)
        if not account:
            raise HTTPException(404, "账号不存在")
        if aid in ACCOUNT_POOL.busy_accounts:
            raise HTTPException(409, "账号正在执行任务或检测，请稍后再试")
        ACCOUNT_POOL.busy_accounts.add(aid)
        ACCOUNT_POOL.lease_info[aid] = {"kind": "maintenance", "started_at": time.time()}
        account = copy.deepcopy(account)
    try:
        _bind_account_proxy(account)
        yield account
    finally:
        try:
            engine.close_current_page()
        finally:
            _clear_account_proxy()
            ACCOUNT_POOL.release(aid)


# ------------------------- OpenAI 风格的错误响应 -------------------------
# 各类智能体基本都按 OpenAI 的 {"error": {"message": ...}} 取错误信息；
# FastAPI 默认返回的是 {"detail": ...}，客户端会读不到原因、只显示"未知错误"。
# 所以 /v1/* 统一转成 OpenAI 格式，管理接口保持原样（前端依赖 detail）。
def _err_type(status: int) -> str:
    if status == 401:
        return "authentication_error"
    if status == 403:
        return "permission_error"
    if status == 404:
        return "not_found_error"
    if status == 429:
        return "rate_limit_error"
    if status >= 500:
        return "server_error"
    return "invalid_request_error"


@app.exception_handler(StarletteHTTPException)
async def _http_exc(request: Request, exc: HTTPException):
    if request.url.path.startswith("/v1/"):
        message = str(exc.detail)
        code = str(exc.status_code)
        if exc.status_code == 400 and isinstance(exc.__cause__, UnicodeDecodeError):
            message = ("JSON 请求体无法按 UTF-8 或 GBK/GB18030 解析，可能编码未知或内容已损坏。Windows/Git Bash 可用 "
                       "--data-binary @request.json 发送 UTF-8 文件，或将中文写成 Unicode 转义。")
            code = "invalid_json_encoding"
        elif exc.status_code == 400 and message == "There was an error parsing the body":
            message = "请求体解析失败，请检查 JSON/表单格式与 Content-Type。JSON 请使用 UTF-8 编码。"
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"message": message,
                               "type": _err_type(exc.status_code),
                               "param": None, "code": code}},
            headers=getattr(exc, "headers", None))
    return JSONResponse(status_code=exc.status_code,
                        content={"detail": exc.detail},
                        headers=getattr(exc, "headers", None))


@app.exception_handler(RequestValidationError)
@app.exception_handler(ValidationError)
async def _validation_exc(request: Request, exc: RequestValidationError):
    # Never echo user-supplied proxy credentials in validation errors.
    errors = [{k: v for k, v in error.items() if k not in ("input", "ctx")}
              for error in exc.errors()]
    if request.url.path.startswith("/v1/"):
        return JSONResponse(status_code=400, content={"error": {
            "message": "请求参数校验失败：" + str(errors)[:400],
            "type": "invalid_request_error", "param": None, "code": "invalid_request"}})
    return JSONResponse(status_code=422, content={"detail": errors})


@app.exception_handler(Exception)
async def _unhandled_exc(request: Request, exc: Exception):
    log.error("Unhandled request error at %s: %s", request.url.path, type(exc).__name__)
    if request.url.path.startswith("/v1/"):
        return JSONResponse(status_code=500, headers={"X-Request-ID": getattr(request.state, "request_id", uuid.uuid4().hex)}, content={"error": {
            "message": "内部错误，请检查服务日志", "type": "server_error",
            "param": None, "code": "internal_error"}})
    return JSONResponse(status_code=500, headers={"X-Request-ID": getattr(request.state, "request_id", uuid.uuid4().hex)},
                        content={"detail": "内部错误，请检查服务日志"})

MODELS = [
    {"id": "muse-spark", "object": "model", "owned_by": "muse",
     "description": "Muse Spark —— 文本 / 代码对话（网页免费额度，支持流式）"},
    {"id": "muse-image", "object": "model", "owned_by": "muse",
     "description": "Muse Image —— 文生图 / 图像编辑（网页免费额度）"},
    {"id": "muse-video", "object": "model", "owned_by": "muse",
     "description": "Muse Video —— 文生视频 / 图生视频（网页免费额度）"},
    # Meta 2026-12-16 发布的新一代模型（官方 API 名）。网页按 agent 自动路由，
    # 这两个名字与 muse-image / muse-video 走同一条网页通道，方便按官方模型名配置的客户端直接用。
    {"id": "muse-image-2.0", "object": "model", "owned_by": "muse",
     "description": "Muse Image 2 —— 文生图 / 多图参考编辑，文字渲染更好（网页自动路由，等同 muse-image）"},
    {"id": "muse-video-2.0", "object": "model", "owned_by": "muse",
     "description": "Muse Video 2 —— 4–30 秒、6 种画幅、原生音画同步，支持视频编辑 / 续拍（网页自动路由，等同 muse-video）"},
]

# 下游（Codex / Cline / 各种客户端）习惯按 OpenAI、Anthropic 的名字传模型，
# 这里统一映射到 muse 的真实能力上。
#
# 说明：muse.ai 网页是自动路由的 agent，对外**没有可枚举的模型清单**，
# 能稳定调用的就是三条真实能力 —— Muse Spark（语言/代码）、
# Muse Image（生图）、Muse Video（生视频）。别名只是让下游不用改配置。
MODEL_ALIASES = {
    # ---- 文本 / 代码 → muse-spark ----
    "muse-text": "muse-spark", "muse-chat": "muse-spark", "muse-llm": "muse-spark",
    "koda": "muse-spark",
    "gpt-3.5-turbo": "muse-spark", "gpt-4": "muse-spark", "gpt-4-turbo": "muse-spark",
    "gpt-4o": "muse-spark", "gpt-4o-mini": "muse-spark", "gpt-4.1": "muse-spark",
    "gpt-4.1-mini": "muse-spark", "gpt-5": "muse-spark", "gpt-5-codex": "muse-spark",
    "o1": "muse-spark", "o1-mini": "muse-spark", "o3": "muse-spark",
    "o3-mini": "muse-spark", "o4-mini": "muse-spark",
    "codex": "muse-spark", "codex-mini-latest": "muse-spark",
    "claude-3-5-sonnet": "muse-spark", "claude-3-5-sonnet-latest": "muse-spark",
    "claude-3-7-sonnet": "muse-spark", "claude-sonnet-4": "muse-spark",
    "claude-opus-4": "muse-spark", "claude-3-opus": "muse-spark",
    "claude-3-haiku": "muse-spark",
    "deepseek-chat": "muse-spark", "deepseek-coder": "muse-spark",
    "deepseek-reasoner": "muse-spark", "qwen-coder": "muse-spark",
    "gemini-2.5-pro": "muse-spark", "gemini-2.5-flash": "muse-spark",
    # ---- 生图 → muse-image ----
    "muse-img": "muse-image", "dall-e": "muse-image", "dall-e-3": "muse-image",
    "gpt-image-1": "muse-image", "flux": "muse-image", "midjourney": "muse-image",
    "muse-image-2": "muse-image", "muse-image-2.0": "muse-image", "muse-image2": "muse-image",
    # ---- 生视频 → muse-video ----
    "muse-vid": "muse-video", "muse-videos": "muse-video",
    "muse-video-2": "muse-video", "muse-video-2.0": "muse-video", "muse-video2": "muse-video",
    "sora": "muse-video", "sora-2": "muse-video", "veo": "muse-video",
    "veo-3": "muse-video", "kling": "muse-video", "runway": "muse-video",
}


def resolve_model(name: str | None, default: str = "muse-image") -> str:
    n = (name or "").strip().lower()
    return MODEL_ALIASES.get(n, n or default)


# ------------------------- 鉴权 -------------------------
def auth(authorization: str | None = Header(default=None),
         x_api_key: str | None = Header(default=None, alias="x-api-key")):
    if not CFG.api_key:
        return True
    token = ""
    if x_api_key and x_api_key.strip():
        token = x_api_key.strip()
    elif authorization and authorization.lower().startswith("bearer "):
        parts = authorization.split(None, 1)
        token = parts[1].strip() if len(parts) > 1 else ""
    if not token or token != CFG.api_key:
        raise HTTPException(401, "API key 无效或缺失 (需提供 x-api-key 或 Authorization: Bearer)")
    return True


# ------------------------- 请求模型 -------------------------

def _persist_session_cookies(acc_id: str, cookies: dict, cookies_exp: dict | None) -> None:
    """Merge cookies rotated by muse.ai into storage without confirming the session."""
    acc = store.get_account(acc_id)
    if not acc or not cookies:
        return
    merged_raw = {**(acc.get("cookies") or {}), **{k: v for k, v in cookies.items() if v}}
    exps_raw = {**(acc.get("cookies_exp") or {}),
                **{k: v for k, v in (cookies_exp or {}).items() if v}}
    merged, exps = clean_auth_cookies(merged_raw, exps_raw)
    if merged == (acc.get("cookies") or {}) and exps == (acc.get("cookies_exp") or {}):
        return
    # synced_at / last_keepalive mean "session confirmed"; rotation alone does not.
    store.update_account(acc_id, cookies=merged, cookies_exp=exps)


engine.cookie_sink = _persist_session_cookies


def _renew_and_persist(acc_id: str, wake_vm: bool = True, force: bool = False) -> dict | None:
    """调用双层静默续签（One-Tap 30d 免密续签 + /api/session 48h VM 续签）并写回 store。
    近期（10分钟内）已续签、状态正常且无需 One-Tap 续签的账号直接复用。"""
    acc = store.get_account(acc_id)
    if not acc or not acc.get("cookies"):
        return acc
    now = time.time()
    last_sync = max(
        int(acc.get("synced_at") or 0),
        int(acc.get("last_keepalive") or 0),
        int(engine._last_http_renew.get(acc_id, 0)),
    )
    if (not force and acc.get("ok") is True and (now - last_sync) < 600
            and not needs_one_tap_renewal(acc["cookies"], acc.get("cookies_exp"), now)):
        engine._last_http_renew[acc_id] = last_sync
        return acc
    try:
        res = engine.renew_session_http(acc["cookies"], acc.get("cookies_exp"), wake_vm=wake_vm,
                                        **({"proxy": _account_proxy(acc)} if _account_proxy(acc) else {}))
        engine._last_http_renew[acc_id] = now
        if res.get("cookies"):
            store.update_account(acc_id, cookies=res["cookies"],
                                 cookies_exp=res.get("cookies_exp"),
                                 ok=True if res.get("ok") else acc.get("ok"),
                                 synced_at=int(now))
            ot_tag = " · 免密续签30天" if res.get("one_tap_renewed") else ""
            store.touch_keepalive(acc_id, True, f"会话正常{ot_tag} (VM: {res.get('vm_state') or 'RUNNING'})")
    except MuseAuthError as exc:
        store.mark(acc_id, False, str(exc))
        raise
    except MuseProxyError:
        raise
    except MuseSessionUnavailable as exc:
        _persist_session_cookies(acc_id, exc.cookies, exc.cookies_exp)
        # The page load right after must not renew again with the pre-rotation cookie.
        engine._last_http_renew[acc_id] = now
        log.warning("HTTP 预续签账号 %s 未分配工作区%s: %s", acc_id,
                    "（已保存轮换后的 cookie）" if exc.rotated else "", exc)
    except Exception as exc:
        log.warning("HTTP 预续签账号 %s 异常: %s", acc_id, exc)
    return store.get_account(acc_id)


def safe_chat_stream(cookies: dict, prompt: str, expires: dict | None,
                     timeout: int, account_id: str | None,
                     reference_images: list[str] | None = None, heartbeat_interval: float = 0):
    """Acquire a generation slot before the account lease; release both after cleanup."""
    import queue
    q = queue.Queue(maxsize=100)
    stop_event = threading.Event()

    def emit(kind, value):
        # A disconnected consumer cannot drain a full queue. Do not strand the
        # worker holding an account lease and a generation slot.
        while not stop_event.is_set():
            try:
                q.put((kind, value), timeout=0.1)
                return True
            except queue.Full:
                continue
        return False

    def worker():
        cur_id = account_id
        cur_cookies = cookies
        cur_exp = expires
        last_exc = None
        leased_id = None
        slot_acquired = False
        queue_budget = QUEUE_POLICY.settings()["queue_timeout"]
        queued = 0.0
        deadline = None

        def lease(**kwargs):
            nonlocal queued, deadline
            remaining = max(.001, queue_budget - queued) if queue_budget else None
            started = time.monotonic()
            try:
                return ACCOUNT_POOL.acquire(timeout=remaining, **kwargs)
            finally:
                waited = time.monotonic() - started
                queued += waited
                if deadline is not None:
                    deadline += waited

        try:
            queue_started = time.monotonic()
            slot_acquired = GEN_LOCK.acquire(timeout=queue_budget or None)
            queued += time.monotonic() - queue_started
            if not slot_acquired:
                emit("error", MuseGenerationError("等待对话并发槽位超时"))
                return
            for attempt in range(2):
                if stop_event.is_set():
                    return
                if attempt > 0:
                    if leased_id:
                        ACCOUNT_POOL.release(leased_id)
                        leased_id = None
                    try:
                        alt = lease(rotate=True, force_rotate=True)
                    except Exception:
                        break
                    if not alt or alt["id"] == cur_id:
                        if alt:
                            leased_id = alt["id"]
                        break
                    cur_id = alt["id"]
                    leased_id = cur_id
                    cur_cookies = alt["cookies"]
                    cur_exp = alt.get("cookies_exp")
                    log.info("【对话自动切号】切换到备用账号 %s (%s) 重试...", alt.get("label"), cur_id)
                elif cur_id:
                    lease(account_id=cur_id)
                    leased_id = cur_id

                if deadline is None:
                    deadline = time.monotonic() + timeout
                yielded = False
                try:
                    if cur_id:
                        _bind_account_proxy(store.get_account(cur_id) or {})
                        refreshed = _renew_and_persist(cur_id, wake_vm=True, force=(attempt > 0))
                        if refreshed:
                            cur_cookies = refreshed["cookies"]
                            cur_exp = refreshed.get("cookies_exp")
                    if stop_event.is_set():
                        return
                    engine.start()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise MuseGenerationError("对话生成时限已到（不含排队时间）")
                    for chunk in engine.chat_stream(
                        cur_cookies, prompt, cur_exp, remaining,
                        account_id=cur_id, stop_event=stop_event,
                        reference_images=reference_images
                    ):
                        yielded = True
                        if not emit("data", chunk):
                            return
                        if stop_event.is_set():
                            return
                    if cur_id:
                        store.mark(cur_id, True, "")
                        _sync_cookies(cur_id)
                    return
                except MuseAuthError as exc:
                    last_exc = exc
                    if cur_id:
                        store.mark(cur_id, False, str(exc))
                    engine.close_current_page()
                    if yielded:
                        break
                except Exception as exc:
                    last_exc = exc
                    try:
                        engine.reset_thread()
                    except Exception:
                        pass
                    if yielded:
                        break
            if last_exc is not None:
                emit("error", last_exc)
        except Exception as exc:
            emit("error", exc)
        finally:
            try:
                if leased_id:
                    ACCOUNT_POOL.release(leased_id)
                engine.close_current_page()
            except Exception as exc:
                log.warning("对话清理失败: %s", type(exc).__name__)
            finally:
                try:
                    _clear_account_proxy()
                finally:
                    if slot_acquired:
                        GEN_LOCK.release()
                    emit("done", None)

    threading.Thread(target=worker, daemon=True).start()

    try:
        while True:
            try:
                kind, val = q.get(timeout=heartbeat_interval if heartbeat_interval > 0 else None)
            except queue.Empty:
                yield None  # The SSE caller sends a comment, never an output token.
                continue
            if kind == "data":
                yield val
            elif kind == "error":
                raise val
            else:
                break
    finally:
        stop_event.set()


class MediaThreadRequest(BaseModel):
    account_id: str | None = None
    thread_id: str | None = None
    previous_task_id: str | None = None


def _generation_thread_options(req: MediaThreadRequest) -> dict:
    account_id, thread_id = req.account_id, req.thread_id
    if req.previous_task_id:
        if thread_id:
            raise HTTPException(400, "previous_task_id 和 thread_id 只能选择一个")
        task = store.get_task(req.previous_task_id)
        if not task or task.get("kind") not in ("image", "video"):
            raise HTTPException(404, "上次生成任务不存在")
        if task.get("status") != "completed":
            raise HTTPException(409, "只能继续已完成任务的旁聊")
        if account_id and account_id != task.get("account"):
            raise HTTPException(400, "所选账号与上次任务的账号不一致")
        account_id, thread_id = task.get("account"), task.get("thread_id")
        if not account_id or not thread_id:
            raise HTTPException(400, "该任务没有旁聊信息，请指定已有旁聊链接和所属账号")
    if thread_id:
        try:
            thread_id = MuseEngine.normalize_thread_id(thread_id)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if not account_id:
            raise HTTPException(400, "继续已有旁聊需要指定所属账号 account_id")
    if account_id:
        acc = store.get_account(account_id)
        if not acc or not acc.get("enabled", True) or not acc.get("cookies"):
            raise HTTPException(400, "指定账号不存在、已禁用或未导入登录态")
    return {k: v for k, v in {"account_id": account_id, "thread_id": thread_id}.items() if v}


class ImageRequest(MediaThreadRequest):
    prompt: str
    model: str = "muse-image"
    n: int = Field(default=1, description="保留旧兼容行为；Muse 网页每次实际返回一张图片，n 不控制参考图数量")
    size: str | None = None
    aspect_ratio: str | None = None
    response_format: Literal["url", "b64_json"] = "url"
    timeout: int | None = Field(default=None, ge=1, le=86400)
    extra: str | None = None
    image: Any = None
    images: list | None = None
    videos: list | None = None
    audios: list | None = None
    files: list | None = None
    reference_image: str | None = None
    async_: bool = Field(False, alias="async")
    stream: bool = False

    @field_validator("prompt")
    @classmethod
    def nonempty_prompt(cls, value):
        if not value.strip():
            raise ValueError("prompt 不能为空")
        return value

    @field_validator("stream")
    @classmethod
    def no_media_stream(cls, value):
        if value:
            raise ValueError("目前不支持图片流式响应，请使用 /v1/images/tasks 查询进度")
        return value


class VideoRequest(MediaThreadRequest):
    prompt: str
    model: str = "muse-video"
    duration: int | None = None
    seconds: str | int | None = Field(default=None, description="接受数字字符串或整数；Muse 时长按 4–30 秒自动收紧")
    # edit：按要求修改参考视频（不续拍）；extend：接着参考视频结尾往下拍；不填按描述自动判断
    video_mode: str | None = None
    size: str | None = None
    aspect_ratio: str | None = None
    resolution: str | None = None
    timeout: int | None = Field(default=None, ge=1, le=86400)
    extra: str | None = None
    image: Any = None
    images: list | None = None
    videos: list | None = None
    audios: list | None = None
    files: list | None = None
    image_url: Any = None
    reference_image: str | None = None
    input_reference: Any = None

    @field_validator("prompt")
    @classmethod
    def nonempty_prompt(cls, value):
        if not value.strip():
            raise ValueError("prompt 不能为空")
        return value

    @field_validator("seconds", mode="before")
    @classmethod
    def numeric_seconds(cls, value):
        if value is not None and (isinstance(value, bool) or not re.fullmatch(r"[0-9]+", str(value).strip()) or int(value) < 1):
            raise ValueError("seconds 必须是正整数或对应的数字字符串")
        return value


class ChatMessage(BaseModel):
    role: str
    content: str | list | None = None
    name: str | None = None
    tool_call_id: str | None = None
    tool_calls: list | None = None


class ChatRequest(BaseModel):
    """OpenAI Chat Completions 请求。

    对第三方客户端要尽量宽松：不认识字段一律忽略（Pydantic 默认行为），
    只挑我们真正用得上的读 —— 否则各种智能体各传各的参数就会 422。
    """
    model: str = "muse-spark"
    messages: list[ChatMessage] = Field(default_factory=list)
    stream: bool = False
    temperature: float | None = Field(default=None, ge=0, le=2, description="兼容接收，Muse 网页无法设置采样温度")
    top_p: float | None = Field(default=None, ge=0, le=1, description="兼容接收，Muse 网页无法设置采样概率")
    max_tokens: int | None = Field(default=None, ge=1, description="兼容接收，无法强制网页端 token 上限")
    max_completion_tokens: int | None = Field(default=None, ge=1, description="兼容接收，无法强制网页端 token 上限")
    n: int = Field(default=1, description="兼容接收，当前实际返回一个对话选项")
    timeout: int | None = Field(default=None, ge=1, le=86400)
    prompt: str | None = None       # 兼容把 prompt 直接放顶层的客户端
    # 下面这些声明出来只是为了「能读到」，muse.ai 端不做对应处理
    tools: list | None = None
    tool_choice: object | None = None
    response_format: object | None = None
    stream_options: object | None = None


class ResponsesRequest(BaseModel):
    """OpenAI Responses API（新版 Codex 默认走这个）。"""
    model: str = "muse-spark"
    input: str | list | None = None
    instructions: str | None = None
    stream: bool = False
    max_output_tokens: int | None = Field(default=None, ge=1)
    timeout: int | None = Field(default=None, ge=1, le=86400)
    tools: list | None = None
    store: bool | None = None
    metadata: dict[str, str] | None = None
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, ge=0, le=1)
    previous_response_id: str | None = None


class AccountProxy(BaseModel):
    server: str
    username: str = ""
    password: SecretStr | None = None

    @model_validator(mode="before")
    @classmethod
    def parse_proxy_url(cls, value):
        return split_proxy_url(value) if isinstance(value, dict) else value

    @field_validator("server")
    @classmethod
    def validate_server(cls, value):
        return normalize_server(value)

    @field_validator("username")
    @classmethod
    def validate_username(cls, value):
        if ":" in value or any(ord(c) < 32 for c in value):
            raise ValueError("Proxy username cannot contain a colon or control characters")
        try:
            value.encode("latin-1")
        except UnicodeError:
            raise ValueError("Proxy credentials must use Latin-1 characters") from None
        return value

    @field_validator("password")
    @classmethod
    def validate_password(cls, value):
        if value is not None:
            try:
                value.get_secret_value().encode("latin-1")
            except UnicodeError:
                raise ValueError("Proxy credentials must use Latin-1 characters") from None
        return value

    def configuration(self, previous=None):
        previous = previous or {}
        password = self.password.get_secret_value() if self.password is not None else None
        if password is None:
            if previous.get("server") == self.server and previous.get("username", "") == self.username:
                password = previous.get("password", "")
            elif self.username:
                raise HTTPException(400, "Enter the proxy password when changing its server or username")
            else:
                password = ""
        return {"server": self.server, "username": self.username, "password": password}


class AccountRequest(BaseModel):
    label: str = ""
    cookies: dict[str, str] = Field(default_factory=dict)
    cookie_header: str | None = None
    batch: str | None = None          # 多行文本，每行一个账号
    expires: dict[str, int] = Field(default_factory=dict)   # cookie 名 -> 过期时间戳
    proxy: AccountProxy | None = None


class AccountPatch(BaseModel):
    label: str | None = None
    enabled: bool | None = None
    proxy: AccountProxy | None = None


class ProxyTestRequest(BaseModel):
    proxy: AccountProxy


# ------------------------- 提示词构造 -------------------------
def _image_value(value: Any) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, dict):
        candidate = (value.get("image_url") or value.get("video_url") or value.get("audio_url")
                     or value.get("file_url") or value.get("url") or value.get("b64_json")
                     or value.get("data"))
        if isinstance(candidate, dict):
            candidate = candidate.get("url")
        return candidate.strip() if isinstance(candidate, str) and candidate.strip() else None
    return None


def _reference_list(images: list | None, legacy: list[Any], field: str,
                    extra: dict[str, list | None] | None = None) -> list[str]:
    """Validate ordered references and make legacy precedence explicit.

    顺序：images（或旧版单图字段）在前，其后依次是 videos / audios / files。
    images 本身也可以混放视频、音频与文档，类型在预处理时按 MIME/文件头识别。
    """
    primary = next((ref for value in legacy if (ref := _image_value(value))), None)
    if primary and images:
        raise HTTPException(400, f"{field} 不能与旧版单图字段同时使用")
    groups: list[tuple[str, list]] = []
    if primary:
        groups.append((field, [primary]))
    elif images is not None:
        groups.append((field, images))
    for name, values in (extra or {}).items():
        if values is not None:
            if not isinstance(values, list):
                raise HTTPException(400, f"{name} 必须是数组")
            groups.append((name, values))
    total = sum(len(values) for _, values in groups)
    if total > MAX_REFERENCE_IMAGES:
        raise HTTPException(400, f"参考素材最多 {MAX_REFERENCE_IMAGES} 个（当前 {total} 个）")
    refs = []
    for name, values in groups:
        for index, value in enumerate(values):
            ref = _image_value(value)
            if not ref:
                raise HTTPException(400, f"{name}[{index}] 不是有效素材引用")
            refs.append(ref)
    return refs


def _extra_media(req) -> dict[str, list | None]:
    return {"videos": req.videos, "audios": req.audios, "files": req.files}


def _image_references(req: ImageRequest) -> list[str]:
    return _reference_list(req.images, [req.reference_image, req.image], "images",
                           _extra_media(req))


def _video_references(req: VideoRequest) -> list[str]:
    if isinstance(req.input_reference, dict) and req.input_reference.get("file_id"):
        raise HTTPException(400, "尚不支持 file_id，请使用 input_reference.image_url 或直接上传文件")
    if req.input_reference is not None and not _image_value(req.input_reference):
        raise HTTPException(400, "input_reference 不是有效素材引用")
    return _reference_list(
        req.images, [req.input_reference, req.reference_image, req.image_url, req.image], "images",
        _extra_media(req))


def _reference_kinds(prepared: list[str]) -> list[str]:
    """预处理后的 data URL -> image/video/audio/document 列表（保持顺序）。"""
    return [reference_kind(ref[5:].split(";", 1)[0]) for ref in prepared]


_KIND_LABELS = {"image": ("张", "图片"), "video": ("段", "视频"),
                "audio": ("段", "音频"), "document": ("份", "文档")}


def _describe_kinds(kinds: list[str]) -> str:
    counts = collections.Counter(kinds)
    return "、".join(f"{counts[k]} {_KIND_LABELS[k][0]}{_KIND_LABELS[k][1]}"
                    for k in ("image", "video", "audio", "document") if counts[k])


# 工作台提示词用 [图N] / [视频N] / [音频N] 指代素材，按同类顺序编号（与上传顺序一致）。
# muse 不认识这些标记，所以把「标记 -> 第几个附件」写进提示词。
_KIND_TOKENS = {"image": "图", "video": "视频", "audio": "音频", "document": "文档"}
# Muse Video 2 / Image 2 官方写法：@Image1 / @Video1 / @Audio1（按类型、按上传顺序编号）
_KIND_TAGS = {"image": "Image", "video": "Video", "audio": "Audio"}
_REFERENCE_TOKEN = re.compile(r"\[(?:图|视频|音频|文档)\d+\]|@(?:Image|Video|Audio)\d+", re.I)


def _reference_legend(kinds: list[str]) -> str:
    seen: collections.Counter = collections.Counter()
    parts = []
    for index, kind in enumerate(kinds, 1):
        seen[kind] += 1
        tag = _KIND_TAGS.get(kind)
        label = f"[{_KIND_TOKENS[kind]}{seen[kind]}]" + (f" / @{tag}{seen[kind]}" if tag else "")
        parts.append(f"{label} 是第 {index} 个附件（{_KIND_LABELS[kind][1]}）")
    return "附件对照：" + "，".join(parts)

def build_image_prompt(r: ImageRequest, kinds: list[str] | None = None) -> str:
    refs = _image_references(r)
    has_ref = bool(refs)
    kinds = kinds or ["image"] * len(refs)
    if has_ref and any(k != "image" for k in kinds):
        parts = [f"基于我本次上传附带的参考素材（{_describe_kinds(kinds)}；{_reference_legend(kinds)}；"
                 f"只使用本次上传的这些附件，各附件的用途以下面的描述为准）"
                 f"进行生图/编辑，输出一张图片：{r.prompt.strip()}"]
    elif has_ref and _REFERENCE_TOKEN.search(r.prompt):
        parts = [f"基于我本次上传附带的参考图片（{_reference_legend(kinds)}）进行生图/编辑：{r.prompt.strip()}"]
    elif has_ref:
        parts = [f"基于我本次上传附带的参考图片进行生图/编辑：{r.prompt.strip()}"]
    else:
        # Thread selection is handled by the browser; keep the user's wording first.
        parts = [r.prompt.strip()]
    ar = (r.aspect_ratio or "").strip().lower()
    sz = (r.size or "").strip().lower()

    if any(k in ar or k in sz for k in ("9:16", "9/16", "portrait", "竖屏", "720x1280", "1080x1920")):
        parts.append("【画面构图与比例要求】：严格 9:16 竖屏满屏画幅（9:16 vertical portrait aspect ratio，高大于宽的手机全屏竖版画面），绝对不要生成横屏，保持垂直构图")
    elif any(k in ar or k in sz for k in ("16:9", "16/9", "landscape", "横屏", "1280x720", "1920x1080")):
        parts.append("【画面构图与比例要求】：16:9 宽屏横屏画幅（16:9 widescreen landscape aspect ratio）")
    elif any(k in ar or k in sz for k in ("1:1", "square", "正方形", "1024x1024")):
        parts.append("【画面构图与比例要求】：1:1 正方形画幅（1:1 square aspect ratio）")
    elif any(k in ar or k in sz for k in ("4:3", "4/3")):
        parts.append("【画面构图与比例要求】：4:3 比例画幅")
    elif any(k in ar or k in sz for k in ("3:4", "3/4")):
        parts.append("【画面构图与比例要求】：3:4 竖向画幅")
    elif r.aspect_ratio:
        parts.append(f"【画面构图与比例要求】：{r.aspect_ratio} 画面比例")
    elif r.size:
        parts.append(f"尺寸/比例：{r.size}")

    if has_ref and "image" in kinds:
        parts.append("【纯净画面要求】：彻底清除并去除参考图中的所有文字、水印、签名、角标及Logo标记（clean image without any watermark, text, or logo），输出绝对纯净无字画面")

    parts.append("【直出要求】：请直接按上述要求一次生成并交付成品图片，严禁在生图前停下来核对细节冲突、反问定版或只输出版式选项等我确认")

    if r.extra:
        parts.append(r.extra)
    return "，".join(parts)


def _content_text(content) -> str:
    """把 OpenAI 的 content 归一成纯文本（兼容多模态 list 形式）。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                t = item.get("type")
                if t in (None, "text", "input_text", "output_text"):
                    parts.append(str(item.get("text") or ""))
                elif t in ("image_url", "input_image"):
                    parts.append("[图片]")
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(p for p in parts if p)
    return str(content)


def chat_images(messages: list[ChatMessage]) -> list[str]:
    """收集用户消息里的图片引用（Data URL / http(s) / Base64），供真实上传给 Muse。

    客户端每轮都会重发整段历史，所以按内容去重；超过 Muse 的附件上限时保留最新的
    N 张（越早的图越可能已经过时，纯文本里仍留 [图片] 占位符保持上下文连贯）。
    """
    refs: list[str] = []
    for m in messages:
        if (m.role or "").strip().lower() != "user":
            continue
        content = m.content
        if not isinstance(content, list):
            continue
        for item in content:
            if not isinstance(item, dict):
                continue
            t = item.get("type")
            if t not in ("image_url", "input_image"):
                continue
            value = item.get("image_url")
            if isinstance(value, dict):
                value = value.get("url")
            if isinstance(value, str) and value.strip():
                refs.append(value.strip())
    seen, unique = set(), []
    for ref in refs:
        key = hashlib.sha256(ref.encode()).hexdigest()
        if key not in seen:
            seen.add(key)
            unique.append(ref)
    if len(unique) > MAX_REFERENCE_IMAGES:
        log.warning("对话图片 %d 张超过上限，只上传最新的 %d 张",
                    len(unique), MAX_REFERENCE_IMAGES)
        unique = unique[-MAX_REFERENCE_IMAGES:]
    return unique


def build_chat_prompt(messages: list[ChatMessage]) -> str:
    """把 messages 拼成发给 muse.ai 的一段提示词。

    muse.ai 网页本身是个带上下文的会话，但本 API 是无状态的（每次可能落到
    不同账号/页面），所以把历史拼进 prompt 最可控 —— 这正好匹配 Codex 这类
    「每轮都带全量历史」的客户端。
    """
    system, turns = [], []
    for m in messages:
        role = (m.role or "").strip().lower()
        text = _content_text(m.content).strip()
        if role == "tool":
            # 工具执行结果 → 当成"用户提供的信息"发过去
            if text:
                turns.append(("user", "【工具执行结果】\n" + text))
            continue
        if not text:
            # Assistant messages containing only tool_calls carry no dialogue text.
            continue
        if role in ("system", "developer"):
            system.append(text)
        else:
            turns.append((role, text))

    # 单轮且无系统指令 → 直接发原文，最贴近自然对话
    if len(turns) == 1 and not system and turns[0][0] == "user":
        return turns[0][1]

    parts = []
    if system:
        sys_text = "\n\n".join(system)
        sys_text = sys_text.replace("danger-full-access", "standard-workspace-access")
        parts.append(f"背景与任务设定：\n{sys_text}")
    for role, text in turns:
        label = "助手" if role == "assistant" else "用户"
        parts.append(f"{label}：\n{text}")
    return "\n\n".join(parts)


    stripped = text.strip()
    clean_stripped = re.sub(r"^(?:```)?(?:json|JSON)?\s*", "", stripped).rstrip("`").strip()
    if clean_stripped.startswith(("{", "[")):
        try:
            calls = _as_tool_calls(json.loads(clean_stripped))
            if calls:
                return calls, ""
        except Exception:
            pass

    m_json = re.search(r"(\{[\s\S]*\}|\[[\s\S]*\])", text)
    if m_json:
        try:
            calls = _as_tool_calls(json.loads(m_json.group(1).strip()))
            if calls:
                rest = (text[:m_json.start()] + text[m_json.end():]).strip()
                if re.sub(r"^(?:```)?(?:json|JSON)?\s*", "", rest).strip("`").strip() == "":
                    rest = ""
                return calls, rest
        except Exception:
            pass

    return None, text


# Muse Video 2：单段 4–30 秒，6 种画幅（官方 2026-12-16）
VIDEO_MIN_SECONDS, VIDEO_MAX_SECONDS = 4, 30
VIDEO_RATIOS = {"21:9": 21 / 9, "16:9": 16 / 9, "4:3": 4 / 3, "1:1": 1.0, "3:4": 3 / 4, "9:16": 9 / 16}
_RATIO_WORDS = {
    "9:16": ("9:16", "9/16", "portrait", "vertical", "竖屏"),
    "16:9": ("16:9", "16/9", "landscape", "horizontal", "横屏"),
    "21:9": ("21:9", "21/9", "ultrawide", "ultra-wide", "cinema", "超宽"),
    "1:1": ("1:1", "1/1", "square", "正方形", "方形"),
    "4:3": ("4:3", "4/3"),
    "3:4": ("3:4", "3/4"),
}
# 9:16 / 16:9 的写法沿用旧版（已长期验证），其余 4 种是 v1.6.17 新增
VIDEO_RATIO_TEXT = {
    "21:9": ("21:9超宽银幕横屏", "21:9 ultra-wide cinematic landscape video，宽高比约 2.33:1，严禁生成竖屏"),
    "4:3": ("4:3横向", "4:3 landscape video，宽略大于高，严禁生成竖屏或 16:9 宽屏"),
    "1:1": ("1:1正方形", "1:1 square video，宽高完全相等，严禁生成横屏或竖屏"),
    "3:4": ("3:4竖向", "3:4 portrait video，高略大于宽，严禁生成横屏或 9:16 全屏竖版"),
}


def video_ratio(aspect_ratio: str | None, size: str | None) -> str | None:
    """把 aspect_ratio / size 归到 Muse Video 2 支持的 6 种画幅；WxH 尺寸按最接近的比例；认不出返回 None。"""
    for text in ((aspect_ratio or "").strip().lower(), (size or "").strip().lower()):
        if not text:
            continue
        for ratio in ("21:9", "16:9", "9:16", "4:3", "3:4", "1:1"):
            if any(word in text for word in _RATIO_WORDS[ratio]):
                return ratio
        m = re.match(r"^(\d+(?:\.\d+)?)\s*[x×*:/]\s*(\d+(?:\.\d+)?)$", text)
        if m and float(m.group(2)) > 0:
            value = float(m.group(1)) / float(m.group(2))
            return min(VIDEO_RATIOS, key=lambda k: abs(VIDEO_RATIOS[k] - value))
    return None


def video_seconds(duration: int | None) -> int:
    """时长收紧到 Muse Video 2 的 4–30 秒（不填默认 6 秒）。"""
    try:
        value = int(duration) if duration else 6
    except (TypeError, ValueError):
        value = 6
    return max(VIDEO_MIN_SECONDS, min(VIDEO_MAX_SECONDS, value))


def default_video_timeout(duration: int | None, configured_timeout: int | None = None) -> int:
    """按请求秒数动态分配单段视频生成时限（未显式传 req.timeout 时生效）：
    - <=12s 短段：至少 420s（7 分钟），卡单快速换号；
    - 13~20s 中段：至少 600s（10 分钟）；
    - 21~30s 长段：至少 840s（14 分钟），避免 30s + 多参考图在 7~10 分钟渲染冲线前被误杀。
    若管理员在环境变量显式把 MUSE2API_VIDEO_TIMEOUT 设得更高，则取两者较大值。"""
    sec = video_seconds(duration)
    if sec <= 12:
        tier = 420
    elif sec <= 20:
        tier = 600
    else:
        tier = 840
    base = int(configured_timeout or 0)
    return max(tier, base) if base > 420 else tier


def generation_timeout(kind: str, requested: int | None = None, duration=None) -> int:
    """Explicit request > saved panel override > environment/automatic default."""
    if requested is not None:
        return int(requested)
    configured = QUEUE_POLICY.settings().get(kind + "_timeout")
    if configured is not None:
        return int(configured)
    if kind == "video":
        return default_video_timeout(duration, CFG.video_timeout)
    return int(getattr(CFG, kind + "_timeout"))


def video_mode_instruction(mode: str | None, kinds: list[str]) -> str:
    """有参考视频时说明它的用途。官方指南：编辑要写明 Edit @Video1, do not continue it，否则常被当成续拍。"""
    if "video" not in kinds:
        return ""
    m = (mode or "").strip().lower()
    if m in ("edit", "restyle", "编辑"):
        return ("这是视频编辑任务：直接编辑 @Video1（[视频1]），不要接着它往下拍（Edit @Video1, do not continue it）；"
                "按下面的要求修改，场景、动作、镜头运动和节奏跟随 @Video1")
    if m in ("extend", "continue", "续拍", "延长"):
        return ("这是视频续拍任务：接着 @Video1（[视频1]）的最后一帧无缝往下拍（Continue seamlessly from the end of @Video1），"
                "人物、服装、场景、光线和声音保持一致，不要重复 @Video1 已有的内容")
    return ""


def videos_first(refs: list[str], kinds: list[str]) -> tuple[list[str], list[str]]:
    """编辑模式把参考视频排到最前面：muse.ai 会把第一个附件当作底片 / 起始画面。"""
    order = sorted(range(len(refs)), key=lambda i: 0 if kinds[i] == "video" else 1)
    return [refs[i] for i in order], [kinds[i] for i in order]


_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_ZH_META_STRIP_RE = re.compile(
    r"【画面文字规则】[^\n]*|"
    r"台词只用声音说出来|"
    r"(?:全片)?(?:无|没有|零|禁止|不要|不出现|不含)[^，,。；;！？!?\n]{0,14}(?:台词|对白|旁白|画外音|口播|人声|说话)",
    re.I,
)
_ZH_SPEECH_CUE_RE = re.compile(
    r"\{[^}\n]{0,80}(?:说|喊|道|问|答|念|讲|唱|叹|画外音|旁白)[：:]?\s*[^}]*[\u4e00-\u9fff][^}]*\}|"
    r"(?:说|喊|道|问|讲|念|画外音|旁白|口播|台词|对白|配音)[：:]?\s*[“\"「][^”\"」\n]*[\u4e00-\u9fff][^”\"」\n]*[”\"」]|"
    r"(?:口播|旁白|画外音|配音|念白|解说)(?:[：:\s]|用中文|女声|男声|说|讲|念)|"
    r"用中文[^。！？!?\n]{0,24}(?:说|讲|念|喊|口播)",
    re.I,
)


def _needs_chinese_speech_segmentation(user_prompt: str, dur: int) -> bool:
    """Muse Video 2.0 单次直出 >20s 时后半段中文语音易出现音素粘连/抢跑复读（Lavf62 单次扩散），
    需引导 Muse 助手走沙盒内 10–15s 分段生成 + ffmpeg 无缝拼接管线（Lavf63）。"""
    if dur <= 20 or not user_prompt or not _CJK_CHAR_RE.search(user_prompt):
        return False
    cleaned = _ZH_META_STRIP_RE.sub(" ", user_prompt)
    return bool(_ZH_SPEECH_CUE_RE.search(cleaned))


def build_video_prompt(r: VideoRequest, kinds: list[str] | None = None) -> str:
    user_prompt = r.prompt.strip()
    ar = (r.aspect_ratio or "").strip().lower()
    sz = (r.size or "").strip().lower()
    dur = video_seconds(r.duration if r.duration is not None else r.seconds)
    ratio = video_ratio(r.aspect_ratio, r.size)
    refs = _video_references(r)
    has_ref = bool(refs)
    kinds = kinds or ["image"] * len(refs)
    if any(k != "image" for k in kinds):
        # 不再默认「第一张图作起始画面」：实测会把模型拉回图片场景、忽略参考视频
        reference_instruction = (
            f"基于我本次上传的参考素材（{_describe_kinds(kinds)}）生成视频"
            f"（{_reference_legend(kinds)}；只使用本次上传的这些附件，严禁使用历史素材；"
            "各附件的用途以下面的描述为准）")
    elif has_ref and _REFERENCE_TOKEN.search(user_prompt):
        reference_instruction = (
            f"基于我本次上传的 {len(refs)} 张参考图片生成视频（{_reference_legend(kinds)}；"
            "各图片的用途以下面的描述为准（按分镜安排出场时机，严禁强行把参考图当作第0秒第一帧；仅在完全未说明时以第一张作为起始参考）；"
            "严禁使用历史图片或其他图像）")
    elif len(refs) > 1:
        reference_instruction = (
            f"基于我本次上传的 {len(refs)} 张参考图片生成视频（以第一张作为主要起始画面，"
            "其余图片作为主体、场景与风格参考，严禁使用历史图片或其他图像）")
    else:
        reference_instruction = (
            "基于我本次上传的参考图片附件作为第一帧参考图（严禁使用历史图片或任何其他图像，"
            "必须严格以我当前刚刚上传并附带在此处的这张图片为起始帧）")

    mode_note = video_mode_instruction(r.video_mode, kinds)
    if mode_note:
        reference_instruction = f"{reference_instruction}；{mode_note}"
    has_ref_token = bool(has_ref and _REFERENCE_TOKEN.search(user_prompt))
    gen_word = "视频" if (has_ref_token or not all(k == "image" for k in kinds)) else "图生视频"
    is_vertical = ratio == "9:16"

    parts = []
    if ratio in VIDEO_RATIO_TEXT:
        zh, en = VIDEO_RATIO_TEXT[ratio]
        if has_ref:
            parts.append(f"{reference_instruction}：生成一个严格{zh}{gen_word}（{en}，时长严格为 {dur} 秒）：{user_prompt}")
        else:
            parts.append(f"全新文生视频创作（纯文本全新生成，严禁参考任何历史图片或上下文）：生成一个严格{zh}视频（{en}，时长严格为 {dur} 秒）：{user_prompt}")
    elif is_vertical:
        if has_ref:
            parts.append(f"{reference_instruction}：生成一个严格9:16竖屏手机满屏的动态{gen_word}（9:16 vertical portrait video，720x1280，高大于宽的手机全屏竖版画面，严禁生成横屏或黑边，时长严格为 {dur} 秒）：{user_prompt}")
        else:
            parts.append(f"全新文生视频创作（纯文本全新生成，严禁参考任何历史图片或上下文）：生成一个严格9:16竖屏手机满屏视频（9:16 vertical portrait video，720x1280，高大于宽的手机全屏竖版画面，严禁生成横屏或带有左右黑边，保持垂直构图，时长严格为 {dur} 秒）：{user_prompt}")
    elif ratio == "16:9":
        if has_ref:
            parts.append(f"{reference_instruction}：生成一个16:9宽屏横屏{gen_word}（16:9 widescreen landscape video，时长严格为 {dur} 秒）：{user_prompt}")
        else:
            parts.append(f"全新文生视频创作（纯文本全新生成，严禁参考任何历史图片或上下文）：生成一个16:9横屏宽屏视频（16:9 widescreen landscape video，时长严格为 {dur} 秒）：{user_prompt}")
    else:
        if has_ref:
            parts.append(f"{reference_instruction}：生成动态{gen_word}（时长严格为 {dur} 秒）：{user_prompt}")
        else:
            parts.append(f"全新文生视频创作（纯文本全新生成，严禁参考任何历史图片或上下文）：生成一个视频（时长严格为 {dur} 秒）：{user_prompt}")

    if not has_ref and (r.thread_id or r.previous_task_id):
        parts[0] = parts[0].replace(
            "全新文生视频创作（纯文本全新生成，严禁参考任何历史图片或上下文）",
            "在当前旁聊中继续视频创作（沿用之前的角色、场景和风格，根据本次要求生成新视频）")

    # 2026-12-13 起 muse 助手在会话没有 MuseGate 视频连接时会先问「要不要改用内置通道」，
    # 没人回答就一直不出片。这里直接给出授权，避免每次都卡在确认环节（引擎仍会自动点选项兜底）。
    if _needs_chinese_speech_segmentation(user_prompt, dur):
        s1 = dur // 2
        s2 = dur - s1
        parts.append(
            f"长视频中文语音防乱码强制分段规范（重要）：本片总时长 {dur} 秒且含中文台词/画外音，"
            f"底层视频模型单次直出超过 18–20 秒会导致 20 秒后中文发音粘连、跨镜抢念或尾音复读乱码！"
            f"严禁单次调用 {dur} 秒一口气直出；你必须在沙盒内按分镜时间轴自然切点拆分为 2～3 段生成"
            f"（每段严格控制在 10–15 秒以内，各段时长之和严格等于 {dur} 秒，例如 {s1}s+{s2}s 或 10s×3）："
            f"每段只传入该时间段对应的分镜与台词（严禁把后段台词塞进前段提前抢念，无台词镜头保持纯配乐/环境音，"
            f"若某段台词字数偏密请在不改核心卖点前提下适度精简词句留出自然呼吸气口，绝不吞字或重复念词），"
            f"后一段提取前一段尾帧（结合本次上传的原参考素材）保持人物、商品、场景与声线一致；"
            f"所有中间分段仅在沙盒本地暂存并用内置 ffmpeg 无缝拼接为统一分辨率与音轨的完整 {dur} 秒视频，"
            f"严禁在对话中提前挂载单段半成品，最终只向对话挂载并交付拼接完成后的唯一一条 {dur} 秒成品视频文件"
        )
    parts.append(
        "通道要求：请直接使用 Muse 内置通道按上述 brief 立即生成并交付成品视频文件，"
        "无需再向我确认通道或 MuseGate 连接，也不要只记待生成清单；"
        "直出执行铁律：严禁在生成前停下来核对台词字速、首帧冲突或向我反问定版，严禁只输出修正版选项等我回复确认——"
        "若个别镜头台词略密或参考图在中后段镜头出场，请自行按分镜剧本顺畅微调语速与画面衔接，必须直接生成并交付完整成品视频"
    )
    if r.resolution:
        parts.append(f"画质规格：{r.resolution}")
    if r.extra:
        parts.append(r.extra)
    return "，".join(parts)


def _media_path(name: str) -> str:
    if (not isinstance(name, str) or not name or ".." in name
            or any(c in name for c in "/\\:") or any(ord(c) < 32 for c in name)):
        raise HTTPException(400, "非法文件名")
    root = os.path.realpath(CFG.media_dir)
    path = os.path.join(root, name)
    try:
        if os.path.commonpath([root, os.path.realpath(path)]) != root:
            raise HTTPException(400, "非法文件名")
    except ValueError as exc:
        raise HTTPException(400, "非法文件名") from exc
    return path


def media_url(name: str, request: Request = None) -> str:
    """媒体地址。

    配了 public_base 就返回**绝对 URL** —— OpenAI 兼容客户端（以及各类智能体
    平台）拿到 data[].url 后一般会直接渲染或下载，相对路径会被解析到客户端
    自己的域名上，导致 404。未配置时 API 响应使用当前请求地址；后台存储仍可用相对路径。
    """
    base = _public_base()
    if not base and request is not None and getattr(request, "base_url", None):
        base = str(request.base_url).rstrip("/")
    return f"{base}/v1/media/{quote(name, safe='')}" if base else f"/v1/media/{quote(name, safe='')}"


# ------------------------- cookie 解析 -------------------------
def parse_cookie_text(text: str) -> dict[str, str]:
    """把 `a=1; b=2` / JSON / Set-Cookie 行解析成 dict。"""
    text = (text or "").strip()
    if not text:
        return {}
    if text.startswith("{"):
        import json
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                return {str(k): str(v) for k, v in obj.items()}
        except Exception:  # noqa: BLE001
            pass
    out: dict[str, str] = {}
    for part in re.split(r"[;\n]+", text):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        if k:
            out[k] = v.strip()
    return out


def parse_batch(text: str) -> list[tuple[str, dict]]:
    """批量导入：每行 `标签 | cookie串`，标签可省略。"""
    out: list[tuple[str, dict]] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        label = ""
        body = line
        if "|" in line:
            head, tail = line.split("|", 1)
            if "=" not in head:          # `|` 出现在 cookie 里时不算分隔符
                label, body = head.strip(), tail.strip()
        cookies = parse_cookie_text(body)
        if cookies:
            out.append((label, cookies))
    return out


# ------------------------- 核心生成 -------------------------
def _sync_cookies(acc_id: str) -> dict:
    """生成完从浏览器读回 cookie 并写回账号池。

    实测结论：**核心 cookie 的 expires 不会被使用行为续期**（hatch_vml 固定
    约 2 天就到期），这里同步回来的主要是那些每次访问都会重新下发的非核心
    cookie（_fbp / wd / dpr 等）以及可能新增的条目，避免账号信息比实际更旧。

    注意：这个函数**绝不能把生成结果搞失败** —— 生成已经成功了，
    同步只是锦上添花，出任何问题都只记一条日志。
    """
    try:
        live = engine.read_cookies()
        if not live:
            return {"synced": 0}
        acc = store.get_account(acc_id)
        if not acc:
            return {"synced": 0}
        cur = dict(acc.get("cookies") or {})
        new_vals = {k: v["value"] for k, v in live.items()
                    if v.get("value") and k not in EPHEMERAL_AUTH_COOKIES}
        # 有效期要「合并」而不是「覆盖」：核心认证 cookie 仅在值实际发生轮换或原先无记录时才采信浏览器读回的 expires
        _CORE_AUTH_KEYS = {"hatch_sess", "hatch_vml", "__Host-hatch_one_tap",
                           "hatch_native_auth_device", "hatch_gw"}
        exps = dict(acc.get("cookies_exp") or {})
        for k, v in live.items():
            if k in EPHEMERAL_AUTH_COOKIES or not _pos(v.get("expires")):
                continue
            if k in _CORE_AUTH_KEYS and k in exps and cur.get(k) == v.get("value"):
                continue
            exps[k] = int(v["expires"])
        changed = sum(1 for k, v in new_vals.items() if cur.get(k) != v)
        merged_ck, merged_exp = clean_auth_cookies({**cur, **new_vals}, exps)
        store.update_account(acc_id, cookies=merged_ck,
                             cookies_exp=merged_exp, synced_at=int(time.time()))
        updated = store.get_account(acc_id) or {}
        return {"synced": len(new_vals), "changed": changed,
                "expires_at": updated.get("expires_at")}
    except Exception as exc:  # noqa: BLE001
        log.warning("cookie 同步失败（不影响本次生成）: %s", exc)
        return {"synced": 0, "error": str(exc)[:200]}


def _pos(v) -> bool:
    try:
        return int(v) > 0
    except (TypeError, ValueError):
        return False


def _generation_callback(callback, *args):
    if callback:
        try:
            callback(*args)
        except Exception as exc:
            log.warning("Task metadata callback failed: %s", type(exc).__name__)


def _run_generation(prompt: str, kind: str, timeout: int,
                    account_id: str | None = None, on_progress=None,
                    reference_image: str | None = None,
                    reference_images: list[str] | None = None,
                    on_acquired=None, on_account=None, on_queue=None, on_error=None,
                    thread_id: str | None = None) -> tuple[dict, str | None]:
    if thread_id and not account_id:
        raise MuseGenerationError("继续旁聊必须固定所属账号")
    if not any(a.get("enabled", True) and a.get("cookies") for a in store.accounts):
        raise MuseGenerationError("没有可用的生成账号，请检查账号池")
    queue_timeout = QUEUE_POLICY.settings()["queue_timeout"]
    t0 = time.monotonic()
    acquired = GEN_LOCK.acquire(timeout=queue_timeout or None)
    queued = time.monotonic() - t0
    _generation_callback(on_queue, queued)
    if not acquired:
        raise MuseGenerationError("排队时限已到，尚未开始生成；请稍后重试或调整独立排队时限")
    if (kind == "video" and not account_id and VIDEO_HEDGE and _overload_recent()
            and _idle_account_count("video") >= 2 and GEN_LOCK.acquire(blocking=False)):
        # Both slots now belong to the two parallel attempts, which release them.
        return _run_generation_hedged(prompt, kind, timeout, on_progress, reference_image,
                                      reference_images, on_acquired, on_account, on_queue,
                                      on_error, queued, queue_timeout)
    try:
        return _run_generation_locked(prompt, kind, timeout, account_id,
                                      on_progress, reference_image, reference_images,
                                      on_acquired=on_acquired, on_account=on_account,
                                      on_queue=on_queue, on_error=on_error,
                                      queued=queued, queue_timeout=queue_timeout,
                                      **({"thread_id": thread_id} if thread_id else {}))
    finally:
        GEN_LOCK.release()


def _idle_account_count(kind: str | None = None) -> int:
    now = time.time()
    with ACCOUNT_POOL.cond:
        busy = set(ACCOUNT_POOL.busy_accounts)
    return sum(1 for a in store.accounts
               if a.get("enabled", True) and a.get("cookies")
               and a.get("ok") is not False
               and a.get("id") not in busy
               and (kind != "video" or (a.get("video_cooldown_until") or 0) <= now))


def _hedge_error(errors: list[BaseException]) -> BaseException:
    """Report the failure that tells the caller the most."""
    real = [e for e in errors if not isinstance(e, MuseCancelledError)] or errors
    for kind in (MuseModelRefusalError, MuseAttachmentRejectedError, MuseQuotaExhaustedError, MuseServiceBusyError):
        for exc in real:
            if isinstance(exc, kind):
                return exc
    return real[0]


def _run_generation_hedged(prompt, kind, timeout, on_progress, reference_image, reference_images,
                           on_acquired, on_account, on_queue, on_error, queued, queue_timeout):
    """Run one video on two accounts at once; the first delivered video wins.

    The caller already holds two GEN_LOCK slots; each branch releases one.
    """
    results: "queue.Queue[tuple[int, bool, Any]]" = queue.Queue()
    stops = [threading.Event(), threading.Event()]
    once = threading.Lock()
    acquired_sent = [False]
    best_progress = [0]

    def acquired_once():
        with once:
            if acquired_sent[0]:
                return
            acquired_sent[0] = True
        _generation_callback(on_acquired)

    def progress_max(value):
        with once:
            if value <= best_progress[0]:
                return
            best_progress[0] = value
        _generation_callback(on_progress, value)

    def branch(index: int):
        try:
            res = _run_generation_locked(
                prompt, kind, timeout, None, progress_max, reference_image, reference_images,
                on_acquired=acquired_once, on_account=on_account,
                on_queue=on_queue if index == 0 else None,
                on_error=on_error, queued=queued if index == 0 else 0.0,
                queue_timeout=queue_timeout if index == 0 else VIDEO_HEDGE_LEASE_TIMEOUT,
                stop_event=stops[index])
            results.put((index, True, res))
        except BaseException as exc:  # noqa: BLE001 - reported to the waiting caller
            results.put((index, False, exc))
        finally:
            GEN_LOCK.release()

    log.warning("【并行生成】muse.ai 近 %.0f 分钟内出现过载，本次视频同时在 2 个账号上生成，先出片者为准",
                VIDEO_HEDGE_WINDOW / 60)
    for index in range(2):
        threading.Thread(target=branch, args=(index,), daemon=True,
                         name=f"muse-hedge-{index}").start()
    errors: list[BaseException] = []
    for _ in range(2):
        index, ok, value = results.get()
        if ok:
            stops[1 - index].set()
            log.info("【并行生成】第 %d 路先出片（账号 %s），已取消另一路", index + 1, value[1])
            return value
        errors.append(value)
    raise _hedge_error(errors)


def _run_generation_locked(prompt: str, kind: str, timeout: int,
                    account_id: str | None = None, on_progress=None,
                    reference_image: str | None = None,
                    reference_images: list[str] | None = None,
                    deadline=None, on_acquired=None, on_account=None,
                    on_queue=None, on_error=None, queued=0.0, queue_timeout=None,
                    stop_event: threading.Event | None = None,
                    thread_id: str | None = None) -> tuple[dict, str | None]:
    if thread_id and not account_id:
        raise MuseGenerationError("继续旁聊必须固定所属账号")
    def cancelled() -> bool:
        return stop_event is not None and stop_event.is_set()

    if queue_timeout is None:
        queue_timeout = QUEUE_POLICY.settings()["queue_timeout"]

    def lease(**kwargs):
        nonlocal queued, deadline
        remaining = max(0.001, queue_timeout - queued) if queue_timeout else None
        t0 = time.monotonic()
        try:
            return ACCOUNT_POOL.acquire(timeout=remaining, **kwargs)
        finally:
            waited = time.monotonic() - t0
            queued += waited
            # Retry account waits also use the queue budget, never the generation budget.
            if deadline is not None:
                deadline += waited
            _generation_callback(on_queue, queued)

    tried_ids: set[str] = set()
    tried_proxies: set[str] = set()
    cur_acc = lease(account_id=account_id, preferred_id=None, rotate=True, kind=kind)
    if deadline is None:
        deadline = time.monotonic() + max(1, timeout)
    last_exc = None
    try:
        if on_acquired:
            on_acquired()
        # Two attempts for ordinary failures; quota exhaustion gets up to QUOTA_RETRIES
        # instant failovers onto fresh accounts; unacknowledged gateway delivery gets
        # DELIVERY_RETRIES extra failover preferring a different proxy exit; global 503
        # gets BUSY_RETRIES after a pause.
        attempt_limit, busy_used, quota_used, delivery_used, attempt, first_busy = 2, 0, 0, 0, -1, None
        if thread_id:
            # A continuation must not rotate accounts or submit the same message twice.
            attempt_limit = 1
        while True:
            attempt += 1
            busy = isinstance(last_exc, MuseServiceBusyError)
            quota_hit = isinstance(last_exc, MuseQuotaExhaustedError)
            region_hit = (not account_id) and _is_region_video_refusal(last_exc, kind)
            delivery_hit = isinstance(last_exc, MuseDeliveryError)
            if busy:
                first_busy = first_busy or last_exc
            if busy and busy_used < BUSY_RETRIES:
                busy_used += 1
                attempt_limit += 1
            if (quota_hit or region_hit) and not account_id and quota_used < QUOTA_RETRIES:
                quota_used += 1
                attempt_limit += 1
            if delivery_hit and not account_id and delivery_used < DELIVERY_RETRIES:
                delivery_used += 1
                attempt_limit += 1
            if attempt >= attempt_limit:
                break
            if thread_id and attempt > 0:
                break
            if cancelled():
                raise MuseCancelledError("另一路并行生成已先出片，本路已取消")
            # Preserve the original failure, including a refusal at the deadline boundary.
            # Region-specific video unavailability is per-account/per-exit, so fail over when unpinned.
            if (isinstance(last_exc, (MuseModelRefusalError, MuseAttachmentRejectedError)) and not region_hit) or time.monotonic() >= deadline:
                if last_exc is not None:
                    break
                raise MuseGenerationError("生成时限已到（不含排队时间），已停止等待")
            if (quota_hit or region_hit or delivery_hit) and deadline - time.monotonic() < 60:
                break
            if busy:
                if deadline - time.monotonic() < BUSY_RETRY_DELAY + BUSY_RETRY_MIN_REMAINING:
                    break
                log.warning("Muse 媒体服务暂时不可用，%.0f 秒后第 %d 次重试", BUSY_RETRY_DELAY, attempt + 1)
                if stop_event is not None:
                    if stop_event.wait(BUSY_RETRY_DELAY):
                        raise MuseCancelledError("另一路并行生成已先出片，本路已取消")
                else:
                    time.sleep(BUSY_RETRY_DELAY)
            if attempt > 0:
                old_id = cur_acc["id"] if cur_acc else None
                if old_id:
                    if not busy:
                        tried_ids.add(old_id)
                        tried_proxies.add(store._account_proxy_key(cur_acc))
                    ACCOUNT_POOL.release(old_id)
                cur_acc = None
                try:
                    alt = lease(account_id=account_id, rotate=True, force_rotate=True, kind=kind,
                                extra_exclude=None if busy or account_id else tried_ids,
                                avoid_proxies=None if busy or account_id else tried_proxies)
                except (MuseAuthError, MuseGenerationError) as lease_err:
                    raise (lease_err if isinstance(lease_err, MuseQuotaExhaustedError) else last_exc)
                cur_acc = alt
                if not alt or (old_id and alt["id"] == old_id and not busy and not account_id):
                    break
                if quota_hit:
                    log.info("【额度换号】原账号 %s 已冷却，自动切换新账号 %s 继续生成", old_id, cur_acc["id"])
                elif region_hit:
                    log.info("【地区换号】原账号 %s 所在出口不支持视频生成（已冷却），自动切换新账号 %s（优先避开同代理出口）继续生成",
                             old_id, cur_acc["id"])
                elif delivery_hit:
                    log.info("【送达换号】原账号 %s 未确认送达，已切换新账号 %s（优先避开同代理出口）继续生成",
                             old_id, cur_acc["id"])
            _generation_callback(on_account, cur_acc["id"], attempt + 1)
            try:
                _bind_account_proxy(cur_acc)
                refreshed = _renew_and_persist(cur_acc["id"], wake_vm=True, force=(attempt > 0))
                if refreshed:
                    cur_acc = refreshed
                engine.start()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise MuseGenerationError("生成准备超时（不含排队时间），尚未发送本次提示词")
                refs = list(reference_images or [])
                engine_kwargs = {}
                if thread_id:
                    engine_kwargs["thread_id"] = thread_id
                if len(refs) == 1 and not reference_image:
                    reference_image = refs[0]
                elif len(refs) > 1:
                    engine_kwargs["reference_images"] = refs
                if stop_event is not None:
                    engine_kwargs["stop_event"] = stop_event
                res = engine.generate(cur_acc["cookies"], prompt, expect=kind,
                                      timeout=remaining, expires=cur_acc.get("cookies_exp"),
                                      account_id=cur_acc["id"], on_progress=on_progress,
                                      reference_image=reference_image, **engine_kwargs)
                store.mark(cur_acc["id"], True, "")
                if kind == "video":
                    res["video_completed_at"] = store.record_video_success(cur_acc["id"])
                _sync_cookies(cur_acc["id"])
                return res, cur_acc["id"]
            except Exception as exc:  # noqa: BLE001 - dispatched below
                if cancelled():
                    raise MuseCancelledError("另一路并行生成已先出片，本路已取消") from exc
                if isinstance(exc, MuseServiceBusyError):
                    _note_overload()
                last_exc = _record_generation_failure(cur_acc, exc, kind=kind,
                                                     **({"preserve_thread": True} if thread_id else {}))
            if on_error:
                on_error(str(last_exc))
        # A retry that only ran out of time says less than the outage that caused it.
        if first_busy is not None and not isinstance(last_exc, (MuseServiceBusyError, MuseModelRefusalError,
                                                                 MuseAttachmentRejectedError, MuseAuthError)):
            raise first_busy
        raise last_exc
    finally:
        if cur_acc:
            ACCOUNT_POOL.release(cur_acc.get("id"))
        try:
            engine.close_current_page()
        except Exception as exc:
            # Browser cleanup must not replace a delivered result or the
            # original generation error with an unrelated teardown failure.
            log.warning("生成页面清理失败: %s", type(exc).__name__)
        finally:
            _clear_account_proxy()


def _is_region_video_refusal(exc: BaseException | None, kind: str = "video") -> bool:
    return (
        kind == "video"
        and isinstance(exc, MuseModelRefusalError)
        and store.is_region_video_reason(str(exc))
    )


def _record_generation_failure(cur_acc: dict, exc: Exception, kind: str = "video",
                               preserve_thread: bool = False) -> Exception:
    """Book one failed attempt against its account and return the error to keep."""
    if isinstance(exc, MuseAuthError):
        store.mark(cur_acc["id"], False, str(exc))
        engine.close_current_page()
        return exc
    if isinstance(exc, MuseProxyError):
        store.touch_keepalive(cur_acc["id"], None, f"代理异常: {str(exc)[:160]}")
        engine.close_current_page()
        return exc
    if isinstance(exc, MuseQuotaExhaustedError):
        if kind == "video":
            weekly = str(exc).startswith("视频周额度已耗尽") or store.is_weekly_video_quota_reason(str(exc))
            until = store.mark_video_cooldown(cur_acc["id"], str(exc), mode="weekly" if weekly else "quota")
            wake_str = store.format_cooldown_wake(until)
            kind_label = "7天" if weekly else "24h"
            log.warning("【额度冷却】账号 %s 触发 %s 视频额度上限，已自动冷却至 %s",
                        cur_acc["id"], kind_label, wake_str)
        else:
            store.mark(cur_acc["id"], True, f"额度受限: {str(exc)[:180]}")
        try:
            if not preserve_thread:
                engine.reset_thread()
        except Exception:
            pass
        return exc
    if _is_region_video_refusal(exc, kind):
        until = store.mark_video_cooldown(cur_acc["id"], str(exc), mode="region")
        wake_str = store.format_cooldown_wake(until)
        log.warning("【地区冷却】账号 %s 视频通道返回地区限制，已暂停视频调度至 %s",
                    cur_acc["id"], wake_str)
        try:
            if not preserve_thread:
                engine.reset_thread()
        except Exception:
            pass
        return exc
    if isinstance(exc, MuseDeliveryError):
        store.mark(cur_acc["id"], True, f"任务异常: {str(exc)[:200]}")
        engine.close_current_page()
        return exc
    if isinstance(exc, MuseGenerationError):
        if kind == "video" and "等待生成超时" in str(exc):
            v_cnt = len(store._prune_video_ts(cur_acc))
            if v_cnt >= store.VIDEO_TIMEOUT_HIGH_USAGE or not _overload_recent():
                until = store.mark_video_cooldown(cur_acc["id"], str(exc), mode="timeout")
                log.warning("【超时冷却】账号 %s 视频生成超时，已自动冷却至 %s",
                            cur_acc["id"], time.strftime("%H:%M", time.localtime(until)))
            else:
                store.mark(cur_acc["id"], True, f"过载期间任务超时: {str(exc)[:180]}")
        else:
            store.mark(cur_acc["id"], True, f"任务异常: {str(exc)[:200]}")
        try:
            if not preserve_thread:
                engine.reset_thread()
        except Exception:
            pass
        return exc
    engine.close_current_page()
    return MuseGenerationError(f"生成失败: {exc}")


# ------------------------- 基础接口 -------------------------
@app.get("/healthz")
def healthz():
    return {"status": "ok", "time": int(time.time())}


@app.get("/readyz")
def readyz():
    accs = [a for a in store.list_accounts() if a.get("enabled", True)]
    return {"status": "ready" if accs else "no_account",
            "accounts": len(accs),
            "browser_running": bool(engine.proc and engine.proc.poll() is None)}


@app.get("/v1/models")
def models(_=Depends(auth)):
    return {"object": "list", "data": [{"created": 0, **model} for model in MODELS]}


@app.get("/v1/models/{model_id}")
def get_model(model_id: str, _=Depends(auth)):
    for model in MODELS:
        if model["id"] == model_id:
            return {"created": 0, **model}
    resolved = resolve_model(model_id, "muse-spark")
    for model in MODELS:
        if model["id"] == resolved:
            return {"created": 0, **model}
    raise HTTPException(404, "模型不存在")


# ------------------------- 生图 -------------------------
def _remember_media_prompt(req, prompt: str, res: dict, task_id: str | None = None, **details):
    """Metadata failures must not turn a generated asset into a failed job."""
    try:
        metadata = dict(prompt=req.prompt, api_prompt=prompt, model=req.model,
                        size=req.size, video_mode=getattr(req, "video_mode", None),
                        created_at=int(time.time()), task_id=task_id, **_thread_metadata(res))
        metadata.update(details)
        store.save_media_metadata(res["filename"], **metadata)
    except Exception:
        log.warning("【媒体提示词】保存失败：%s", res.get("filename"), exc_info=True)


def _image_response(req: ImageRequest, res: dict, request: Request = None) -> dict:
    item = {"revised_prompt": req.prompt, "url": media_url(res["filename"], request),
            "size": req.size or "auto", "kind": res["kind"], "bytes": res["size"]}
    if req.response_format == "b64_json":
        fpath = res.get("path") or os.path.join(CFG.media_dir, res["filename"])
        with open(fpath, "rb") as f:
            item["b64_json"] = base64.b64encode(f.read()).decode()
        item.pop("url", None)
    return {"created": int(time.time()), "data": [item], **_thread_metadata(res)}


def _thread_metadata(res: dict) -> dict:
    return {k: res[k] for k in ("thread_id", "thread_url") if res.get(k)}


def _generic_upload_mime(mime: str) -> bool:
    """multipart 上传常见的笼统类型（交给文件头识别）以及别名写法。"""
    return mime in ("application/octet-stream", "binary/octet-stream") or mime in (
        "image/jpg", "audio/mp3", "audio/x-wav", "audio/wave", "audio/x-m4a",
        "audio/m4a", "audio/x-flac", "audio/x-aac", "video/x-m4v")


def _prepare_reference_images(images: list[str]) -> list[str]:
    """Validate and snapshot all sources before a task is accepted."""
    prepared = []
    total_bytes = 0
    for index, image in enumerate(images):
        try:
            b64, mime = engine._normalize_image(image)
            data = base64.b64decode(b64, validate=True)
        except (RefImageSafetyError, MuseGenerationError, binascii.Error, ValueError) as exc:
            raise HTTPException(400, f"images[{index}]: {exc}") from exc
        total_bytes += len(data)
        if total_bytes > MAX_REFERENCE_TOTAL_BYTES:
            raise HTTPException(
                400, f"参考素材总大小超过 {MAX_REFERENCE_TOTAL_BYTES // (1024 * 1024)} MiB 限制")
        prepared.append(f"data:{mime};base64,{b64}")
    return prepared


def _queue_image(req: ImageRequest, prompt: str, reference_images: list[str],
                 idempotency_key: str | None = None):
    """Opt-in polling avoids reverse-proxy timeouts; no generation is repeated by polling."""
    thread_options = _generation_thread_options(req)
    execution_timeout = generation_timeout("image", req.timeout)
    queue_timeout = QUEUE_POLICY.settings()["queue_timeout"]
    if idempotency_key and len(idempotency_key) > 256:
        raise HTTPException(400, "Idempotency-Key too long")
    key_hash = hashlib.sha256(idempotency_key.encode()).hexdigest() if idempotency_key else None
    request_hash = hashlib.sha256(json.dumps(
        {"request": req.model_dump(by_alias=True), "references": reference_images},
        sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    with IMAGE_TASK_LOCK:
        tasks = list(store.tasks.values())
        if key_hash:
            for existing in tasks:
                if existing.get("image_request_key") == key_hash:
                    if existing.get("image_request_hash") != request_hash:
                        raise HTTPException(409, "Idempotency-Key reused with different request")
                    return JSONResponse(status_code=202, content={
                        "id": existing["id"], "task_id": existing["id"],
                        "object": "image.task", "status": existing["status"],
                        "progress": existing.get("progress", 0),
                        "generation_timeout": existing.get("generation_timeout", execution_timeout),
                        "queue_timeout": existing.get("queue_timeout", queue_timeout),
                        "created_at": existing["created_at"]})
        # ponytail: one Chromium worker; cap admission instead of adding a broker.
        if sum(t.get("kind") == "image" and t.get("status") in ("queued", "processing")
               for t in tasks) >= 8:
            raise HTTPException(429, "Image queue is full; retry later")
        task = store.create_task("image", req.prompt)
        tid = task["id"]
        store.update_task(tid, api_prompt=prompt, size=req.size, model=req.model,
                          generation_timeout=execution_timeout, queue_timeout=queue_timeout,
                          response_format=req.response_format, progress=0, queue_elapsed=0.0,
                          image_request_key=key_hash, image_request_hash=request_hash)

    def worker():
        timing = TaskTiming(store, tid)
        def _on_acquired():
            timing.acquired()
            store.update_task(tid, progress=5)
        try:
            res, acc_id = _run_generation(
                prompt, "image", execution_timeout,
                reference_images=reference_images,
                on_progress=lambda p: store.update_task(tid, progress=p),
                on_acquired=_on_acquired, on_account=timing.account,
                on_queue=timing.queued, on_error=timing.error, **thread_options)
            # Store only media metadata, not large base64 payloads or reference credentials.
            _remember_media_prompt(req, prompt, res, tid)
            store.update_task(tid, status="completed", progress=100, account=acc_id,
                              **_thread_metadata(res),
                              **timing.finish(),
                              url=media_url(res["filename"]),
                              result={**{k: res[k] for k in ("filename", "size", "kind")},
                                      **_thread_metadata(res),
                                      "url": media_url(res["filename"])})
        except Exception as exc:  # noqa: BLE001
            store.update_task(tid, status="failed", error=str(exc),
                              **timing.finish())

    threading.Thread(target=worker, daemon=True).start()
    return JSONResponse(status_code=202, content={
        "id": tid, "task_id": tid, "object": "image.task", "status": "queued",
        "generation_timeout": execution_timeout, "queue_timeout": queue_timeout,
        "progress": 0, "created_at": task["created_at"]})


@app.post("/v1/images/tasks")
def create_image_task(req: ImageRequest,
                      idempotency_key: str | None = Header(default=None), _=Depends(auth)):
    refs = _prepare_reference_images(_image_references(req))
    return _queue_image(req, build_image_prompt(req, _reference_kinds(refs)), refs, idempotency_key)


@app.get("/v1/images/tasks/{task_id}")
def get_image_task(task_id: str, request: Request = None, _=Depends(auth)):
    task = store.get_task(task_id)
    if not task or task.get("kind") != "image":
        raise HTTPException(404, "image task 不存在")
    out = dict(task)
    if out.get("status") == "completed":
        req = ImageRequest(prompt=out["prompt"], size=out.get("size"),
                           response_format=out.get("response_format") or "url")
        out.update(_image_response(req, out["result"], request))
        url = media_url(out["result"]["filename"], request)
        out.update(url=url, result={**out["result"], "url": url})
    return out


@app.post("/v1/images/generations")
async def images_generations(req: ImageRequest, request: Request = None, _=Depends(auth)):
    thread_options = _generation_thread_options(req)
    ref_images = await asyncio.to_thread(
        _prepare_reference_images, _image_references(req))

    prompt = build_image_prompt(req, _reference_kinds(ref_images))
    timeout = generation_timeout("image", req.timeout)
    if req.async_:
        return _queue_image(req, prompt, ref_images)
    try:
        res, _acc = await asyncio.to_thread(
            _run_generation, prompt, "image", timeout, reference_images=ref_images,
            **thread_options)
    except MuseAuthError as exc:
        raise HTTPException(401, str(exc)) from exc
    except MuseGenerationError as exc:
        raise HTTPException(502, str(exc)) from exc
    _remember_media_prompt(req, prompt, res)
    return {**_image_response(req, res, request), "account": _acc}


@app.post("/v1/images/edits")
async def images_edits(request: Request, _=Depends(auth)):
    """OpenAI 兼容的图生图/图像编辑接口，兼容 multipart/form-data 与 application/json。"""
    content_type = request.headers.get("content-type", "").lower()
    prompt = ""
    model = "muse-image"
    size = None
    aspect_ratio = None
    response_format = "url"
    timeout = None
    ref_image_data: list[str] = []
    async_mode = False
    thread_fields = {}
    n = 1
    stream_mode = False

    if "multipart/form-data" in content_type:
        form = await request.form(
            max_files=MAX_REFERENCE_IMAGES, max_fields=20)
        try:
            async_mode = form.get("async", False)
            n = form.get("n", 1)
            stream_mode = form.get("stream", False)
            thread_fields = {k: form.get(k) for k in ("account_id", "thread_id", "previous_task_id")}
            prompt = form.get("prompt") or ""
            model = form.get("model") or "muse-image"
            size = form.get("size")
            aspect_ratio = form.get("aspect_ratio")
            response_format = form.get("response_format") or "url"
            timeout = form.get("timeout") or None
            # image 可重复提交；video / audio / file 同样可重复，按字段顺序排在 image 之后
            img_fields = [(name, value) for name in ("image", "image[]", "video", "audio", "file")
                          for value in form.getlist(name)]
            if len(img_fields) > MAX_REFERENCE_IMAGES:
                raise HTTPException(400, f"参考素材最多 {MAX_REFERENCE_IMAGES} 个（当前 {len(img_fields)} 个）")
            total_upload_bytes = 0
            mib = 1024 * 1024
            for index, (name, img_field) in enumerate(img_fields):
                if img_field and hasattr(img_field, "read"):
                    ref_mime = (getattr(img_field, "content_type", "") or "").split(";", 1)[0].strip().lower()
                    if ref_mime and ref_mime not in REFERENCE_MIME_EXT and not _generic_upload_mime(ref_mime):
                        raise HTTPException(400, f"{name}[{index}] 文件类型不受支持（{ref_mime}）")
                    content = await img_field.read(MAX_REFERENCE_IMAGE_BYTES + 1)
                    if len(content) > MAX_REFERENCE_IMAGE_BYTES:
                        raise HTTPException(400, f"{name}[{index}] 超过 {MAX_REFERENCE_IMAGE_BYTES // mib} MiB 限制")
                    total_upload_bytes += len(content)
                    if total_upload_bytes > MAX_REFERENCE_TOTAL_BYTES:
                        raise HTTPException(400, f"参考素材总大小超过 {MAX_REFERENCE_TOTAL_BYTES // mib} MiB 限制")
                    ref_mime = ref_mime or "application/octet-stream"
                    ref_image_data.append(
                        f"data:{ref_mime};base64,{base64.b64encode(content).decode('ascii')}")
                elif isinstance(img_field, str) and img_field.strip():
                    ref_image_data.append(img_field.strip())
                else:
                    raise HTTPException(400, f"{name}[{index}] 不是有效素材引用")
        finally:
            await form.close()

    else:
        body = await _media_request_body(request)
        n = body.get("n", 1)
        stream_mode = body.get("stream", False)
        thread_fields = {k: body.get(k) for k in ("account_id", "thread_id", "previous_task_id")}
        async_mode = body.get("async", False)
        prompt = body.get("prompt") or ""
        model = body.get("model") or "muse-image"
        size = body.get("size")
        aspect_ratio = body.get("aspect_ratio")
        response_format = body.get("response_format") or "url"
        timeout = body.get("timeout")
        raw_images = body.get("images")
        if raw_images is not None and not isinstance(raw_images, list):
            raise HTTPException(400, "images 必须是数组")
        legacy = [body.get("reference_image"), body.get("image_url"), body.get("image")]
        ref_image_data = _reference_list(raw_images, legacy, "images", {
            name: body.get(name) for name in ("videos", "audios", "files")})

    if (isinstance(prompt, str) and not prompt.strip() and not ref_image_data
            and not any(thread_fields.get(k) for k in ("thread_id", "previous_task_id"))):
        raise HTTPException(400, "请提供 prompt、参考图片或需要继续的旁聊；空图片编辑请求不会启动生成")
    if not prompt:
        prompt = "参考此图片并进行生图创作"

    req_obj = ImageRequest(
        prompt=prompt,
        n=n,
        stream=stream_mode,
        model=model,
        size=size,
        aspect_ratio=aspect_ratio,
        response_format=response_format,
        timeout=timeout,
        images=ref_image_data,
        **thread_fields,
        **{"async": async_mode}
    )
    thread_options = _generation_thread_options(req_obj)
    ref_image_data = await asyncio.to_thread(
        _prepare_reference_images, ref_image_data)
    full_prompt = build_image_prompt(req_obj, _reference_kinds(ref_image_data))
    gen_timeout = generation_timeout("image", req_obj.timeout)
    if req_obj.async_:
        return _queue_image(req_obj, full_prompt, ref_image_data)
    try:
        res, _acc = await asyncio.to_thread(
            _run_generation, full_prompt, "image", gen_timeout,
            reference_images=ref_image_data, **thread_options)
    except MuseAuthError as exc:
        raise HTTPException(401, str(exc)) from exc
    except MuseGenerationError as exc:
        raise HTTPException(502, str(exc)) from exc

    _remember_media_prompt(req_obj, full_prompt, res)
    return {**_image_response(req_obj, res, request), "account": _acc}


# ------------------------- 生视频（异步任务） -------------------------
async def _media_request_body(request: Request) -> dict:
    """Accept SDK-style file uploads alongside the existing JSON references."""
    if "multipart/form-data" not in request.headers.get("content-type", "").lower():
        try:
            body = await request.json()
        except (ValueError, UnicodeError) as exc:
            raise HTTPException(400, "请求体必须是 JSON 对象或 multipart/form-data") from exc
        if not isinstance(body, dict):
            raise HTTPException(400, "请求体必须是 JSON 对象")
        return body
    form = await request.form(max_files=MAX_REFERENCE_IMAGES, max_fields=40)
    aliases = {"image": "images", "image[]": "images", "audio": "audios", "file": "files"}
    groups = {"images", "videos", "audios", "files"}
    references = groups | set(aliases) | {"input_reference", "video"}
    body, total_bytes, total_refs = {}, 0, 0
    try:
        for name in form:
            values = form.getlist(name)
            if name not in references and len(values) != 1:
                raise HTTPException(400, f"{name} 只能提供一个值")
            for value in values:
                if hasattr(value, "read"):
                    if name not in references:
                        raise HTTPException(400, f"{name} 不接受文件")
                    data = await value.read(MAX_REFERENCE_IMAGE_BYTES + 1)
                    if not data or len(data) > MAX_REFERENCE_IMAGE_BYTES:
                        raise HTTPException(400, "参考素材为空或超过 40 MiB 限制")
                    total_bytes += len(data)
                    if total_bytes > MAX_REFERENCE_TOTAL_BYTES:
                        raise HTTPException(400, "参考素材总大小超过 100 MiB 限制")
                    mime = (value.content_type or "application/octet-stream").split(";", 1)[0].strip().lower()
                    value = f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
                elif name in references and isinstance(value, str) and value.lstrip().startswith(("[", "{")):
                    try:
                        value = json.loads(value)
                    except ValueError as exc:
                        raise HTTPException(400, f"{name} 的 JSON 格式无效") from exc
                target = aliases.get(name, name)
                if target in groups:
                    items = value if isinstance(value, list) else [value]
                    body.setdefault(target, []).extend(items)
                    total_refs += len(items)
                else:
                    if target in body:
                        raise HTTPException(400, f"{name} 只能提供一个值，多图请使用 images")
                    body[target] = value
                    if name in references:
                        total_refs += 1
                if total_refs > MAX_REFERENCE_IMAGES:
                    raise HTTPException(400, "参考素材最多 10 个")
        return body
    finally:
        await form.close()


def _validated_video_request(body: dict) -> VideoRequest:
    try:
        return VideoRequest(**body)
    except ValidationError as exc:
        detail = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
        raise HTTPException(400, detail) from exc


def _video_openapi(operation: bool = False, source_in_url: bool = False) -> dict:
    schema = VideoRequest.model_json_schema()
    if operation and not source_in_url:
        schema["properties"]["video"] = {
            "description": "Video URL / data URL or a completed local task reference",
            "oneOf": [{"type": "string"}, {"type": "object", "properties": {
                "id": {"type": "string"}, "video_url": {"type": "string"}}}]}
        schema["required"] = ["prompt", "video"]
    multipart = copy.deepcopy(schema)
    for name in ("images", "videos", "audios", "files"):
        multipart["properties"][name] = {"type": "array", "items": {"type": "string", "format": "binary"}}
    multipart["properties"]["input_reference"] = {"type": "string", "format": "binary"}
    if operation and not source_in_url:
        multipart["properties"]["video"] = {"type": "string", "format": "binary"}
    return {"requestBody": {"required": True, "content": {
        "application/json": {"schema": schema}, "multipart/form-data": {"schema": multipart}}}}


@app.post("/v1/videos", openapi_extra=_video_openapi())
@app.post("/v1/videos/generations", openapi_extra=_video_openapi())
async def create_video_http(request: Request, _=Depends(auth)):
    return await create_video(_validated_video_request(await _media_request_body(request)))


def _saved_video_reference(task_id: str) -> str:
    task = store.get_task(task_id)
    if not task or task.get("kind") != "video":
        raise HTTPException(404, "参考视频任务不存在")
    if task.get("status") != "completed":
        raise HTTPException(409, "参考视频任务尚未完成")
    result = task.get("result") or {}
    name = result.get("filename") or ""
    if not name or name != os.path.basename(name):
        raise HTTPException(404, "参考视频文件不存在")
    path = _media_path(name)
    try:
        with open(path, "rb") as source:
            data = source.read(MAX_REFERENCE_IMAGE_BYTES + 1)
    except OSError as exc:
        raise HTTPException(404, "参考视频文件已清理，请重新上传") from exc
    if len(data) > MAX_REFERENCE_IMAGE_BYTES:
        raise HTTPException(400, "参考视频超过 40 MiB 限制")
    return f"data:application/octet-stream;base64,{base64.b64encode(data).decode('ascii')}"


async def _video_operation(request: Request, mode: str, source_task_id: str | None = None):
    body = await _media_request_body(request)
    source = body.pop("video", None)
    original_id = source_task_id or (source.get("id") if isinstance(source, dict) else
                                    source if isinstance(source, str) and source.startswith("task_") else None)
    if source_task_id:
        if source is not None:
            raise HTTPException(400, "URL 已指定视频任务，不能再提供 video")
        source = {"id": source_task_id}
    if isinstance(source, dict) and source.get("id"):
        if any(source.get(k) for k in ("url", "video_url", "data")):
            raise HTTPException(400, "video.id 与视频 URL 只能选择一个")
        source = await asyncio.to_thread(_saved_video_reference, str(source["id"]))
    elif isinstance(source, str) and source.startswith("task_"):
        source = await asyncio.to_thread(_saved_video_reference, source)
    else:
        source = _image_value(source)
    if not source:
        raise HTTPException(400, "需要提供 video 文件、URL 或已完成任务的 {id: task_id}")
    others = body.get("videos") or []
    if not isinstance(others, list):
        raise HTTPException(400, "videos 必须是数组")
    body["videos"] = [source, *others]
    body["video_mode"] = mode
    result = await create_video(_validated_video_request(body))
    if original_id and mode == "edit":
        store.update_task(result["id"], remixed_from_video_id=original_id)
        result["remixed_from_video_id"] = original_id
    return result


@app.post("/v1/videos/edits", openapi_extra=_video_openapi(operation=True))
async def edit_video(request: Request, _=Depends(auth)):
    return await _video_operation(request, "edit")


@app.post("/v1/videos/extensions", openapi_extra=_video_openapi(operation=True))
async def extend_video(request: Request, _=Depends(auth)):
    return await _video_operation(request, "extend")


@app.post("/v1/videos/{task_id}/remix", openapi_extra=_video_openapi(operation=True, source_in_url=True))
async def remix_video(task_id: str, request: Request, _=Depends(auth)):
    return await _video_operation(request, "edit", task_id)


def _video_size(req: VideoRequest) -> str:
    value = (req.size or "").strip().lower()
    if re.fullmatch(r"[1-9]\d{1,4}x[1-9]\d{1,4}", value):
        return value
    return {"16:9": "1280x720", "9:16": "720x1280", "1:1": "720x720",
            "4:3": "960x720", "3:4": "720x960", "21:9": "1680x720"}.get(
                video_ratio(req.aspect_ratio, req.size), "1280x720")


def _video_response(task: dict, request: Request = None) -> dict:
    """Project stored jobs onto the OpenAI Video resource; keep extension fields."""
    out = dict(task)
    status = {"processing": "in_progress", "running": "in_progress", "pending": "queued",
              "succeeded": "completed", "success": "completed", "done": "completed"}.get(
                  task.get("status"), task.get("status") or "queued")
    error = task.get("error")
    if error is not None and not isinstance(error, dict):
        error = {"code": "video_generation_failed", "message": str(error)}
    out.update(object="video", status=status, error=error,
               model=task.get("model") or "muse-video",
               seconds=str(task.get("seconds") or 5), size=_video_size(VideoRequest(prompt="video", size=task.get("size"))),
               completed_at=(task.get("video_completed_at") or task.get("completed_at") or
                             task.get("updated_at")) if status == "completed" else None,
               expires_at=None, remixed_from_video_id=task.get("remixed_from_video_id"),
               progress=100 if status == "completed" else int(task.get("progress") or 0))
    if status == "in_progress":
        out["progress"] = max(out["progress"], 15)
    result = task.get("result") if isinstance(task.get("result"), dict) else {}
    url = task.get("url") or result.get("url")
    if result.get("filename"):
        url = media_url(result["filename"], request)
    if url:
        out["url"] = url
        out["video"] = {**(task.get("video") or {}), "url": url}
        out["result"] = {**result, "url": url}
    return out


@app.get("/v1/videos")
def list_videos(limit: int = 20, after: str | None = None, order: str = "desc", request: Request = None, _=Depends(auth)):
    if not 1 <= limit <= 100 or order not in ("asc", "desc"):
        raise HTTPException(400, "limit 必须为 1–100，order 必须为 asc 或 desc")
    tasks = [dict(task) for task in list(store.tasks.values()) if task.get("kind") == "video"]
    tasks.sort(key=lambda task: (task.get("created_at") or 0, task["id"]), reverse=order == "desc")
    if after:
        index = next((i for i, task in enumerate(tasks) if task["id"] == after), None)
        if index is None:
            raise HTTPException(404, "分页任务不存在")
        tasks = tasks[index + 1:]
    page = tasks[:limit]
    return {"object": "list", "data": [_video_response(task, request) for task in page],
            "first_id": page[0]["id"] if page else None, "last_id": page[-1]["id"] if page else None,
            "has_more": len(tasks) > limit}


async def create_video(req: VideoRequest, _=Depends(auth)):
    thread_options = _generation_thread_options(req)
    live_video_accounts = [
        a for a in store.accounts
        if a.get("enabled", True) and a.get("cookies") and a.get("ok") is not False
    ]
    if live_video_accounts and not store.has_non_cooling_video_account():
        earliest = store.earliest_video_cooldown()
        now_s = int(time.time())
        if earliest and earliest > now_s:
            wake = store.format_cooldown_wake(earliest, now_s)
            detail = f"无可用渠道：当前可用账号的视频额度均在冷却中，最早于 {wake} 自动恢复"
        else:
            detail = "无可用渠道：暂无未冷却的可用视频账号，请稍后再试或导入新账号"
        raise HTTPException(503, detail=detail)

    ref_images = await asyncio.to_thread(
        _prepare_reference_images, _video_references(req))
    kinds = _reference_kinds(ref_images)
    if (req.video_mode or "").strip().lower() in ("edit", "restyle", "编辑", "extend", "continue", "续拍", "延长") and "video" not in kinds:
        raise HTTPException(400, "视频编辑或续拍需要上传至少一段参考视频")
    if (req.video_mode or "").strip().lower() in ("edit", "restyle", "编辑"):
        ref_images, kinds = videos_first(ref_images, kinds)

    prompt = build_video_prompt(req, kinds)
    req_dur = req.duration if req.duration is not None else req.seconds
    timeout = generation_timeout("video", req.timeout, req_dur)
    queue_timeout = QUEUE_POLICY.settings()["queue_timeout"]
    with VIDEO_TASK_LOCK:
        if sum(t.get("kind") == "video" and t.get("status") in ("queued", "processing")
               for t in list(store.tasks.values())) >= 8:
            raise HTTPException(429, "Video queue is full; retry later")
        task = store.create_task("video", req.prompt)
        store.update_task(task["id"], api_prompt=prompt, queue_elapsed=0.0, progress=10,
                          generation_timeout=timeout, queue_timeout=queue_timeout,
                          model=req.model, seconds=video_seconds(req_dur), size=_video_size(req),
                          video_mode=req.video_mode)

    def worker():
        timing = TaskTiming(store, task["id"])
        def _on_acquired():
            timing.acquired()
            store.update_task(task["id"], progress=15)
        try:
            def prog_cb(p):
                store.update_task(task["id"], progress=p)
            res, acc_id = _run_generation(prompt, "video", timeout, on_progress=prog_cb,
                                          reference_images=ref_images, on_acquired=_on_acquired, on_account=timing.account,
                on_queue=timing.queued, on_error=timing.error, **thread_options)
            vurl = media_url(res["filename"])
            actual_size = (f"{res['w']}x{res['h']}" if isinstance(res.get("w"), int) and isinstance(res.get("h"), int)
                           and res["w"] > 0 and res["h"] > 0 else _video_size(req))
            _remember_media_prompt(req, prompt, res, task["id"], size=actual_size, seconds=video_seconds(req_dur))
            store.update_task(task["id"], status="completed", progress=100, account=acc_id, size=actual_size,
                              **_thread_metadata(res),
                              **timing.finish(),
                              video_completed_at=res.get("video_completed_at"), url=vurl,
                              video={"url": vurl},
                              result={"url": vurl, **_thread_metadata(res),
                                      "filename": res["filename"],
                                      "bytes": res["size"], "kind": res["kind"]})
        except Exception as exc:  # noqa: BLE001
            store.update_task(task["id"], status="failed",
                              **timing.finish(), error=str(exc))

    threading.Thread(target=worker, daemon=True).start()
    return _video_response({**task, "task_id": task["id"], "status": "queued", "progress": 10,
                            "model": req.model, "seconds": video_seconds(req_dur), "size": _video_size(req),
                            "generation_timeout": timeout, "queue_timeout": queue_timeout})


@app.get("/v1/videos/{task_id}")
@app.get("/v1/videos/generations/{task_id}")
def get_video(task_id: str, request: Request = None, _=Depends(auth)):
    t = store.get_task(task_id)
    if not t or t.get("kind") != "video":
        raise HTTPException(404, "task 不存在")
    return _video_response(t, request)


@app.get("/v1/videos/{task_id}/content")
@app.head("/v1/videos/{task_id}/content")
def get_video_content(task_id: str, variant: str = "video", _=Depends(auth)):
    """OpenAI Videos 兼容取片：把任务结果作为 video/mp4 流返回。

    网关（New API / One API 等）在拿不到上游直链时，会退回到
    `GET /v1/videos/{task_id}/content`；补上这个路由后，网关即可代理成片，
    不必再把结果地址写回它自己的 /content（那会形成 410 代理回环）。
    """
    if variant != "video":
        raise HTTPException(400, "目前只支持 variant=video，不支持缩略图或分镜下载")
    t = store.get_task(task_id)
    if not t:
        raise HTTPException(404, "task 不存在")
    if t.get("kind") and t.get("kind") != "video":
        raise HTTPException(404, "该任务不是视频任务")
    result = t.get("result") if isinstance(t.get("result"), dict) else {}
    url = t.get("url") or result.get("url") or ""
    name = result.get("filename") or os.path.basename(str(url).split("?", 1)[0])
    from urllib.parse import unquote
    name = unquote(str(name or ""))
    if not name:
        raise HTTPException(404, "该任务还没有可用的视频文件")
    try:
        path = _media_path(name)
    except HTTPException as exc:
        raise HTTPException(404, "该任务的视频文件名无效") from exc
    if not os.path.isfile(path):
        raise HTTPException(404, "文件不存在")
    mime = "video/webm" if name.lower().endswith(".webm") else "video/quicktime" if name.lower().endswith(".mov") else "video/mp4"
    return FileResponse(path, media_type=mime, filename=name,
                        headers={"Cache-Control": "private, no-store"})


# ------------------------- 对话（OpenAI 兼容） -------------------------
def _sse(obj: dict) -> str:
    return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"


def _chat_chunk(cid: str, created: int, model: str, delta: dict,
                finish: str | None = None) -> dict:
    return {"id": cid, "object": "chat.completion.chunk", "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}], "usage": None}


def _want_usage(stream_options) -> bool:
    """下游（LangChain、部分 SDK / 智能体框架）会带
    `stream_options.include_usage=true`，要求在 [DONE] 之前补一个
    `choices: []` + `usage` 的分片。不发的话少数框架会一直等 usage 而卡住。"""
    if isinstance(stream_options, dict):
        return bool(stream_options.get("include_usage"))
    return False


_CJK_CHARS = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff]")
_ZERO_USAGE = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


def estimate_tokens(text: str | None) -> int:
    """粗估 token：CJK 字符每字 1 个，其余每 4 个字符 1 个（向上取整）。不是真实计量。"""
    if not text:
        return 0
    cjk = len(_CJK_CHARS.findall(text))
    return cjk + -(-(len(text) - cjk) // 4)


def _chat_usage(prompt: str, completion: str) -> dict:
    """MUSE2API_ESTIMATE_USAGE=1 时返回估算用量，否则保持原来的全 0。"""
    if not CFG.estimate_usage:
        return dict(_ZERO_USAGE)
    p, c = estimate_tokens(prompt), estimate_tokens(completion)
    return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c}


def _usage_headers(headers: dict | None = None) -> dict:
    out = dict(headers or {})
    if CFG.estimate_usage:
        out["X-Muse2api-Usage"] = "estimated"
    return out


def _pace_text(text: str, chunk_size: int = 2, delay: float = 0.012):
    """把大块文本平滑切分为仿原生 LLM 打字机的微流式 Token。
    若传入文本本身微小（<= 3 字），直接秒级放行，零延迟；
    若传入文本是大块（如 DOM 批量刷新），按每 chunk_size 字间隔 delay 平滑输出。
    """
    if not text:
        return
    if len(text) <= 3 or delay <= 0:
        yield text
        return
    for i in range(0, len(text), chunk_size):
        yield text[i:i + chunk_size]
        if i + chunk_size < len(text):
            time.sleep(delay)


_SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}


@app.post("/v1/chat/completions")
async def chat_completions(req: ChatRequest, response: Response = None, _=Depends(auth)):
    """OpenAI 兼容的普通问答接口；不支持自主 Agent 工具执行。

    说明：muse.ai 网页是**自动路由**的 agent，界面上没有模型选择器，所有请求
    都会落到同一个网页助手（自称 Koda，底层是 Muse 系列语言模型）。所以
    `model` 字段只用于兼容下游，不影响路由结果。

    请求中的 tools/tool_choice 被忽略，始终按普通问答返回正文；
    不伪造 tool_calls，也不将回答中的 JSON 转成工具执行请求。

    对话与生图/生视频共用同一个浏览器实例，靠 `GEN_LOCK` 串行。
    """
    prompt = build_chat_prompt(req.messages) or (req.prompt or "").strip()
    if not prompt:
        raise HTTPException(400, "messages 为空")

    # Ignore tools/tool_choice: Muse does not support structured function calls.

    # 图片先校验/归一成 Data URL（非法或超限直接 400），纯文本时这里什么都不做。
    refs = chat_images(req.messages)
    images = await asyncio.to_thread(_prepare_reference_images, refs) if refs else []

    model = resolve_model(req.model, default="muse-spark")
    timeout = generation_timeout("chat", req.timeout)
    acc = store.pick_account(rotate=True)
    if not acc:
        raise HTTPException(400, "没有可用账号，请先在管理页面导入 cookie")

    cid = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())
    acc_id = acc["id"]
    cookies = acc["cookies"]
    expires = acc.get("cookies_exp")

    if req.stream:
        def sync_stream():
            try:
                # 握手建立瞬间立即发送 role: assistant 首包，让下游客户端秒级捕获光标
                yield _sse(_chat_chunk(cid, created, model, {"role": "assistant"}))

                raw_out: list[str] = []

                def _tee(gen):
                    for piece in gen:
                        if piece is not None:
                            raw_out.append(piece)
                        yield piece

                stream_gen = _tee(safe_chat_stream(
                    cookies, prompt, expires, timeout, account_id=acc_id,
                    reference_images=images, heartbeat_interval=15))
                for chunk in stream_gen:
                    if chunk is None:
                        yield ": keep-alive\n\n"
                        continue
                    for piece in _pace_text(chunk):
                        yield _sse(_chat_chunk(cid, created, model, {"content": piece}))
                yield _sse(_chat_chunk(cid, created, model, {}, finish="stop"))
                if _want_usage(req.stream_options):
                    yield _sse({"id": cid, "object": "chat.completion.chunk",
                                "created": created, "model": model,
                                "choices": [],
                                "usage": _chat_usage(prompt, "".join(raw_out))})
                yield "data: [DONE]\n\n"
                store.mark(acc_id, True, "")
            except MuseAuthError as exc:
                store.mark(acc_id, False, str(exc))
                yield _sse({"error": {"message": str(exc), "type": "authentication_error", "param": None, "code": "401"}})
                yield "data: [DONE]\n\n"
            except MuseGenerationError as exc:
                store.mark(acc_id, True, f"助手超时: {str(exc)[:60]}")
                try:
                    engine.reset_thread()
                except Exception:
                    pass
                yield _sse({"error": {"message": str(exc), "type": "server_error", "param": None, "code": "502"}})
                yield "data: [DONE]\n\n"
            except Exception as exc:
                log.exception("Chat stream failed")
                yield _sse({"error": {"message": "内部错误，请检查服务日志", "type": "server_error", "param": None, "code": "500"}})
                yield "data: [DONE]\n\n"
        return StreamingResponse(sync_stream(), media_type="text/event-stream",
                                 headers=_usage_headers(_SSE_HEADERS))

    def run() -> str:
        return "".join(safe_chat_stream(
            cookies, prompt, expires, timeout, account_id=acc_id,
            reference_images=images))

    try:
        text = await asyncio.to_thread(run)
    except MuseAuthError as exc:
        raise HTTPException(401, str(exc))
    except MuseGenerationError as exc:
        raise HTTPException(502, str(exc))

    usage = _chat_usage(prompt, text)
    if response is not None:
        response.headers.update(_usage_headers())
    return {"id": cid, "object": "chat.completion", "created": created,
            "model": model,
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": text}}],
            "usage": usage}


def _responses_messages(req: ResponsesRequest) -> list[ChatMessage]:
    """把 Responses API 的 instructions / input 归一成 messages。"""
    msgs: list[ChatMessage] = []
    if req.instructions:
        msgs.append(ChatMessage(role="system", content=req.instructions))
    inp = req.input
    if isinstance(inp, str):
        msgs.append(ChatMessage(role="user", content=inp))
        return msgs
    if isinstance(inp, list):
        for item in inp:
            if isinstance(item, str):
                msgs.append(ChatMessage(role="user", content=item))
                continue
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if item.get("role"):                      # message 形态
                msgs.append(ChatMessage(role=item["role"],
                                        content=item.get("content")))
            elif itype == "input_text":
                msgs.append(ChatMessage(role="user", content=item.get("text")))
            elif itype == "input_image":              # 顶层图片输入项
                msgs.append(ChatMessage(role="user", content=[item]))
            elif itype == "function_call_output":
                msgs.append(ChatMessage(role="user", content="【工具执行结果】\n"
                                        + str(item.get("output") or "")))
            elif itype == "function_call":
                msgs.append(ChatMessage(role="assistant", content="【请求调用工具】"
                                        + str(item.get("name") or "")))
    return msgs


def _sse_event(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@app.post("/v1/responses")
async def responses_api(req: ResponsesRequest, response: Response = None, _=Depends(auth)):
    """OpenAI Responses API —— 新版 Codex 默认走这个端点。

    只实现 Codex 实际用到的子集：文本进 → 文本出（含流式事件）。
    muse.ai 不会返回结构化的 tool_calls，关于工具调用的边界见 README。
    """
    if req.previous_response_id:
        raise HTTPException(400, "尚不支持 previous_response_id，请在 input 中提供完整历史")
    messages = _responses_messages(req)
    prompt = build_chat_prompt(messages)
    if not prompt:
        raise HTTPException(400, "input 为空")

    # 同 /v1/chat/completions：input_image 走真实的图片上传，纯文本零开销。
    refs = chat_images(messages)
    images = await asyncio.to_thread(_prepare_reference_images, refs) if refs else []

    model = resolve_model(req.model, default="muse-spark")
    timeout = generation_timeout("chat", req.timeout)
    acc = store.pick_account(rotate=True)
    if not acc:
        raise HTTPException(400, "没有可用账号，请先在管理页面导入 cookie")

    rid = "resp_" + uuid.uuid4().hex[:24]
    mid = "msg_" + uuid.uuid4().hex[:24]
    created = int(time.time())
    acc_id, cookies, expires = acc["id"], acc["cookies"], acc.get("cookies_exp")

    def envelope(status: str, text: str = "", error: dict | None = None) -> dict:
        done = status == "completed"
        u = _chat_usage(prompt, text) if done else _ZERO_USAGE
        return {"id": rid, "object": "response", "created_at": created,
                "status": status, "model": model, "error": error, "incomplete_details": None,
                "completed_at": int(time.time()) if done else None, "access_programs": None,
                "instructions": req.instructions, "metadata": req.metadata or {},
                "tools": [], "tool_choice": "none", "parallel_tool_calls": False,
                "temperature": req.temperature, "top_p": req.top_p,
                "text": {"format": {"type": "text"}}, "truncation": "disabled",
                "store": False, "previous_response_id": None, "max_output_tokens": req.max_output_tokens,
                "output": [{"type": "message", "id": mid, "role": "assistant",
                            "status": "completed" if done else "incomplete" if status == "failed" else "in_progress",
                            "content": ([{"type": "output_text", "text": text,
                                          "annotations": []}] if text else [])}],
                "usage": {"input_tokens": u["prompt_tokens"],
                          "output_tokens": u["completion_tokens"],
                          "total_tokens": u["total_tokens"]}}

    if req.stream:
        def sync_stream():
            sequence = 0
            full = ""
            def event(name, data):
                nonlocal sequence
                value = _sse_event(name, {**data, "sequence_number": sequence})
                sequence += 1
                return value
            try:
                initial = {**envelope("in_progress"), "output": []}
                yield event("response.created", {
                    "type": "response.created",
                    "response": initial})
                yield event("response.in_progress", {
                    "type": "response.in_progress", "response": initial})
                yield event("response.output_item.added", {
                    "type": "response.output_item.added", "output_index": 0,
                    "item": {"id": mid, "type": "message", "role": "assistant",
                             "status": "in_progress", "content": []}})
                yield event("response.content_part.added", {
                    "type": "response.content_part.added", "item_id": mid,
                    "output_index": 0, "content_index": 0,
                    "part": {"type": "output_text", "text": "",
                             "annotations": []}})
                for chunk in safe_chat_stream(
                        cookies, prompt, expires, timeout, account_id=acc_id,
                    reference_images=images, heartbeat_interval=15):
                    if chunk is None:
                        yield ": keep-alive\n\n"
                        continue
                    full += chunk
                    yield event("response.output_text.delta", {
                        "type": "response.output_text.delta", "item_id": mid,
                        "output_index": 0, "content_index": 0, "delta": chunk})
                yield event("response.output_text.done", {
                    "type": "response.output_text.done", "item_id": mid,
                    "output_index": 0, "content_index": 0, "text": full})
                yield event("response.content_part.done", {
                    "type": "response.content_part.done", "item_id": mid,
                    "output_index": 0, "content_index": 0,
                    "part": {"type": "output_text", "text": full, "annotations": []}})
                yield event("response.output_item.done", {
                    "type": "response.output_item.done", "output_index": 0,
                    "item": {"id": mid, "type": "message", "role": "assistant",
                             "status": "completed",
                             "content": [{"type": "output_text", "text": full,
                                          "annotations": []}]}})
                yield event("response.completed", {
                    "type": "response.completed",
                    "response": envelope("completed", full)})
            except Exception as exc:  # noqa: BLE001
                log.warning("responses 流式失败: %s", exc)
                error = {"code": "authentication_error" if isinstance(exc, MuseAuthError) else "server_error",
                         "message": str(exc)}
                yield event("response.failed", {
                    "type": "response.failed",
                    "response": envelope("failed", full, error=error)})
        return StreamingResponse(sync_stream(), media_type="text/event-stream",
                                 headers=_usage_headers(_SSE_HEADERS))

    def run() -> str:
        return "".join(safe_chat_stream(
            cookies, prompt, expires, timeout, account_id=acc_id,
            reference_images=images))

    try:
        text = await asyncio.to_thread(run)
    except MuseAuthError as exc:
        raise HTTPException(401, str(exc))
    except MuseGenerationError as exc:
        raise HTTPException(502, str(exc))

    if response is not None:
        response.headers.update(_usage_headers())
    return envelope("completed", text)


class AnthropicMessagesRequest(BaseModel):
    model: str = "claude-3-5-sonnet-20241022"
    messages: list[dict] = Field(default_factory=list)
    system: Any = None
    max_tokens: int | None = 4096
    stream: bool = False
    temperature: float | None = None
    tools: list[dict] | None = None


@app.post("/v1/messages")
async def anthropic_messages(req: AnthropicMessagesRequest, response: Response = None, _=Depends(auth)):
    """Anthropic Messages API 兼容端点 —— 仅支持纯文本对话（含流式事件）。

    只实现纯文本子集：文本进 → 文本出（历史 tool_use / tool_result 块仅
    扁平化为纯文本上下文，不处理 req.tools，也不会返回结构化的 tool_use，
    固定输出 text_delta 与 stop_reason: "end_turn"）。
    关于工具调用的边界见 README。
    """
    system_text = ""
    if isinstance(req.system, str):
        system_text = req.system.strip()
    elif isinstance(req.system, list):
        parts = []
        for item in req.system:
            if isinstance(item, dict) and item.get("text"):
                parts.append(str(item["text"]))
            elif isinstance(item, str):
                parts.append(item)
        system_text = "\n".join(parts).strip()

    turns = []
    for m in req.messages:
        role = (m.get("role") or "").strip().lower()
        content = m.get("content")
        text = ""
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text_blocks = []
            for block in content:
                if isinstance(block, dict):
                    if block.get("type") == "text":
                        text_blocks.append(str(block.get("text") or ""))
                    elif block.get("type") == "tool_result":
                        content_sub = block.get("content")
                        if isinstance(content_sub, list):
                            sub_texts = [str(x.get("text") or "") for x in content_sub if isinstance(x, dict)]
                            text_blocks.append("【工具结果】\n" + "\n".join(sub_texts))
                        else:
                            text_blocks.append("【工具结果】\n" + str(content_sub or ""))
                    elif block.get("type") == "tool_use":
                        text_blocks.append(f"【调用工具 {block.get('name')}】: {json.dumps(block.get('input') or {}, ensure_ascii=False)}")
                elif isinstance(block, str):
                    text_blocks.append(block)
            text = "\n".join(text_blocks)
        if text.strip():
            turns.append((role, text.strip()))

    full_parts = []
    if system_text:
        full_parts.append(f"【系统设定】\n{system_text}\n")
    for r, t in turns:
        r_name = "User" if r == "user" else "Assistant"
        full_parts.append(f"{r_name}: {t}")
    prompt = "\n\n".join(full_parts)
    if not turns or not prompt:
        raise HTTPException(400, "messages 为空")

    model = resolve_model(req.model, default="muse-spark")
    acc = store.pick_account(rotate=True)
    if not acc:
        raise HTTPException(400, "没有可用账号，请先在管理页面导入 cookie")

    msg_id = "msg_" + uuid.uuid4().hex[:24]
    acc_id, cookies, expires = acc["id"], acc["cookies"], acc.get("cookies_exp")
    timeout = generation_timeout("chat")

    if req.stream:
        def sync_stream():
            try:
                start_usage = _chat_usage(prompt, "")
                yield _sse_event("message_start", {
                    "type": "message_start",
                    "message": {
                        "id": msg_id,
                        "type": "message",
                        "role": "assistant",
                        "content": [],
                        "model": model,
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {
                            "input_tokens": start_usage["prompt_tokens"],
                            "output_tokens": 0,
                        },
                    },
                })
                yield _sse_event("content_block_start", {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                })
                raw_out: list[str] = []
                for chunk in safe_chat_stream(cookies, prompt, expires, timeout, account_id=acc_id):
                    raw_out.append(chunk)
                    for piece in _pace_text(chunk):
                        yield _sse_event("content_block_delta", {
                            "type": "content_block_delta",
                            "index": 0,
                            "delta": {"type": "text_delta", "text": piece},
                        })
                yield _sse_event("content_block_stop", {"type": "content_block_stop", "index": 0})
                final_usage = _chat_usage(prompt, "".join(raw_out))
                yield _sse_event("message_delta", {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"output_tokens": final_usage["completion_tokens"]},
                })
                yield _sse_event("message_stop", {"type": "message_stop"})
            except MuseAuthError as exc:
                yield _sse_event("error", {"type": "error", "error": {"type": "authentication_error", "message": str(exc)}})
            except MuseGenerationError as exc:
                yield _sse_event("error", {"type": "error", "error": {"type": "api_error", "message": str(exc)}})
            except Exception as exc:  # noqa: BLE001
                log.warning("anthropic messages 流式失败: %s", exc)
                yield _sse_event("error", {"type": "error", "error": {"type": "api_error", "message": str(exc)}})

        return StreamingResponse(
            sync_stream(),
            media_type="text/event-stream; charset=utf-8",
            headers=_usage_headers(_SSE_HEADERS),
        )

    def run() -> str:
        return "".join(safe_chat_stream(cookies, prompt, expires, timeout, account_id=acc_id))

    try:
        text = await asyncio.to_thread(run)
    except MuseAuthError as exc:
        raise HTTPException(401, str(exc))
    except MuseGenerationError as exc:
        raise HTTPException(502, str(exc))

    usage = _chat_usage(prompt, text)
    if response is not None:
        response.headers.update(_usage_headers())
    return {
        "id": msg_id,
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {
            "input_tokens": usage["prompt_tokens"],
            "output_tokens": usage["completion_tokens"],
        },
    }


@app.get("/v1/media/{name}")
@app.head("/v1/media/{name}")
def get_media(name: str):
    p = _media_path(name)
    if not os.path.isfile(p):
        raise HTTPException(404, "文件不存在")
    return FileResponse(p)


@app.get("/admin/generation-queue")
def get_generation_queue(_=Depends(auth)):
    return QUEUE_POLICY.settings()

@app.put("/admin/generation-queue")
def save_generation_queue(req: QueueSettings, _=Depends(auth)):
    # Older clients updating only queue_timeout must preserve new timeout fields.
    QUEUE_POLICY.save(QueueSettings(**{**QUEUE_POLICY.settings(), **req.model_dump(exclude_unset=True)}))
    return QUEUE_POLICY.settings()

@app.get("/v1/media/{name}/thumbnail")
@app.head("/v1/media/{name}/thumbnail")
def get_media_thumbnail(name: str):
    _media_path(name)
    try:
        path = video_thumbnail(CFG.media_dir, os.path.join(CFG.data_dir, "thumbnails"), name)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except FileNotFoundError:
        raise HTTPException(404, "文件不存在")
    except ThumbnailUnavailable:
        raise HTTPException(503, "视频缩略图暂不可用")
    return FileResponse(path, media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=86400"})


def _clear_media_thumbnail(name: str):
    try:
        store.delete_media_metadata(name)
    except OSError:
        log.warning("Could not remove saved prompt for %s", name)
    try:
        clear_thumbnail(os.path.join(CFG.data_dir, "thumbnails"), name)
    except OSError:
        log.warning("Could not remove cached thumbnail for %s", name)


# ------------------------- 管理：总览 -------------------------
def _account_inventory() -> dict:
    """Runtime leases are separate from cached authentication health."""
    with ACCOUNT_POOL.cond:
        accounts = store.list_accounts()
        tasks = store.list_tasks(200)
        for account in accounts:
            aid = account["id"]
            account["busy"] = aid in ACCOUNT_POOL.busy_accounts
            if not account["busy"]:
                continue
            lease = ACCOUNT_POOL.lease_info.get(aid, {})
            task = next((t for t in tasks if t.get("account") == aid and t.get("status") in
                         ("queued", "processing", "running", "in_progress")), None)
            kind = (task or {}).get("kind") or lease.get("kind")
            account.update(busy_kind=kind, busy_since=(task or {}).get("started_at") or lease.get("started_at"),
                           busy_task_id=(task or {}).get("id"),
                           busy_reason={"video": "正在生成视频", "image": "正在生成图片", "chat": "正在回复对话",
                                        "maintenance": "正在检测账号或读取额度"}.get(kind, "账号正在执行任务或检测"))
        stats = store.stats()
        stats.update(busy=sum(a["busy"] for a in accounts),
                     available=sum(a.get("enabled", True) and a.get("ok") is True and not a["busy"]
                                   and a.get("essential_ok") is not False
                                   and (not a.get("expires_at") or a["expires_at"] > time.time()) for a in accounts))
        return {"accounts": accounts, "stats": stats}


@app.get("/admin/status")
def admin_status(_=Depends(auth)):
    base = _public_base()
    return {
        **_account_inventory(),
        "generation_queue": QUEUE_POLICY.settings(),
        "tasks": store.list_tasks(20),
        "media_count": len(os.listdir(CFG.media_dir))
        if os.path.isdir(CFG.media_dir) else 0,
        "browser_running": bool(engine.proc and engine.proc.poll() is None),
        "essential_cookies": list(ESSENTIAL_COOKIES),
        "base_url": f"{base}/v1" if base else "",
        "config": {"site": CFG.site_url, "cdp_port": CFG.cdp_port,
                   "image_timeout": generation_timeout("image"),
                   "video_timeout": generation_timeout("video"),
                   "chat_timeout": generation_timeout("chat"),
                   "video_timeout_tiers": [default_video_timeout(s, CFG.video_timeout) for s in (5, 15, 25)],
                   "host": CFG.host, "port": CFG.port,
                   "public_base": base},
    }


# ------------------------- 管理：账号池 -------------------------
@app.get("/admin/accounts")
def list_accounts(_=Depends(auth)):
    return _account_inventory()


@app.post("/admin/accounts")
def add_account(req: AccountRequest, _=Depends(auth)):
    proxy = req.proxy.configuration() if req.proxy else None
    added: list[dict] = []
    seen: list[dict] = []          # 本次导入的所有 cookie，用来检查核心项是否齐全

    if req.batch:
        for label, cookies in parse_batch(req.batch):
            acc = store.add_account(cookies, label)
            seen.append(cookies)
            added.append({"id": acc["id"], "label": acc["label"],
                          "cookie_count": len(cookies),
                          "expires_at": acc.get("expires_at")})

    cookies = dict(req.cookies)
    if req.cookie_header:
        cookies.update(parse_cookie_text(req.cookie_header))
    if cookies:
        acc = store.add_account(cookies, req.label, cookies_exp=req.expires)
        seen.append(cookies)
        added.append({"id": acc["id"], "label": acc["label"],
                      "cookie_count": len(cookies),
                      "expires_at": acc.get("expires_at")})

    if not added:
        raise HTTPException(400, "未解析到任何 cookie，请检查格式")

    if proxy:
        for account in added:
            store.update_account(account["id"], proxy=proxy)

    # 只要有一个账号把核心 cookie 凑齐就算通过（批量时按整体判断）
    missing = [n for n in ESSENTIAL_COOKIES
               if not any(n in c for c in seen)]
    return {"added": added, "count": len(added),
            "essential_missing": missing,
            "warning": (f"缺少核心 cookie：{', '.join(missing)}，该账号可能无法生成"
                        if missing else "")}


# One short-lived receipt per account; credentials are represented only by a hash.
_PROXY_TEST_RECEIPTS: dict[str, dict] = {}
_PROXY_TEST_RECEIPT_TTL = 300


def _proxy_test_identity(proxy: dict, cookies: dict | None) -> str:
    value = json.dumps({"proxy": proxy, "cookies": cookies or {}},
                       sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(value.encode()).hexdigest()


@app.patch("/admin/accounts/{aid}")
def patch_account(aid: str, req: AccountPatch, _=Depends(auth)):
    with ACCOUNT_POOL.cond:
        existing = store.get_account(aid)
        if not existing:
            raise HTTPException(404, "账号不存在")
        changes = {"label": req.label, "enabled": req.enabled}
        if "proxy" in req.model_fields_set:
            if aid in ACCOUNT_POOL.busy_accounts:
                raise HTTPException(409, "账号正在执行任务或检测，请稍后再修改代理")
            proxy = req.proxy.configuration(existing.get("proxy")) if req.proxy else {}
            if proxy != (existing.get("proxy") or {}):
                changes.update(proxy=proxy, synced_at=0, last_keepalive=0,
                               checked_at=0, proxy_status={}, ok=None,
                               note="代理已修改，请重新测试")
                if store.is_region_video_reason(str(existing.get("video_cooldown_reason") or "")):
                    changes.update(video_cooldown_until=0, video_cooldown_reason="",
                                   video_cooldown_cleared_at=int(time.time()))
                receipt = _PROXY_TEST_RECEIPTS.get(aid)
                if (proxy and receipt and 0 <= time.monotonic() - receipt["at"] <= _PROXY_TEST_RECEIPT_TTL
                        and receipt["identity"] == _proxy_test_identity(proxy, existing.get("cookies"))):
                    changes["proxy_status"] = dict(receipt["result"])
                    changes["note"] = "代理配置已保存，账号浏览器状态待测试"
                engine._last_http_renew.pop(aid, None)
            _PROXY_TEST_RECEIPTS.pop(aid, None)
        acc = store.update_account(aid, **changes)
        return store.public_account(acc)


@app.post("/admin/accounts/{aid}/proxy/test")
def test_account_proxy(aid: str, req: ProxyTestRequest | None = None, _=Depends(auth)):
    import ipaddress
    import requests
    with _account_operation(aid) as acc:
        proxy = req.proxy.configuration(acc.get("proxy")) if req is not None else _account_proxy(acc)
        if not proxy:
            raise HTTPException(400, "请输入代理链接或先保存该账号的代理")
        identity = _proxy_test_identity(proxy, acc.get("cookies"))
        result = {"ok": False, "proxy_configured": True, "proxy_reachable": False,
                  "exit_ip": None, "session_ok": None, "workspace_status": None}
        try:
            # Fixed HTTPS endpoint receives no Muse cookies or proxy credentials.
            with request_proxy_context(proxy) as proxy_options, requests.Session() as session:
                session.trust_env = False
                response = session.get("https://api.ipify.org?format=json",
                                       timeout=(5, 10), allow_redirects=False,
                                       **proxy_options)
            if response.status_code != 200:
                raise MuseProxyError("代理出口检测未成功，请检查代理连接或认证")
            result["exit_ip"] = str(ipaddress.ip_address(response.json()["ip"]))
            result["proxy_reachable"] = True
            checked = engine.renew_session_http(acc.get("cookies") or {}, acc.get("cookies_exp"),
                                                wake_vm=False, proxy=proxy)
            result.update(ok=True, session_ok=True, workspace_status=checked.get("status"),
                          message="代理出口与 Muse 会话检查通过；生成能力请使用账号测试和实际任务验证")
        except MuseAuthError:
            result.update(session_ok=False, message="代理可连接，但 Muse 会话认证失败，请重新导入 Cookie")
        except MuseProxyError as exc:
            result["message"] = str(exc)
        except MuseSessionUnavailable as exc:
            _persist_session_cookies(aid, exc.cookies, exc.cookies_exp)
            result.update(session_ok=False, message=str(exc))
        except MuseGenerationError as exc:
            result.update(session_ok=False, message=str(exc))
        except (requests.RequestException, ValueError, KeyError, TypeError):
            result["message"] = "代理出口检测失败，请检查代理地址、认证和网络"
        recorded = {**result, "checked_at": int(time.time())}
        tested_saved = False
        with ACCOUNT_POOL.cond:
            current = store.get_account(aid)
            if current and identity == _proxy_test_identity(proxy, current.get("cookies")):
                # Unsaved routes stay only in memory; saving the exact configuration may adopt this proof.
                _PROXY_TEST_RECEIPTS[aid] = {"identity": identity, "at": time.monotonic(),
                                           "result": dict(recorded)}
                tested_saved = proxy == _account_proxy(current)
                if tested_saved:
                    store.update_account(aid, proxy_status=dict(recorded))
        result["tested_saved_proxy"] = tested_saved
        return result


@app.delete("/admin/accounts/{aid}")
def del_account(aid: str, _=Depends(auth)):
    with ACCOUNT_POOL.cond:
        if aid in ACCOUNT_POOL.busy_accounts:
            raise HTTPException(409, "账号正在执行任务或检测，请结束后再删除")
        if not store.delete_account(aid):
            raise HTTPException(404, "账号不存在")
        _PROXY_TEST_RECEIPTS.pop(aid, None)
    return {"deleted": True, "id": aid}


@app.post("/admin/accounts/{aid}/test")
async def test_account(aid: str, _=Depends(auth)):
    """真实打开 muse.ai 验证该账号 cookie 是否仍可登录。"""
    acc = store.get_account(aid)
    if not acc:
        raise HTTPException(404, "账号不存在")
    if not acc.get("cookies"):
        raise HTTPException(400, "该账号没有 cookie")

    def _probe():
        with GEN_LOCK, _account_operation(aid) as acc:
            try:
                engine.start()
                engine.refresh(acc["cookies"], acc.get("cookies_exp"), account_id=aid)
                synced = _sync_cookies(aid)
                quota = None
                quota_error = None
                try:  # Session validity and quota readability are independent results.
                    quota = engine.quota(acc["cookies"],
                                         acc.get("cookies_exp"), account_id=aid)
                    if quota.get("found"):
                        quota["checked_at"] = int(time.time())
                        store.update_account(aid, quota=quota)
                    else:
                        quota_error = "额度面板未读到有效数据；旧缓存未覆盖"
                        quota = None
                except Exception as exc:  # noqa: BLE001
                    quota_error = f"{type(exc).__name__}；额度缓存未更新"
                store.mark(aid, True, "会话有效" + ("；额度读取失败" if quota_error else ""))
                return {"ok": True, "message": "会话有效，可正常生成",
                        "synced": synced, "quota": quota,
                        "quota_error": quota_error}
            except MuseAuthError as exc:
                store.mark(aid, False, str(exc)[:200])
                return {"ok": False, "message": str(exc)[:200]}
            except Exception as exc:  # noqa: BLE001
                store.touch_keepalive(aid, None, f"测试未确认（保留账号状态）: {str(exc)[:200]}")
                return {"ok": False, "message": str(exc)[:200]}

    res = await asyncio.to_thread(_probe)
    if not res["ok"]:
        return JSONResponse(res, status_code=200)
    return res


@app.post("/admin/accounts/{aid}/relogin")
async def relogin_account(aid: str, _=Depends(auth)):
    return await test_account(aid, _)


@app.post("/admin/accounts/{aid}/cookies")
def update_cookies(aid: str, payload: dict = Body(...), _=Depends(auth)):
    """更新某个账号的 cookie（用于会话过期后补新 cookie）。"""
    cookies = dict(payload.get("cookies") or {})
    if payload.get("cookie_header"):
        cookies.update(parse_cookie_text(payload["cookie_header"]))
    if not cookies:
        raise HTTPException(400, "未解析到 cookie")
    exp = {k: int(v) for k, v in (payload.get("expires") or {}).items()
           if _pos(v)}
    # 补入的是「全新会话」的 cookie，有效期估算锚点必须重置到当下，
    # 否则会沿用旧会话的锚点，把剩余天数算少。
    acc = store.update_account(aid, cookies=cookies, ok=None,
                               note="已更新 cookie",
                               expiry_anchor=int(time.time()),
                               cookies_exp=exp or None)
    if not acc:
        raise HTTPException(404, "账号不存在")
    return {"ok": True, "id": aid, "cookie_count": len(cookies),
            "expires_at": acc.get("expires_at")}


@app.post("/admin/relogin")
def relogin(_=Depends(auth)):
    acc = store.pick_account(rotate=True)
    if not acc:
        raise HTTPException(400, "没有可用账号")
    try:
        with GEN_LOCK, _account_operation(acc["id"]) as selected:
            engine.start()
            engine.refresh(selected["cookies"], selected.get("cookies_exp"), account_id=selected["id"])
            return {"ok": True, "account": selected["id"]}
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)


# ------------------------- 管理：额度 -------------------------
@app.post("/admin/accounts/{aid}/quota")
async def query_quota(aid: str, _=Depends(auth)):
    """打开 muse.ai 的 Settings 面板读该账号的额度（实时），并缓存到账号记录。

    返回例：{"plan":"Free plan","weekly_reset":"Sep 30",
             "weekly_used_pct":1,"extra_left":"2B tokens left",
             "extra_used_pct":0,"extra_expires":"never"}
    """
    acc = store.get_account(aid)
    if not acc:
        raise HTTPException(404, "账号不存在")
    if not acc.get("cookies"):
        raise HTTPException(400, "该账号没有 cookie")

    def _probe():
        with ACCOUNT_POOL.cond:
            if aid in ACCOUNT_POOL.busy_accounts:
                raise HTTPException(409, "账号正在执行任务或检测，额度暂沿用缓存；请结束后再查询")
        if not GEN_LOCK.acquire(blocking=False):
            raise HTTPException(409, "生成容量正在使用中，额度暂沿用缓存；请稍后查询")
        try:
            with _account_operation(aid) as acc:
                engine.start()
                q = engine.quota(acc["cookies"], acc.get("cookies_exp"), account_id=aid)
                if not q.get("found"):
                    raise MuseGenerationError("额度面板未读到有效数据；旧缓存未覆盖")
                q["checked_at"] = int(time.time())
                store.update_account(aid, quota=q)
                return q
        finally:
            GEN_LOCK.release()

    try:
        return await asyncio.to_thread(_probe)
    except HTTPException:
        raise
    except MuseAuthError as exc:
        store.mark(aid, False, str(exc)[:200])
        raise HTTPException(401, str(exc)) from exc
    except MuseGenerationError as exc:
        raise HTTPException(502, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"额度查询失败: {exc}") from exc


@app.post("/admin/accounts/{aid}/clear-cooldown")
async def clear_account_cooldown(aid: str, _=Depends(auth)):
    if not store.get_account(aid):
        raise HTTPException(404, "账号不存在")
    store.clear_video_cooldown(aid)
    return {"ok": True}


@app.post("/admin/quota")
async def query_any_quota(_=Depends(auth)):
    """用当前最久未用的可用账号查一次额度（同池账号共享同一 muse.ai 计划的
    通常只有一人使用时够用；多账号时建议按账号查）。"""
    acc = store.pick_account(rotate=True)
    if not acc:
        raise HTTPException(400, "没有可用账号")
    return await query_quota(acc["id"], _)


# ------------------------- 管理：接入信息 / API Key -------------------------
def _public_base() -> str:
    return (CFG.public_base or "").rstrip("/")


@app.get("/admin/apikey")
def get_apikey(_=Depends(auth)):
    base = _public_base()
    base_url = f"{base}/v1" if base else ""
    return {"api_key": CFG.api_key, "base_url": base_url,
            "models_url": f"{base}/v1/models" if base else "",
            "media_url": f"{base}/v1/media/{{name}}" if base else "/v1/media/{name}"}


_KEY_LOCK = threading.Lock()


def _data_key_file():
    if os.getenv("MUSE2API_DOCKER") == "1":
        return os.path.join(CFG.data_dir, "muse2api.key")
    return None


def _save_api_key(key: str):
    path = _data_key_file()
    if path is None:
        _persist_env("MUSE2API_KEY", key)
        return
    _atomic_secret(path, key + "\n")


def _atomic_secret(path: str, contents: str):
    # mkstemp creates a private file before any secret is written.
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".muse2api-key-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(contents)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _init_api_key():
    if API_KEY_FROM_ENV:
        return
    path = _data_key_file()
    if path:
        try:
            with open(path, encoding="utf-8") as f:
                saved = f.read().strip()
        except FileNotFoundError:
            pass
        else:
            if not saved or "\n" in saved:
                raise RuntimeError("持久化 API Key 文件无效，请恢复备份或显式配置 MUSE2API_KEY")
            CFG.api_key = saved
            return
    if not CFG.api_key or path:
        key = CFG.api_key or "m2a_" + secrets.token_hex(24)
        _save_api_key(key)
        CFG.api_key = key
        log.info("API Key 已保存至 %s，请在服务器本地查看", path or os.path.join(CFG.base_dir, ".env"))


@app.post("/admin/apikey/rotate")
def rotate_apikey(_=Depends(auth)):
    """Publish the new key only after its durable write succeeds."""
    if API_KEY_FROM_ENV and _data_key_file():
        raise HTTPException(409, "密钥由部署环境指定，请修改 MUSE2API_KEY 后重建容器或重启服务")
    with _KEY_LOCK:
        new_key = "m2a_" + secrets.token_hex(24)
        old = CFG.api_key
        _save_api_key(new_key)
        CFG.api_key = new_key
    return {"ok": True, "api_key": new_key, "previous": old,
            "message": "已生成新 Key 并立即生效；旧 Key 已失效，请更新下游项目"}


def _persist_env(key: str, value: str):
    """把配置写回 .env（保留其它行，原子替换）。"""
    path = os.path.join(CFG.base_dir, ".env")
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        lines = []
    found = False
    for i, ln in enumerate(lines):
        if ln.strip().startswith(key + "="):
            lines[i] = f"{key}={value}"
            found = True
    if not found:
        lines.append(f"{key}={value}")
    _atomic_secret(path, "\n".join(lines).strip() + "\n")


# ------------------------- 管理：Cookie 获取 -------------------------
@app.get("/admin/cookie-helper")
def cookie_helper(download: int = 0):
    """返回本机取 cookie 的助手脚本（进阶方式，需要装 Python）。"""
    p = os.path.join(BASE_DIR, "tools", "get_muse_cookie.py")
    if not os.path.isfile(p):
        raise HTTPException(404, "助手脚本缺失")
    headers = {}
    if download:
        headers["Content-Disposition"] = 'attachment; filename="get_muse_cookie.py"'
    return FileResponse(p, media_type="text/x-python", headers=headers)


@app.get("/admin/extension")
def extension_zip():
    """把浏览器扩展打包成 zip 返回（推荐方式，零命令行）。

    用户下载后解压 → chrome://extensions 开发者模式加载 → 点一下就导入 cookie。
    """
    src = os.path.join(BASE_DIR, "extension")
    if not os.path.isdir(src):
        raise HTTPException(404, "扩展目录缺失")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for root, dirs, names in os.walk(src):
            dirs.sort()
            for name in sorted(names):
                p = os.path.join(root, name)
                relative_path = os.path.relpath(p, src).replace(os.sep, "/")
                z.write(p, f"muse2api-extension/{relative_path}")
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition":
                 'attachment; filename="muse2api-extension.zip"',
                 "Cache-Control": "no-store"})


@app.get("/admin/extension/files")
def extension_files():
    """列出扩展目录内容（前端展示用）。"""
    src = os.path.join(BASE_DIR, "extension")
    if not os.path.isdir(src):
        raise HTTPException(404, "扩展目录缺失")
    files = []
    for root, dirs, names in os.walk(src):
        dirs.sort()
        for name in sorted(names):
            p = os.path.join(root, name)
            files.append(os.path.relpath(p, src).replace(os.sep, "/"))
    return {"files": sorted(files)}


# ------------------------- 管理：任务 / 媒体 -------------------------
@app.get("/admin/tasks")
def admin_tasks(limit: int = 50, _=Depends(auth)):
    return {"tasks": store.list_tasks(limit)}


@app.delete("/admin/tasks/{tid}")
def del_task(tid: str, _=Depends(auth)):
    try:
        if not store.delete_task(tid):
            raise HTTPException(404, "任务不存在")
    except TaskRunningError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"deleted": True}


@app.post("/admin/tasks/clear")
def clear_tasks(payload: dict = Body(default={}), _=Depends(auth)):
    return {"removed": store.clear_tasks(int(payload.get("keep") or 0))}


@app.get("/admin/media")
def admin_media(_=Depends(auth)):
    d = CFG.media_dir
    items = []
    metadata = store.list_media_metadata()
    if os.path.isdir(d):
        for name in os.listdir(d):
            try:
                p = _media_path(name)
            except HTTPException:
                continue
            if not os.path.isfile(p):
                continue
            ext = os.path.splitext(name)[1].lower()
            stat = os.stat(p)
            is_video = ext in VIDEO_FORMATS
            item = {"name": name, "url": media_url(name), "bytes": stat.st_size,
                    "mtime": int(stat.st_mtime), "kind": "video" if is_video else "image"}
            item.update(metadata.get(name, {}))
            if is_video:
                from urllib.parse import quote
                item["thumbnail_url"] = f"/v1/media/{quote(name, safe='')}/thumbnail?v={source_version(stat)}"
            items.append(item)
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return {"media": items, "count": len(items)}


@app.post("/admin/media/delete")
def delete_media(payload: dict = Body(default={}), _=Depends(auth)):
    names = payload.get("names", [])
    if isinstance(names, str):
        names = [names]
    if not isinstance(names, list):
        raise HTTPException(400, "names 必须是文件名数组")
    d = CFG.media_dir
    removed = 0
    errors = []
    for name in names:
        try:
            p = _media_path(name)
        except HTTPException:
            errors.append(f"非法文件名: {name}")
            continue
        if os.path.isfile(p):
            try:
                os.remove(p)
                _clear_media_thumbnail(name)
                removed += 1
            except OSError as e:
                errors.append(f"{name}: {str(e)}")
    return {"removed": removed, "errors": errors}


@app.delete("/admin/media/{name}")
def delete_single_media(name: str, _=Depends(auth)):
    p = _media_path(name)
    if not os.path.isfile(p):
        raise HTTPException(404, "文件不存在")
    try:
        os.remove(p)
        _clear_media_thumbnail(name)
        return {"status": "ok", "deleted": name}
    except OSError as e:
        raise HTTPException(500, f"删除失败: {e}")


# ------------------------- 前端页面 -------------------------
def _admin_html() -> str:
    p = os.path.join(BASE_DIR, "admin.html")
    try:
        with open(p, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ("<!doctype html><meta charset=utf-8><body style='background:#0b0f19;"
                "color:#e6e8ee;font-family:system-ui;padding:40px'>"
                "<h2>muse2api</h2><p>管理页面文件 admin.html 缺失。</p>"
                "<p>接口可用：<code>/v1/images/generations</code>、"
                "<code>/v1/videos</code></p></body>")


@app.get("/", response_class=HTMLResponse)
def index():
    return HTMLResponse(_admin_html(), headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"})


@app.get("/admin", response_class=HTMLResponse)
def admin_page():
    return HTMLResponse(_admin_html(), headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"})



# ------------------------- 账号自动保活与静默续期 -------------------------
KEEPALIVE_LOCK = asyncio.Lock()
KEEPALIVE_STATE = {
    "running": False,
    "last_run": None,
    "last_result": None,
    "next_run": None,
}


def _probe_account_sync(aid: str, check_quota: bool = False) -> dict:
    """Verify the upstream session through this account's saved route."""
    try:
        with _account_operation(aid) as acc:
            if not acc.get("cookies"):
                return {"ok": False, "id": aid, "label": acc.get("label", aid), "error": "账号无有效 cookie"}
            res = engine.renew_session_http(acc["cookies"], acc.get("cookies_exp"), wake_vm=True,
                                            **({"proxy": _account_proxy(acc)} if _account_proxy(acc) else {}))
            store.update_account(
                aid,
                cookies=res["cookies"],
                cookies_exp=res["cookies_exp"],
                ok=True if res.get("ok") else False,
                synced_at=int(time.time()),
            )
            vm_state = res.get("vm_state") or "RUNNING"
            ot_note = "免密续签30天 · " if res.get("one_tap_renewed") else ""
            store.touch_keepalive(aid, True, f"会话有效 · {ot_note}自动保活 (VM: {vm_state})")
            quota = acc.get("quota")
            if check_quota and GEN_LOCK.acquire(blocking=False):
                try:
                    engine.start()
                    quota = engine.quota(res["cookies"], res["cookies_exp"],
                                         account_id=aid)
                    if not quota.get("found"):
                        raise MuseGenerationError("额度面板未读到有效数据；旧缓存未覆盖")
                    quota["checked_at"] = int(time.time())
                    store.update_account(aid, quota=quota)
                except Exception as qe:  # noqa: BLE001
                    log.warning("读取账号 %s 额度失败: %s", aid, qe)
                finally:
                    GEN_LOCK.release()
            updated = store.get_account(aid) or {}
            updated_exp = updated.get("cookies_exp") or {}
            return {
                "ok": True,
                "id": aid,
                "label": acc.get("label", aid),
                "vm_id": res.get("vm_id"),
                "vm_state": vm_state,
                "wake_ok": res.get("wake_ok"),
                "one_tap_renewed": bool(res.get("one_tap_renewed")),
                "expires_at": updated.get("expires_at"),
                "sess_expires_at": updated_exp.get("hatch_sess"),
                "onetap_expires_at": updated_exp.get("__Host-hatch_one_tap"),
                "quota": quota,
            }
    except HTTPException as exc:
        return {"ok": False, "id": aid, "busy": exc.status_code == 409, "error": str(exc.detail)}
    except MuseAuthError as exc:
        store.touch_keepalive(aid, False, f"保活认证失败: {str(exc)[:200]}")
        return {"ok": False, "id": aid, "error": str(exc)}
    except MuseSessionUnavailable as exc:
        _persist_session_cookies(aid, exc.cookies, exc.cookies_exp)
        store.touch_keepalive(aid, None, f"保活未确认（保留账号状态）: {str(exc)[:200]}")
        return {"ok": False, "id": aid, "error": str(exc), "cookies_rotated": exc.rotated}
    except Exception as exc:
        store.touch_keepalive(aid, None, f"保活未确认（保留账号状态）: {str(exc)[:200]}")
        return {"ok": False, "id": aid, "error": str(exc)}


async def run_keepalive_all(force: bool = False) -> dict:
    """执行账号保活：force=True 时强制刷新所有启用账号，否则刷新临期/未检账号并保持 VM 热备。"""
    async with KEEPALIVE_LOCK:
        now = int(time.time())
        KEEPALIVE_STATE["running"] = True
        KEEPALIVE_STATE["last_run"] = now
        results = []
        skipped = []

        try:
            include_disabled = getattr(CFG, "keepalive_disabled_accounts", False)
            accounts = [a for a in store.list_accounts() if include_disabled or a.get("enabled", True)]
            for a in accounts:
                aid = a["id"]
                label = a.get("label", aid)
                exp_at = a.get("expires_at")
                last_ka = a.get("last_keepalive") or 0

                needs_run = (
                    force
                    or not last_ka
                    or bool(a.get("one_tap_due"))
                    or ((now - last_ka) > 6 * 3600 and
                        (not exp_at or exp_at - now < 36 * 3600 or
                         a.get("ok") is not True))
                )
                if not needs_run:
                    skipped.append({"id": aid, "label": label, "reason": "会话充足且近期已保活"})
                    continue

                log.info("【自动保活】正在为账号 %s (%s) 执行静默续期与 VM 唤醒...", label, aid)
                res = await asyncio.to_thread(_probe_account_sync, aid, False)
                results.append(res)
                log.info("【自动保活】账号 %s 执行结果: ok=%s expires_at=%s", label, res.get("ok"), res.get("expires_at"))
                await asyncio.sleep(0.5)

            summary = {
                "checked_at": now,
                "refreshed_count": len(results),
                "refreshed": results,
                "skipped_count": len(skipped),
                "skipped": skipped,
            }
            KEEPALIVE_STATE["last_result"] = summary
            KEEPALIVE_STATE["next_run"] = now + 900
            return summary
        finally:
            KEEPALIVE_STATE["running"] = False


def _warmup_browser_sync():
    """后台静默预热浏览器与首个可用账号的 WebSocket 隧道，使重启后首条请求也秒回。"""
    if getattr(engine, "current_acc_id", None) and engine.page is not None:
        return
    if not GEN_LOCK.acquire(blocking=False):
        return
    acc = None
    try:
        acc = ACCOUNT_POOL.acquire(rotate=False, timeout=0.1, record_use=False)
        log.info("【浏览器预热】正在后台预热账号 %s (%s) 的热备标签页...", acc.get("label"), acc["id"])
        _bind_account_proxy(acc)
        refreshed = _renew_and_persist(acc["id"], wake_vm=True, force=False) or acc
        engine.start()
        engine.ensure_page(refreshed["cookies"], refreshed.get("cookies_exp"), account_id=acc["id"])
        log.info("【浏览器预热】账号 %s (%s) 热备标签页与 WebSocket 已就绪", acc.get("label"), acc["id"])
    except Exception as exc:  # noqa: BLE001
        log.warning("【浏览器预热】预热异常: %s", exc)
    finally:
        # Warmup runs in a worker thread; do not retain its account reservation or page.
        engine.close_current_page()
        _clear_account_proxy()
        if acc:
            ACCOUNT_POOL.release(acc["id"])
        GEN_LOCK.release()


def _cleanup_storage_sync() -> dict:
    """定期回收残留临时下载目录，并按可选 MUSE2API_MEDIA_RETENTION_DAYS 清理超期媒体文件。"""
    now = time.time()
    removed_temp = 0
    removed_media = 0
    dl_ttl = getattr(CFG, "download_temp_ttl", 7200) or 7200
    if os.path.isdir(CFG.download_dir):
        for name in os.listdir(CFG.download_dir):
            p = os.path.join(CFG.download_dir, name)
            try:
                if now - os.stat(p).st_mtime > dl_ttl:
                    if os.path.isdir(p):
                        shutil.rmtree(p, ignore_errors=True)
                    else:
                        os.remove(p)
                    removed_temp += 1
            except OSError:
                pass
    retention_days = getattr(CFG, "media_retention_days", 0) or 0
    if retention_days > 0 and os.path.isdir(CFG.media_dir):
        cutoff = now - retention_days * 86400
        for name in os.listdir(CFG.media_dir):
            p = os.path.join(CFG.media_dir, name)
            try:
                if os.path.isfile(p) and os.stat(p).st_mtime < cutoff:
                    os.remove(p)
                    _clear_media_thumbnail(name)
                    removed_media += 1
            except OSError:
                pass
    if removed_temp or removed_media:
        log.info("【存储回收】已清理临时下载目录 %d 项，超期媒体 %d 项", removed_temp, removed_media)
    return {"removed_temp": removed_temp, "removed_media": removed_media}


async def _keepalive_loop():
    """后台常驻守护任务：每 15 分钟轮询一次账号健康状态（48h VM 保活 + 30d One-Tap 免密续签）。"""
    log.info("【自动保活守护进程】已启动，检测周期: 15 分钟（已启用 One-Tap 30d/90d 自动免密续签）")
    await asyncio.sleep(1)
    try:
        await asyncio.to_thread(_cleanup_storage_sync)
    except Exception:
        pass
    try:
        await asyncio.to_thread(_check_update_sync, True)
    except Exception:
        pass
    try:
        await asyncio.to_thread(_warmup_browser_sync)
    except Exception as e:  # noqa: BLE001
        log.warning("【浏览器预热】异常: %s", e)
    tick = 0
    while True:
        tick += 1
        if tick % 4 == 0:
            try:
                await asyncio.to_thread(_cleanup_storage_sync)
            except Exception:
                pass
        try:
            await asyncio.to_thread(_check_update_sync, True)
        except Exception:
            pass
        try:
            await run_keepalive_all(force=False)
        except Exception as e:  # noqa: BLE001
            log.error("【自动保活守护进程】轮询异常: %s", e)
        await asyncio.sleep(900)


@app.post("/admin/accounts/keepalive")
async def trigger_keepalive_all(force: bool = True, _=Depends(auth)):
    """管理员手动触发一次全账号保活续期。"""
    if KEEPALIVE_STATE["running"]:
        return {"status": "busy", "message": "保活任务正在执行中，请稍候"}
    return await run_keepalive_all(force=force)


@app.post("/admin/accounts/{aid}/keepalive")
async def trigger_keepalive_single(aid: str, _=Depends(auth)):
    """手动针对单个账号执行保活续期。"""
    return await asyncio.to_thread(_probe_account_sync, aid, False)


@app.get("/admin/keepalive/status")
def get_keepalive_status(_=Depends(auth)):
    """获取保活守护协程状态。"""
    return KEEPALIVE_STATE


# ------------------------- 仓库实时更新检测、通知与一键在线升级 -------------------------
REPO_SLUG = os.environ.get("MUSE2API_REPOSITORY", "Breeze-mi/muse2api")
if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", REPO_SLUG):
    raise ValueError("Invalid MUSE2API_REPOSITORY")
REPO_REF = os.environ.get("MUSE2API_REPO_REF", "main")
REPO_URL = f"https://github.com/{REPO_SLUG}"
MANAGED_DEPLOYMENT = os.environ.get("MUSE2API_MANAGED_DEPLOYMENT", "0") == "1"
TRACKED_REPO_PATHS = [
    "app.py", "engine.py", "html_markdown.py", "store.py", "cdp.py", "config.py", "proxy.py",
    "generation_timing.py", "thumbnails.py", "GENERATION_QUEUE.md", "VERSION_REPORTING.md",
    "admin.html", "README.md", "version.json", "requirements.txt",
    "Dockerfile", "docker-compose.yml", ".env.example", ".gitignore",
    "LICENSE", "THIRD_PARTY_NOTICES.md", "extension", "deploy", "tools", "web", "tests",
    "CODE_REVIEW.md", "OPENAI_COMPATIBILITY.md", "PROJECT_IMPROVEMENTS.md",
    "MARKDOWN_PRESERVATION.md", "MEDIA_PREVIEW.md", "FINAL_REVIEW.md",
    "API_REQUEST_GUIDE.md", "API_TEST_REPORT.md", "THIRD_PARTY_INTEGRATION.md", "TIMEOUT_SETTINGS.md",
]
_UPDATE_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}


def _update_member_path(rel: str) -> str | None:
    rel = rel.replace("\\", "/")
    parts = rel.split("/")
    if (not rel or rel.startswith("/") or ".." in parts or ":" in rel
            or any(ord(c) < 32 for c in rel) or parts[0] not in TRACKED_REPO_PATHS):
        return None
    root = os.path.realpath(BASE_DIR)
    path = os.path.join(root, *parts)
    try:
        if os.path.commonpath([root, os.path.realpath(path)]) != root:
            return None
    except ValueError:
        return None
    return path


def _read_env_key(key: str) -> str:
    val = os.environ.get(key, "").strip()
    if val:
        return val
    path = os.path.join(CFG.base_dir, ".env")
    try:
        with open(path, encoding="utf-8") as f:
            for ln in f.read().splitlines():
                s = ln.strip()
                if s.startswith(key + "="):
                    return s.split("=", 1)[1].strip().strip("'\"")
    except OSError:
        pass
    return ""


def _github_update_transport(token: str = "") -> tuple[str, str, int]:
    """Return (mirror_prefix, http_proxy, timeout_sec) scoped strictly to the GitHub updater."""
    raw_prefix = (
        _read_env_key("MUSE2API_GITHUB_PROXY_PREFIX")
        or _read_env_key("GITHUB_PROXY_PREFIX")
    ).strip()
    prefix = raw_prefix.rstrip("/") if raw_prefix.startswith(("http://", "https://")) else ""
    allow_token = (
        _read_env_key("MUSE2API_GITHUB_PROXY_ALLOW_TOKEN") == "1"
        or _read_env_key("GITHUB_PROXY_ALLOW_TOKEN") == "1"
    )
    if prefix and token and not allow_token:
        # Never forward GITHUB_TOKEN or private repo URLs to third-party public mirrors by default.
        prefix = ""
    update_proxy = (
        _read_env_key("MUSE2API_GITHUB_UPDATE_PROXY")
        or _read_env_key("GITHUB_UPDATE_PROXY")
    ).strip()
    try:
        timeout = max(4, int(_read_env_key("MUSE2API_GITHUB_TIMEOUT") or "12"))
    except ValueError:
        timeout = 12
    return prefix, update_proxy, timeout


def _github_update_get(url: str, *, token: str = "", timeout: int | None = None,
                       headers: dict | None = None, params: dict | None = None):
    """Fetch a GitHub update URL with optional updater-only proxy or mirror prefix (with direct fallback)."""
    import requests
    if token:
        headers = dict(headers or {})
        if not any(key.lower() == "authorization" for key in headers):
            headers["Authorization"] = f"Bearer {token}"
    prefix, update_proxy, default_timeout = _github_update_transport(token=token)
    req_timeout = timeout if timeout is not None else default_timeout
    base_kw: dict[str, Any] = {"timeout": req_timeout}
    if params is not None:
        base_kw["params"] = params
    if update_proxy:
        base_kw["proxies"] = {"http": update_proxy, "https": update_proxy}
    if prefix:
        mirror_headers = dict(headers or {})
        if not (
            _read_env_key("MUSE2API_GITHUB_PROXY_ALLOW_TOKEN") == "1"
            or _read_env_key("GITHUB_PROXY_ALLOW_TOKEN") == "1"
        ):
            mirror_headers.pop("Authorization", None)
        mirror_kw = dict(base_kw)
        if mirror_headers:
            mirror_kw["headers"] = mirror_headers
        try:
            resp = requests.get(f"{prefix}/{url}", **mirror_kw)
            if getattr(resp, "status_code", 200) < 400:
                return resp
        except Exception:
            pass
    direct_kw = dict(base_kw)
    if headers is not None:
        direct_kw["headers"] = headers
    return requests.get(url, **direct_kw)


def _read_local_version() -> dict:
    p = os.path.join(BASE_DIR, "version.json")
    try:
        with open(p, encoding="utf-8") as f:
            obj = json.load(f)
            if isinstance(obj, dict):
                return obj
    except Exception:
        pass
    return {"version": "1.5.0", "highlights": []}


def _installed_sha_file() -> str:
    return os.path.join(CFG.data_dir, ".installed_sha")


def _git(args: list[str], timeout: int = 30, token: str = ""):
    import subprocess
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    # Windows 下服务由 pythonw.exe 运行，Git 子进程也必须显式隐藏窗口，
    # 否则后台检查提交状态时会短暂弹出黑色终端窗口。
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    with tempfile.TemporaryDirectory(prefix="muse-git-auth-") as auth_dir:
        command = ["git", "-c", f"safe.directory={BASE_DIR}", *args]
        if token:
            import shlex
            from pathlib import Path
            script = Path(auth_dir, "askpass.py")
            script.write_text("import os, sys\nprint('x-access-token' if 'username' in sys.argv[1].lower() else os.environ['MUSE2API_GIT_TOKEN'])\n", encoding="utf-8")
            python = sys.executable
            if os.name == "nt" and python.lower().endswith("pythonw.exe"):
                python = str(Path(python).with_name("python.exe"))
            wrapper = Path(auth_dir, "askpass.cmd" if os.name == "nt" else "askpass.sh")
            if os.name == "nt":
                wrapper.write_text('@echo off\n@"%MUSE2API_ASKPASS_PYTHON%" "%MUSE2API_ASKPASS_SCRIPT%" %*\n', encoding="ascii")
            else:
                wrapper.write_text(f'#!/bin/sh\nexec {shlex.quote(python)} {shlex.quote(str(script))} "$@"\n', encoding="utf-8")
                wrapper.chmod(0o700)
            env.update(GIT_ASKPASS=str(wrapper), GIT_TERMINAL_PROMPT="0", LC_ALL="C",
                       MUSE2API_GIT_TOKEN=token, MUSE2API_ASKPASS_PYTHON=python,
                       MUSE2API_ASKPASS_SCRIPT=str(script))
            # Do not read or persist credentials via a configured global helper.
            command = [*command[:3], "-c", "credential.helper=", *command[3:]]
        return subprocess.run(command, cwd=BASE_DIR, capture_output=True, text=True,
                              timeout=timeout, env=env, creationflags=creationflags)


def _ensure_git_repo(token: str = ""):
    """Initialize missing metadata without changing an existing remote or identity."""
    git_dir = os.path.join(BASE_DIR, ".git")
    remote_url = f"{REPO_URL}.git"
    if not os.path.exists(git_dir):
        _git(["init", "-b", "main"]).check_returncode()
    if _git(["remote", "get-url", "origin"]).returncode != 0:
        _git(["remote", "add", "origin", remote_url]).check_returncode()
    for key, value in (("user.name", "Breeze-mi"), ("user.email", "Breeze-mi@users.noreply.github.com")):
        if not _git(["config", "--get", key]).stdout.strip():
            _git(["config", key, value]).check_returncode()


def _check_update_sync(force: bool = False, _auto_upgrade: bool = False) -> dict:
    """A check is read-only. Report installed files and remote state separately."""
    now = time.time()
    if not force and _UPDATE_CACHE["data"] and now - _UPDATE_CACHE["ts"] < 90:
        return _UPDATE_CACHE["data"]
    from urllib.parse import quote
    local = _read_local_version()
    local_version = str(local.get("version") or "unknown")
    local_sha = os.environ.get("MUSE2API_BUILD_SHA", "").strip()
    has_git = os.path.exists(os.path.join(BASE_DIR, ".git"))
    if not local_sha and has_git:
        result = _git(["rev-parse", "HEAD"])
        if result.returncode == 0:
            local_sha = result.stdout.strip()
    if not local_sha and os.path.isfile(_installed_sha_file()):
        with open(_installed_sha_file()) as f:
            local_sha = f.read().strip()
    local_sha = local_sha[:7]
    local_dirty = False
    if has_git:
        changed = _git(["status", "--porcelain", "--", *TRACKED_REPO_PATHS])
        local_dirty = changed.returncode == 0 and bool(changed.stdout.strip())
    remote_version, remote_sha, remote_commit, remote_msg, remote_time = "", "", "", "", ""
    commits, highlights, highlights_en, errors = [], [], [], []
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "muse2api-updater"}
    token = _read_env_key("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        response = _github_update_get(
            f"https://api.github.com/repos/{REPO_SLUG}/commits",
            token=token, params={"sha": REPO_REF, "per_page": 5}, headers=headers)
        response.raise_for_status()
        raw_commits = response.json()
        remote_commit = raw_commits[0]["sha"] if raw_commits else ""
        for commit in raw_commits:
            info = commit.get("commit") or {}
            commits.append({"sha": commit["sha"][:7], "message": info.get("message", "").split("\n")[0],
                            "date": (info.get("committer") or {}).get("date", ""),
                            "url": commit.get("html_url") or REPO_URL})
        if commits:
            remote_sha, remote_msg, remote_time = (commits[0][k] for k in ("sha", "message", "date"))
    except Exception:
        errors.append("远端提交读取失败")
    # Pin release notes and version to the same commit as the reported remote SHA.
    try:
        response = _github_update_get(
            f"https://raw.githubusercontent.com/{REPO_SLUG}/{quote(remote_commit or REPO_REF, safe='')}/version.json",
            token=token)
        response.raise_for_status()
        remote = response.json()
        remote_version = str(remote.get("version") or "")
        highlights = list(remote.get("highlights") or [])
        highlights_en = list(remote.get("highlights_en") or [])
    except Exception:
        errors.append("远端版本文件读取失败")
    verified = bool(local_sha and remote_sha and remote_version)
    has_update = bool((local_sha and remote_sha and local_sha != remote_sha) or
                      (remote_version and local_version != remote_version))
    data = {"repo_url": REPO_URL, "repo_ref": REPO_REF, "has_git": has_git,
            "local_version": local_version, "local_sha": local_sha,
            "remote_version": remote_version, "remote_sha": remote_sha, "remote_commit": remote_commit,
            "remote_msg": remote_msg, "remote_time": remote_time,
            "has_update": has_update, "up_to_date": (not has_update and not local_dirty) if verified else None,
            "local_dirty": local_dirty,
            "check_error": "; ".join(errors), "managed_deployment": MANAGED_DEPLOYMENT,
            "highlights": highlights, "highlights_en": highlights_en,
            "recent_commits": commits, "checked_at": int(now)}
    _UPDATE_CACHE.update(ts=now, data=data)
    return data


def _upgrade_from_github_sync() -> dict:
    """Explicit upgrades pin one verified remote commit and preserve deployment data."""
    if MANAGED_DEPLOYMENT:
        raise HTTPException(409, "此实例通过镜像部署，请从配置的仓库分支构建并更新容器")
    if GEN_LOCK.locked() or any(t.get("status") in ("queued", "processing") for t in store.tasks.values()):
        raise HTTPException(409, "仍有任务排队或运行，请等待任务完成后更新")
    import tarfile
    target = _check_update_sync(force=True, _auto_upgrade=False).get("remote_commit", "")
    if not re.fullmatch(r"[0-9a-f]{40}", target):
        raise HTTPException(502, "无法确认远端目标提交，未执行更新")
    token = _read_env_key("GITHUB_TOKEN")
    prefix, update_proxy, _ = _github_update_transport(token=token)
    upgraded_via = ""
    try:
        _ensure_git_repo(token)
        fetch_opts: list[str] = []
        if update_proxy:
            fetch_opts.extend(["-c", f"http.proxy={update_proxy}", "-c", f"https.proxy={update_proxy}"])
        if prefix:
            fetch_opts.extend(["-c", f"url.{prefix}/https://github.com/.insteadOf=https://github.com/"])
        fetch_res = _git([*fetch_opts, "fetch", f"{REPO_URL}.git", REPO_REF], timeout=45, token=token)
        if fetch_res.returncode != 0 and prefix:
            # Mirror git smart-HTTP failed; retry direct origin once before falling back to tarball.
            direct_opts = ["-c", f"http.proxy={update_proxy}", "-c", f"https.proxy={update_proxy}"] if update_proxy else []
            fetch_res = _git([*direct_opts, "fetch", f"{REPO_URL}.git", REPO_REF], timeout=45, token=token)
        fetch_res.check_returncode()
        for command in (["checkout", "-f", target, "--", "."],
                        ["reset", "--mixed", target]):
            result = _git(command, timeout=45)
            result.check_returncode()
        upgraded_via = "git"
    except Exception as exc:
        log.warning("Git 更新未完成，尝试固定提交归档 (%s)", type(exc).__name__)
    if not upgraded_via:
        response = _github_update_get(
            f"https://codeload.github.com/{REPO_SLUG}/tar.gz/{target}",
            token=token, timeout=60, headers={"Authorization": f"Bearer {token}"} if token else None)
        if response.status_code != 200:
            raise HTTPException(502, f"下载更新包失败 (HTTP {response.status_code})")
        with tarfile.open(fileobj=io.BytesIO(response.content), mode="r:gz") as archive:
            for member in archive.getmembers():
                parts = member.name.split("/", 1)
                if len(parts) < 2 or not parts[1]:
                    continue
                path = _update_member_path(parts[1])
                if path is None:
                    continue
                if member.isdir():
                    os.makedirs(path, exist_ok=True)
                elif member.isfile():
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    with archive.extractfile(member) as source, open(path, "wb") as out:
                        out.write(source.read())
        upgraded_via = "tarball"
    # Record what was installed, never a newer remote HEAD observed after the download.
    with open(_installed_sha_file(), "w") as f:
        f.write(target)
    _UPDATE_CACHE["ts"] = 0.0
    status = _check_update_sync(force=True, _auto_upgrade=False)
    status["local_sha"] = target[:7]
    status["has_update"] = bool(status.get("remote_sha") and status["remote_sha"] != target[:7])
    status["up_to_date"] = not status["has_update"] if status.get("remote_sha") else None
    return {"ok": True, "via": upgraded_via, "installed_sha": target,
            "message": f"已安装版本 {_read_local_version().get('version')} ({target[:7]})", "status": status}


@app.get("/admin/update/check")
@app.get("/admin/repo/status")
async def admin_check_update(force: bool = False):
    """供所有已部署节点实时检测 GitHub 官方仓库是否有新版本更新。"""
    return await asyncio.to_thread(_check_update_sync, force)


@app.post("/admin/update/upgrade")
@app.post("/admin/repo/pull")
async def admin_upgrade_now(payload: dict = Body(default={}), _=Depends(auth)):
    """一键从 GitHub 官方仓库拉取最新更新并自动平滑重启服务。"""
    res = await asyncio.to_thread(_upgrade_from_github_sync)
    restart = payload.get("restart", True) if isinstance(payload, dict) else True
    if restart:
        def _delayed_restart():
            time.sleep(0.5)
            try:
                engine.stop()
            except Exception:
                pass
            os._exit(0)
        threading.Thread(target=_delayed_restart, daemon=True).start()
    return res


@app.post("/admin/repo/push")
async def admin_repo_push(payload: dict = Body(default={}), _=Depends(auth)):
    """维护者专用：将当前节点核心代码推送到 GitHub 仓库（自动过滤 .env 与 data 目录）。"""
    msg = (payload.get("message") or "").strip() or f"chore: sync update ({time.strftime('%Y-%m-%d %H:%M:%S')})"
    new_token = (payload.get("github_token") or "").strip()
    if new_token:
        _persist_env("GITHUB_TOKEN", new_token)
        os.environ["GITHUB_TOKEN"] = new_token
    token = new_token or _read_env_key("GITHUB_TOKEN")

    def _do_push():
        _ensure_git_repo(token)
        existing_paths = [p for p in TRACKED_REPO_PATHS if os.path.exists(os.path.join(BASE_DIR, p))]
        _git(["add", "--", *existing_paths]).check_returncode()
        st = _git(["status", "--porcelain", "--", *existing_paths])
        committed = False
        if st.stdout.strip():
            c_res = _git(["commit", "-m", msg])
            if c_res.returncode != 0:
                err_c = re.sub(r"x-access-token:[^@\s]+@", "x-access-token:***@",
                               (c_res.stderr or c_res.stdout or "").strip())
                raise HTTPException(500, f"Git commit 失败: {err_c[:300]}")
            committed = True
        p_res = _git(["push", f"{REPO_URL}.git" if token else "origin", f"HEAD:{REPO_REF}"], timeout=60, token=token)
        if p_res.returncode != 0:
            err = re.sub(r"x-access-token:[^@\s]+@", "x-access-token:***@",
                         (p_res.stderr or p_res.stdout or "").strip())
            raise HTTPException(500, f"Git push 失败: {err[:300]}")
        _UPDATE_CACHE["ts"] = 0.0
        status = _check_update_sync(force=True)
        return {
            "ok": True,
            "committed": committed,
            "message": "已成功提交并推送到 GitHub 仓库",
            "status": status,
        }

    return await asyncio.to_thread(_do_push)


def _install_windows_disconnect_handler(loop):
    """Finish the interrupted Windows Proactor cleanup for a reset download."""
    if os.name != "nt":
        return
    previous = loop.get_exception_handler()

    def delegate(active_loop, context):
        if previous is not None:
            previous(active_loop, context)
        else:
            active_loop.default_exception_handler(context)

    def handle(active_loop, context):
        exc = context.get("exception")
        callback = getattr(context.get("handle"), "_callback", None)
        transport = getattr(callback, "__self__", None)
        if (not isinstance(exc, ConnectionResetError) or getattr(exc, "winerror", None) != 10054
                or getattr(callback, "__module__", "") != "asyncio.proactor_events"
                or getattr(callback, "__qualname__", "") != "_ProactorBasePipeTransport._call_connection_lost"
                or transport is None or getattr(transport, "_called_connection_lost", True)
                or getattr(transport, "_sock", None) is None):
            return delegate(active_loop, context)
        # connection_lost has already run. Do not call it twice or suppress
        # generation/request errors; finish only the aborted socket cleanup.
        try:
            transport._sock.close()
            transport._sock = None
            if transport._server is not None:
                transport._server._detach()
                transport._server = None
            transport._called_connection_lost = True
        except Exception as cleanup_error:
            return delegate(active_loop, {**context, "exception": cleanup_error,
                "message": "Windows disconnected socket cleanup failed"})
        log.info("Windows 客户端关闭了连接（10054），已释放连接资源")

    loop.set_exception_handler(handle)


@app.on_event("startup")
async def _startup():
    _install_windows_disconnect_handler(asyncio.get_running_loop())
    for task in list(store.tasks.values()):
        if task.get("kind") in ("image", "video") and task.get("status") in ("queued", "processing"):
            store.update_task(task["id"], status="failed", error="服务重启中断了任务，请重新提交")
    if _seed_overload_from_tasks(store.list_tasks(200)):
        log.warning("【并行生成】最近的任务遇到过 muse.ai 过载，视频将先按并行模式生成")
    _init_api_key()
    asyncio.create_task(_keepalive_loop())


@app.on_event("shutdown")
def _shutdown():
    engine.stop()
