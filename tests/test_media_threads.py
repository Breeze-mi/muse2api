"""Offline continuation regressions; never connects to a live Muse account."""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
HOME = tempfile.TemporaryDirectory(prefix="muse-thread-test-")
os.environ.update(MUSE2API_HOME=HOME.name, MUSE2API_PROFILE_ROOT=HOME.name,
                  MUSE2API_KEY="thread-test", MUSE2API_AUTO_UPDATE="0")
import app


class MediaThreadTests(unittest.TestCase):
    def setUp(self):
        app.store.accounts = []
        app.store.tasks = {}
        self.account = app.store.add_account({"hatch_sess": "fixture"}, "fixture")
        self.other = app.store.add_account({"hatch_sess": "other"}, "other")
        app.ACCOUNT_POOL = app.AccountPoolManager(app.store)
        app.GEN_LOCK = app.ConcurrencyLock(2)
        self.previous = app.store.create_task("image", "previous")
        app.store.update_task(self.previous["id"], status="completed",
                              account=self.account["id"], thread_id="thread-fixture")
        self.options = {"account_id": self.account["id"], "thread_id": "thread-fixture"}
        self.media = {"filename": "fixture.png", "kind": "image", "size": 10,
                      "thread_id": "thread-fixture", "thread_url": "https://muse.ai/thread/thread-fixture"}

    def test_validation_and_account_binding(self):
        self.assertEqual(app._generation_thread_options(app.ImageRequest(prompt="x")), {})
        req = app.VideoRequest(prompt="x", previous_task_id=self.previous["id"])
        self.assertEqual(app._generation_thread_options(req), self.options)
        for fields, status in [
            ({"previous_task_id": "missing"}, 404),
            ({"previous_task_id": self.previous["id"], "account_id": self.other["id"]}, 400),
            ({"previous_task_id": self.previous["id"], "thread_id": "fixture"}, 400),
            ({"thread_id": "fixture"}, 400),
            ({"thread_id": "https://other.invalid/thread/fixture", "account_id": self.account["id"]}, 400),
        ]:
            with self.subTest(fields=fields), self.assertRaises(app.HTTPException) as caught:
                app._generation_thread_options(app.ImageRequest(prompt="x", **fields))
            self.assertEqual(caught.exception.status_code, status)
        app.store.update_task(self.previous["id"], status="processing")
        with self.assertRaises(app.HTTPException) as caught:
            app._generation_thread_options(req)
        self.assertEqual(caught.exception.status_code, 409)
        app.store.update_task(self.previous["id"], status="completed", thread_id=None)
        with self.assertRaises(app.HTTPException):
            app._generation_thread_options(req)

    def test_thread_ids(self):
        normalize = app.MuseEngine.normalize_thread_id
        self.assertEqual(normalize("https://muse.ai/thread/abc_123/"), "abc_123")
        self.assertEqual(normalize("/thread/abc-123"), "abc-123")
        for invalid in ["new", "../x", "", "//other.invalid/thread/a", "https://muse.ai/thread/a?q=x", "a/b"]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                normalize(invalid)

    def test_continuation_prompts_allow_existing_context(self):
        image = app.build_image_prompt(app.ImageRequest(prompt="换成红色外套", previous_task_id=self.previous["id"]))
        self.assertTrue(image.startswith("换成红色外套"))
        self.assertNotIn("在当前旁聊中继续生图", image)
        self.assertNotIn("从零绘制", image)
        new_image = app.build_image_prompt(app.ImageRequest(prompt="画个角色"))
        self.assertTrue(new_image.startswith("画个角色"))
        self.assertNotIn("全新文生图创作", new_image)
        ratio = app.build_image_prompt(app.ImageRequest(prompt="2D 手绘动画", size="16:9"))
        self.assertTrue(ratio.startswith("2D 手绘动画"))
        self.assertIn("16:9", ratio)
        self.assertIn("【直出要求】", ratio)
        video = app.build_video_prompt(app.VideoRequest(prompt="人物继续走动", thread_id="fixture"))
        self.assertIn("沿用之前的角色", video)
        self.assertNotIn("严禁参考任何历史图片或上下文", video)

    def engine_fixture(self):
        engine = app.MuseEngine(app.CFG)
        engine.page = Mock()
        engine.page.js.return_value = "/thread/thread-fixture"
        for name in ["ensure_page", "reset_thread", "_scroll_bottom", "_clear_attachments", "_open_thread"]:
            setattr(engine, name, Mock())
        engine._generate_attached = Mock(return_value=dict(self.media))
        return engine

    def test_new_and_continue_navigation(self):
        engine = self.engine_fixture()
        result = engine.generate({}, "new")
        engine.reset_thread.assert_called_once_with(for_chat=False)
        engine._open_thread.assert_not_called()
        self.assertEqual(result["thread_id"], "thread-fixture")
        engine.reset_thread.reset_mock()
        engine.generate({}, "continue", thread_id="thread-fixture")
        engine.reset_thread.assert_not_called()
        self.assertEqual(engine._open_thread.call_args.args[0], "thread-fixture")

    def test_navigation_failure_never_submits(self):
        engine = self.engine_fixture()
        engine._open_thread.side_effect = app.MuseGenerationError("unavailable")
        with self.assertRaises(app.MuseGenerationError):
            engine.generate({}, "x", thread_id="thread-fixture")
        engine._generate_attached.assert_not_called()

    def test_metadata_failure_preserves_media(self):
        engine = self.engine_fixture()
        engine.page.js.side_effect = RuntimeError("CDP disconnected")
        self.assertEqual(engine.generate({}, "x")["filename"], "fixture.png")
        self.assertEqual(engine.generate({}, "x", thread_id="thread-fixture")["thread_id"], "thread-fixture")

    def test_open_existing_requires_history_and_rejects_busy(self):
        engine = app.MuseEngine(app.CFG)
        engine.page = Mock()
        with patch.object(engine, "_wait_ws_ready", return_value=True):
            engine.page.js.return_value = json.dumps({"path": "/thread/thread-fixture", "ready": True, "busy": False})
            engine._open_thread("thread-fixture", 1)
            engine.page.js.return_value = json.dumps({"path": "/thread/thread-fixture", "ready": True, "busy": True})
            with self.assertRaisesRegex(app.MuseGenerationError, "仍在生成"):
                engine._open_thread("thread-fixture", 1)
            for state in [{"path": "/thread/new", "ready": True}, {"path": "/thread/thread-fixture", "ready": False}]:
                engine.page.js.return_value = json.dumps(state)
                with self.assertRaisesRegex(app.MuseGenerationError, "未加载完成"):
                    engine._open_thread("thread-fixture", 0.01)

    def test_continuation_never_hedges_rotates_or_retries(self):
        with patch.object(app, "_renew_and_persist", return_value=None), \
             patch.object(app, "_bind_account_proxy"), patch.object(app, "_clear_account_proxy"), \
             patch.object(app.engine, "start"), patch.object(app.engine, "reset_thread") as reset, \
             patch.object(app.engine, "close_current_page"), \
             patch.object(app, "VIDEO_HEDGE", True), patch.object(app, "_overload_recent", return_value=True), \
             patch.object(app, "_run_generation_hedged") as hedge:
            for error in [app.MuseServiceBusyError("busy"), app.MuseAuthError("expired"), app.MuseGenerationError("failed")]:
                with patch.object(app.engine, "generate", side_effect=error) as generate:
                    with self.assertRaises(type(error)):
                        app._run_generation("x", "video", 100, **self.options)
                    generate.assert_called_once()
                    self.assertEqual(generate.call_args.kwargs["account_id"], self.account["id"])
                    self.assertEqual(generate.call_args.kwargs["thread_id"], "thread-fixture")
                    self.assertFalse(app.GEN_LOCK.locked())
                    self.assertFalse(app.ACCOUNT_POOL.busy_accounts)
                    app.store.mark(self.account["id"], True, "")
            hedge.assert_not_called()
            reset.assert_not_called()

    def test_generation_excludes_existing_media_and_messages(self):
        engine = self.engine_fixture()
        engine._generate_attached = app.MuseEngine._generate_attached.__get__(engine)
        engine._send = Mock(return_value="clicked")
        engine.attachments = Mock(return_value=[
            {"src": "old-image", "tid": "presentation-image"},
            {"src": "old-cover", "vSrc": "old-video", "hasVideo": True, "tid": "presentation-video"},
        ])
        engine._agent_count = Mock(return_value=4)
        def fresh_attachment(*args, **kwargs):
            self.assertEqual(kwargs["baseline_sources"], {"old-image", "old-cover", "old-video"})
            self.assertEqual(kwargs["base_agent_cnt"], 4)
            self.assertEqual(kwargs["base_att_cnt"], 1)
            return {"src": "fresh-image", "tid": "presentation-image"}
        engine._wait_attachment = Mock(side_effect=fresh_attachment)
        engine._full_image_src = Mock(return_value=None)
        engine.extract_bytes = Mock(return_value=(b"fresh result", "image/png", ""))
        result = engine.generate({}, "continue", thread_id="thread-fixture")
        engine.extract_bytes.assert_called_once_with("fresh-image", expect="image")
        self.assertEqual(Path(result["path"]).read_bytes(), b"fresh result")

    def wait_task(self, tid):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            task = app.store.get_task(tid)
            if task["status"] in ("completed", "failed"):
                self.assertEqual(task["status"], "completed", task.get("error"))
                return task
            time.sleep(.01)
        self.fail("fixture worker did not complete")

    def test_image_video_workers_and_sync_return_metadata(self):
        def generation(*args, **kwargs):
            for key, value in self.options.items():
                self.assertEqual(kwargs[key], value)
            return dict(self.media), self.account["id"]
        with patch.object(app, "_run_generation", side_effect=generation):
            req = app.ImageRequest(prompt="continue", previous_task_id=self.previous["id"])
            response = app._queue_image(req, "continue", [])
            image_id = json.loads(response.body)["id"]
            image = self.wait_task(image_id)
            self.assertEqual(app.get_image_task(image_id)["thread_id"], "thread-fixture")
            self.assertEqual(image["account"], self.account["id"])
            sync = asyncio.run(app.images_generations(req))
            self.assertEqual(sync["thread_url"], self.media["thread_url"])
            self.assertEqual(sync["account"], self.account["id"])
            video = asyncio.run(app.create_video(app.VideoRequest(prompt="continue", previous_task_id=image_id)))
            finished = self.wait_task(video["id"])
            self.assertEqual(finished["thread_id"], "thread-fixture")
            self.assertEqual(finished["result"]["thread_url"], self.media["thread_url"])

    def test_video_queue_rejects_before_starting_worker(self):
        for _ in range(8):
            app.store.create_task("video", "queued")
        with patch.object(app, "_run_generation") as generate:
            with self.assertRaises(app.HTTPException) as caught:
                asyncio.run(app.create_video(app.VideoRequest(prompt="full")))
            self.assertEqual(caught.exception.status_code, 429)
            generate.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
