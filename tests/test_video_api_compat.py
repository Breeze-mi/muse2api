"""HTTP-level compatibility and multi-reference tests; no network or real generation."""
import asyncio
import base64
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from test_async_images import Client


def box(kind, data):
    return (8 + len(data)).to_bytes(4, "big") + kind + data


VIDEO = box(b"ftyp", b"isom\0\0\2\0isommp41") + box(b"moov", box(
    b"mvhd", b"\0" * 12 + (1000).to_bytes(4, "big") + (5000).to_bytes(4, "big") + b"\0" * 80))
IMAGE = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/l9sAAAAASUVORK5CYII=")


async def check(home):
    os.environ.update(MUSE2API_HOME=home, MUSE2API_PROFILE_ROOT=home,
                      MUSE2API_KEY="compat-test", MUSE2API_AUTO_UPDATE="0")
    spec = importlib.util.spec_from_file_location("video_compat_app", ROOT / "app.py")
    app = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = app
    spec.loader.exec_module(app)
    account = app.store.add_account({"hatch_sess": "offline"}, "offline")
    Path(app.CFG.media_dir, "fixture.mp4").write_bytes(VIDEO)
    source = app.store.create_task("video", "source")
    app.store.update_task(source["id"], status="completed", account=account["id"],
                          thread_id="fixture-thread", result={"filename": "fixture.mp4"})
    calls = []

    def generate(prompt, kind, timeout, **kwargs):
        calls.append((prompt, kwargs))
        return {"filename": "fixture.mp4", "size": len(VIDEO), "kind": "video",
                "thread_id": "fixture-thread", "thread_url": "https://muse.ai/thread/fixture-thread"}, account["id"]

    client = Client(app.app, {"Authorization": "Bearer compat-test"})
    schema = app.app.openapi()
    content = schema["paths"]["/v1/videos"]["post"]["requestBody"]["content"]
    assert set(content) == {"application/json", "multipart/form-data"}
    assert "input_reference" in content["application/json"]["schema"]["properties"]
    assert content["multipart/form-data"]["schema"]["properties"]["images"]["items"]["format"] == "binary"

    async def submit(path, **params):
        result = await client.post(path, **params)
        assert result.status_code == 200, (result.status_code, result.json())
        assert result.json()["object"] == "video"
        assert isinstance(result.json()["seconds"], str)
        assert "x" in result.json()["size"]
        assert "model" in result.json() and result.json()["error"] is None
        request_fields=params.get('json') or params.get('data') or {}
        expected_seconds=str(request_fields.get('seconds') or request_fields.get('duration') or '6')
        assert result.json()['seconds']==expected_seconds, 'Initial task response must preserve requested duration'
        assert result.json()['generation_timeout']>0 and result.json()['queue_timeout']>=0
        tid = result.json()["id"]
        for _ in range(200):
            response = await client.get("/v1/videos/" + tid)
            task = response.json()
            if task["status"] in ("completed", "failed"):
                assert task["status"] == "completed", task
                return task
            await asyncio.sleep(.01)
        raise AssertionError("fixture worker did not finish")

    with patch.object(app, "_run_generation", side_effect=generate):
        image_url = "data:image/png;base64," + base64.b64encode(IMAGE).decode()
        await submit("/v1/videos", json={"prompt": "animate", "seconds": "10",
                                       "input_reference": {"image_url": image_url}})
        assert calls[-1][1]["reference_images"] == [image_url]
        await submit("/v1/videos", data={"prompt": "animate", "seconds": "5"},
                     files={"input_reference": ("image.png", IMAGE, "image/png")})
        assert calls[-1][1]["reference_images"] == [image_url]
        await submit("/v1/videos", data={"prompt": "@Image1 walks in @Image2", "seconds": "10"},
                     files={"images": ("first.png", IMAGE, "image/png"), "image": ("second.png", IMAGE, "image/png")})
        assert len(calls[-1][1]["reference_images"]) == 2
        await submit("/v1/videos/edits", data={"prompt": "make it night"},
                     files={"video": ("source.mp4", VIDEO, "video/mp4")})
        assert "Edit @Video1, do not continue it" in calls[-1][0]
        assert calls[-1][1]["reference_images"][0].startswith("data:video/")
        await submit("/v1/videos/extensions", json={"prompt": "walk away", "seconds": 10, "video": {"id": source["id"]}})
        assert "Continue seamlessly" in calls[-1][0]
        assert "thread_id" not in calls[-1][1], "source video reuse must not implicitly continue a conversation"
        await submit("/v1/videos/" + source["id"] + "/remix", json={"prompt": "change weather"})
        assert "Edit @Video1" in calls[-1][0]
        await submit("/v1/videos", json={"prompt": "continue the same character", "previous_task_id": source["id"]})
        assert "沿用之前的角色" in calls[-1][0] and "严禁参考任何历史图片或上下文" not in calls[-1][0]
        assert calls[-1][1]["account_id"] == account["id"]
        assert calls[-1][1]["thread_id"] == "fixture-thread"

        before = len(calls)
        invalid = [
            ("/v1/videos", {"prompt": "x", "input_reference": {"file_id": "file-unknown"}}, 400),
            ("/v1/videos", {"prompt": "x", "images": [image_url], "input_reference": image_url}, 400),
            ("/v1/videos", {"prompt": "x", "video_mode": "edit", "images": [image_url]}, 400),
            ("/v1/videos", {"seconds": "bad"}, 400),
            ("/v1/videos/edits", {"prompt": "x"}, 400),
            ("/v1/videos/extensions", {"prompt": "x", "video": {"id": "missing"}}, 404),
            ("/v1/videos", [], 400),
        ]
        for path, body, status in invalid:
            response = await client.post(path, json=body)
            assert response.status_code == status, (path, response.status_code, response.json())
        assert len(calls) == before, "invalid requests must never generate"
        response = await client.post("/v1/videos", json={"prompt": "x"}, headers={"Authorization": "Bearer wrong"})
        assert response.status_code == 401
        wrong_kind = app.store.create_task("image", "image")
        assert (await client.get("/v1/videos/" + wrong_kind["id"])).status_code == 404
        public = app.store.list_accounts()[0]
        assert public["media_success_count"] == 8, public
        assert public["media_fail_count"] == 0
        assert "cookies" not in public
        app.store.update_task(source["id"], status="processing")
        projected = (await client.get("/v1/videos/" + source["id"])).json()
        assert projected["status"] == "in_progress" and projected["object"] == "video"
        app.store.update_task(source["id"], status="failed", error="fixture failure")
        projected = (await client.get("/v1/videos/" + source["id"])).json()
        assert projected["error"] == {"code":"video_generation_failed", "message":"fixture failure"}
        listed = (await client.get("/v1/videos")).json()
        assert listed["object"] == "list" and all(t["object"] == "video" for t in listed["data"])
        models = (await client.get("/v1/models")).json()
        assert all(isinstance(m["created"], int) for m in models["data"])
        assert (await client.get("/v1/models/muse-spark")).json()["object"] == "model"
        assert "error" in (await client.get("/v1/not-an-endpoint")).json()
    print("PASS: JSON / multipart inputs, multi-image, video edit/extend/remix, thread reuse, validation, authentication and card metrics")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="muse-video-compat-") as home:
        asyncio.run(check(home))
