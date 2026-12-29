"""Review regressions: disconnect cleanup, upload handles, deadlines and errors."""
import asyncio
import base64
import json
import threading
import time
import unittest
from unittest.mock import Mock, patch

from test_chat_vision import app
from test_async_images import Client
from cdp import CDP, CDPError
import websocket


class ReviewRegressions(unittest.TestCase):
    def setUp(self):
        app.store.accounts = []
        app.store.tasks = {}
        self.account = app.store.add_account({'hatch_sess': 'offline'}, 'offline')

    def test_disconnected_consumer_releases_full_queue_worker(self):
        filled, released = threading.Event(), threading.Event()
        lock = app.ConcurrencyLock(1)
        pool = app.AccountPoolManager(app.store)
        release = lock.release

        def release_slot():
            release()
            released.set()

        def source(*args, **kwargs):
            for i in range(1000):
                if i >= 101:
                    filled.set()
                yield str(i)

        with patch.object(app, 'GEN_LOCK', lock), patch.object(app, 'ACCOUNT_POOL', pool), \
             patch.object(lock, 'release', side_effect=release_slot), \
             patch.object(app, '_renew_and_persist', return_value=None), \
             patch.object(app, '_sync_cookies'), patch.object(app.engine, 'start'), \
             patch.object(app.engine, 'close_current_page'), \
             patch.object(app.engine, 'chat_stream', side_effect=source):
            stream = app.safe_chat_stream(self.account['cookies'], 'hello', None, 2, self.account['id'])
            try:
                self.assertEqual(next(stream), '0')
                self.assertTrue(filled.wait(2), 'The worker did not reach queue capacity')
            finally:
                stream.close()
            self.assertTrue(released.wait(2), 'Disconnected producer kept the generation slot')
            self.assertFalse(lock.locked())
            self.assertFalse(pool.busy_accounts)

    def test_browser_cleanup_does_not_discard_success(self):
        pool = app.AccountPoolManager(app.store)
        result = {'filename': 'fixture.png', 'size': 12, 'kind': 'image'}
        with patch.object(app, 'ACCOUNT_POOL', pool), \
             patch.object(app, '_renew_and_persist', return_value=None), \
             patch.object(app, '_sync_cookies'), patch.object(app.engine, 'start'), \
             patch.object(app.engine, 'generate', return_value=result), \
             patch.object(app.engine, 'close_current_page', side_effect=RuntimeError('cleanup')), \
             patch.object(app, '_clear_account_proxy') as clear:
            value, account_id = app._run_generation_locked('image', 'image', 2, self.account['id'])
        self.assertEqual(value, result)
        self.assertEqual(account_id, self.account['id'])
        self.assertFalse(pool.busy_accounts)
        clear.assert_called_once()

    def test_browser_cleanup_preserves_original_generation_error(self):
        pool = app.AccountPoolManager(app.store)
        original = app.MuseModelRefusalError('original failure')
        with patch.object(app, 'ACCOUNT_POOL', pool), \
             patch.object(app, '_renew_and_persist', return_value=None), \
             patch.object(app.engine, 'start'), \
             patch.object(app.engine, 'generate', side_effect=original), \
             patch.object(app, '_record_generation_failure', return_value=original), \
             patch.object(app.engine, 'close_current_page', side_effect=RuntimeError('cleanup')), \
             patch.object(app, '_clear_account_proxy') as clear:
            with self.assertRaises(app.MuseModelRefusalError) as error:
                app._run_generation_locked('image', 'image', 2, self.account['id'])
        self.assertIs(error.exception, original)
        self.assertFalse(pool.busy_accounts)
        clear.assert_called_once()

    def test_image_edits_normalizes_timeout_and_closes_uploads(self):
        async def check():
            from starlette.datastructures import FormData
            close = FormData.close
            closed = []

            async def record_close(form):
                await close(form)
                closed.extend(value.file.closed for _, value in form.multi_items() if hasattr(value, 'file'))

            image = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/l9sAAAAASUVORK5CYII=')
            client = Client(app.app, {'Authorization': 'Bearer vision-test-key'})
            result = {'filename': 'fixture.png', 'size': 12, 'kind': 'image'}
            with patch.object(FormData, 'close', record_close), \
                 patch.object(app, '_run_generation', return_value=(result, self.account['id'])) as generate:
                for timeout in ['120', 'bad', '1800', '86401']:
                    response = await client.post('/v1/images/edits', data={'prompt': 'image', 'timeout': timeout},
                        files={'image': ('fixture.png', image, 'image/png')})
                    self.assertEqual(response.status_code, 200 if timeout in ('120','1800') else 400, response.body)
                self.assertEqual(generate.call_count, 2)
                self.assertEqual(generate.call_args.args[2], 1800)
                self.assertIsInstance(generate.call_args.args[2], int)
                response = await client.post('/v1/images/edits', data={'prompt': 'image'},
                    files={'image': ('invalid.txt', b'no', 'text/plain')})
                self.assertEqual(response.status_code, 400)
            self.assertEqual(closed, [True] * 5)
        asyncio.run(check())

    def test_cdp_receive_obeys_short_deadline_and_restores_socket_timeout(self):
        socket = Mock()
        socket.gettimeout.return_value = 180

        def receive():
            time.sleep(min(socket.settimeout.call_args.args[0], 0.05))
            raise websocket.WebSocketTimeoutException()

        socket.recv.side_effect = receive
        client = object.__new__(CDP)
        client.ws, client.timeout, client._id, client._lock = socket, 180, 0, threading.Lock()
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            client.send('Runtime.evaluate', timeout=0.05)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertTrue(all(call.args[0] <= 0.06 for call in socket.settimeout.call_args_list[:-1]))
        socket.settimeout.assert_called_with(180)

    def test_cdp_closed_connection_fails_without_retry_spin(self):
        socket = Mock()
        socket.gettimeout.return_value = 180
        socket.recv.side_effect = websocket.WebSocketConnectionClosedException()
        client = object.__new__(CDP)
        client.ws, client.timeout, client._id, client._lock = socket, 180, 0, threading.Lock()
        with self.assertRaises(CDPError):
            client.send('Runtime.evaluate', timeout=1)
        socket.recv.assert_called_once()
        socket.settimeout.assert_called_with(180)


if __name__ == '__main__':
    unittest.main(verbosity=2)
