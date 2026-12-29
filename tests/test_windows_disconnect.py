"""Verify narrow Windows reset handling without hiding application failures."""
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
HOME = tempfile.TemporaryDirectory(prefix='muse-disconnect-')
os.environ.update(MUSE2API_HOME=HOME.name, MUSE2API_PROFILE_ROOT=HOME.name,
                  MUSE2API_KEY='offline-disconnect', MUSE2API_AUTO_UPDATE='0')
import app


class WindowsDisconnectTests(unittest.TestCase):
    def install(self, previous=None):
        loop = Mock()
        loop.get_exception_handler.return_value = previous
        with patch.object(app.os, 'name', 'nt'):
            app._install_windows_disconnect_handler(loop)
        return loop, loop.set_exception_handler.call_args.args[0]

    def test_real_proactor_shutdown_reset_completes_cleanup_once(self):
        from asyncio.proactor_events import _ProactorBasePipeTransport
        reset = ConnectionResetError('reset during shutdown')
        reset.winerror = 10054
        transport = _ProactorBasePipeTransport.__new__(_ProactorBasePipeTransport)
        transport._called_connection_lost = False
        transport._closing = True
        transport._protocol = Mock()
        transport._sock = sock = Mock()
        sock.fileno.return_value = 7
        sock.shutdown.side_effect = reset
        transport._server = server = Mock()
        loop, handler = self.install()
        try:
            transport._call_connection_lost(None)
        except ConnectionResetError as exc:
            handler(loop, {'exception': exc,
                           'handle': SimpleNamespace(_callback=transport._call_connection_lost)})
        else:
            self.fail('fixture must reproduce the interrupted Proactor cleanup')
        transport._protocol.connection_lost.assert_called_once_with(None)
        sock.close.assert_called_once()
        server._detach.assert_called_once_with()
        self.assertIsNone(transport._sock)
        self.assertIsNone(transport._server)
        self.assertTrue(transport._called_connection_lost)
        loop.default_exception_handler.assert_not_called()
        transport._call_connection_lost(None)
        sock.close.assert_called_once()

    def test_application_errors_and_other_callbacks_are_delegated(self):
        previous = Mock()
        loop, handler = self.install(previous)
        for exc in (RuntimeError('generation failed'), ConnectionResetError('not the Windows cleanup error')):
            context = {'exception': exc, 'handle': SimpleNamespace(_callback=lambda: None)}
            handler(loop, context)
            previous.assert_called_with(loop, context)
        reset = ConnectionResetError('reset in application')
        reset.winerror = 10054
        context = {'exception': reset, 'handle': SimpleNamespace(_callback=lambda: None)}
        handler(loop, context)
        previous.assert_called_with(loop, context)

    def test_cleanup_failure_is_reported(self):
        from asyncio.proactor_events import _ProactorBasePipeTransport
        transport = _ProactorBasePipeTransport.__new__(_ProactorBasePipeTransport)
        transport._called_connection_lost = False
        transport._closing = True
        transport._sock = Mock()
        transport._server = None
        transport._sock.close.side_effect = OSError('close failed')
        reset = ConnectionResetError('reset')
        reset.winerror = 10054
        loop, handler = self.install()
        handler(loop, {'exception': reset,
                       'handle': SimpleNamespace(_callback=transport._call_connection_lost)})
        reported = loop.default_exception_handler.call_args.args[0]
        self.assertIsInstance(reported['exception'], OSError)
        self.assertIn('cleanup failed', reported['message'])
        transport._sock = None  # Do not run failing fake cleanup in __del__.

    def test_non_windows_loop_is_unchanged(self):
        loop = Mock()
        with patch.object(app.os, 'name', 'posix'):
            app._install_windows_disconnect_handler(loop)
        loop.set_exception_handler.assert_not_called()


if __name__ == '__main__':
    unittest.main(verbosity=2)
