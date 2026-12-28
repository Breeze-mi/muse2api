"""Final review regressions: local Git auth, archive boundaries and media paths."""
import base64
import io
import os
from pathlib import Path, PureWindowsPath
import subprocess
import sys
import tarfile
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
HOME = tempfile.TemporaryDirectory(prefix='muse-final-review-')
os.environ.update(MUSE2API_HOME=HOME.name, MUSE2API_PROFILE_ROOT=HOME.name,
                  MUSE2API_KEY='offline-final-review', MUSE2API_AUTO_UPDATE='0')
import app
from tools import build_admin


class FinalReviewTests(unittest.TestCase):
    def test_existing_git_remote_and_identity_are_preserved(self):
        with tempfile.TemporaryDirectory(prefix='muse git identity ') as directory:
            with patch.object(app, 'BASE_DIR', directory):
                app._git(['init', '-b', 'main']).check_returncode()
                remote = 'git@github.com:Breeze-mi/muse2api.git'
                for args in [['remote','add','origin',remote], ['config','user.name','Existing Owner'],
                             ['config','user.email','existing@example.invalid']]:
                    app._git(args).check_returncode()
                app._ensure_git_repo('fixture-token-must-not-be-persisted')
                self.assertEqual(app._git(['remote','get-url','origin']).stdout.strip(), remote)
                self.assertEqual(app._git(['config','--get','user.name']).stdout.strip(), 'Existing Owner')
                self.assertEqual(app._git(['config','--get','user.email']).stdout.strip(), 'existing@example.invalid')
                self.assertNotIn('fixture-token', Path(directory,'.git','config').read_text())

    def test_git_askpass_authenticates_locally_without_persisting_token(self):
        token = 'offline-git-auth-fixture'
        expected = 'Basic ' + base64.b64encode(('x-access-token:'+token).encode()).decode()
        seen, invocation = [], {}
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_GET(self):
                seen.append(self.headers.get('Authorization'))
                if seen[-1] != expected:
                    self.send_response(401)
                    self.send_header('WWW-Authenticate','Basic realm="offline Git fixture"')
                    self.end_headers()
                    return
                body = b'001e# service=git-upload-pack\n00000000'
                self.send_response(200)
                self.send_header('Content-Type','application/x-git-upload-pack-advertisement')
                self.send_header('Content-Length',str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        server = ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread = threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        original_run = subprocess.run
        def run(command, **kwargs):
            invocation.update(command=command, env=kwargs['env'])
            self.assertTrue(Path(kwargs['env']['GIT_ASKPASS']).is_file())
            return original_run(command, **kwargs)
        try:
            with tempfile.TemporaryDirectory(prefix='muse git auth ') as directory:
                with patch.object(app,'BASE_DIR',directory):
                    app._git(['init','-b','main']).check_returncode()
                    with patch('subprocess.run',side_effect=run):
                        result = app._git(['-c','http.proxy=','ls-remote',
                                           f'http://127.0.0.1:{server.server_port}/repo.git'],token=token)
                    self.assertEqual(result.returncode,0,result.stderr)
                    self.assertIn(expected,seen)
                    self.assertNotIn(token,' '.join(invocation['command']))
                    self.assertFalse(Path(invocation['env']['GIT_ASKPASS']).exists())
                    self.assertNotIn(token,Path(directory,'.git','config').read_text())
        finally:
            server.shutdown(); server.server_close(); thread.join(5)

    def test_private_github_downloads_get_authorization_without_mirror_leaks(self):
        token = 'offline-private-repository-fixture'
        with patch.object(app,'_github_update_transport',return_value=('', '',12)), patch('requests.get') as get:
            app._github_update_get('https://raw.githubusercontent.com/Breeze-mi/muse2api/main/version.json',token=token)
            self.assertEqual(get.call_args.kwargs['headers']['Authorization'],'Bearer '+token)
            app._github_update_get('https://codeload.github.com/Breeze-mi/muse2api/tar.gz/fixture',token=token)
            self.assertEqual(get.call_args.kwargs['headers']['Authorization'],'Bearer '+token)

    def test_media_drive_relative_and_symlink_escape_are_rejected(self):
        # A drive-relative name can override the intended root on Windows.
        self.assertEqual(str(PureWindowsPath(r'E:\repo\data\media') / 'C:secret.txt'),'C:secret.txt')
        with tempfile.TemporaryDirectory() as directory:
            media = Path(directory,'media'); media.mkdir()
            Path(media,'safe.png').write_bytes(b'fixture')
            with patch.object(app,'CFG',SimpleNamespace(media_dir=str(media))):
                for name in ['C:secret.txt','safe.png:hidden','../private.txt','..\\private.txt','bad\0.png']:
                    with self.subTest(name=name), self.assertRaises(app.HTTPException) as error:
                        app.get_media(name)
                    self.assertEqual(error.exception.status_code,400)
                self.assertEqual(Path(app.get_media('safe.png').path),media/'safe.png')
                outside = Path(directory,'outside.png'); outside.write_bytes(b'outside')
                try: Path(media,'alias.png').symlink_to(outside)
                except OSError: pass  # Windows may require Developer Mode for symlinks.
                else:
                    with self.assertRaises(app.HTTPException): app.get_media('alias.png')

    def test_tarball_update_preserves_runtime_files_and_rejects_unsafe_members(self):
        target = 'b'*40
        buffer = io.BytesIO()
        files = {'repo/app.py':b'updated fixture', 'repo/.env':b'overwrite forbidden',
                 'repo/data/accounts.json':b'overwrite forbidden', 'repo/C:/escape.txt':b'forbidden',
                 'repo/web/../../escape.txt':b'forbidden', 'repo/downloads/private.txt':b'forbidden'}
        with tarfile.open(fileobj=buffer,mode='w:gz') as archive:
            for name, data in files.items():
                member = tarfile.TarInfo(name); member.size=len(data)
                archive.addfile(member,io.BytesIO(data))
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); (root/'data').mkdir()
            (root/'.env').write_text('private fixture')
            (root/'data/accounts.json').write_text('private fixture')
            (root/'version.json').write_text('{"version":"1.6.20"}')
            app.store.tasks={}
            with patch.object(app,'BASE_DIR',directory), patch.object(app,'CFG',SimpleNamespace(data_dir=str(root/'data'),base_dir=directory)), \
                 patch.object(app,'MANAGED_DEPLOYMENT',False), patch.object(app,'_ensure_git_repo'), \
                 patch.object(app,'_git',side_effect=OSError('offline Git fallback')), \
                 patch.object(app,'_github_update_transport',return_value=('', '',12)), \
                 patch.object(app,'_read_env_key',return_value=''), \
                 patch.object(app,'_check_update_sync',return_value={'remote_commit':target,'remote_sha':target[:7]}), \
                 patch.object(app,'_github_update_get',return_value=SimpleNamespace(status_code=200,content=buffer.getvalue())):
                result=app._upgrade_from_github_sync()
                self.assertEqual(result['via'],'tarball')
                self.assertEqual((root/'app.py').read_bytes(),b'updated fixture')
                self.assertEqual((root/'.env').read_text(),'private fixture')
                self.assertEqual((root/'data/accounts.json').read_text(),'private fixture')
                self.assertFalse((root/'downloads').exists())
                self.assertEqual((root/'data/.installed_sha').read_text(),target)
                for name in ['C:/escape.txt','../escape.txt','.env','data/accounts.json','web/../../escape.txt']:
                    self.assertIsNone(app._update_member_path(name))

    def test_admin_build_cannot_read_a_sibling_with_the_same_prefix(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); (root/'web').mkdir(); (root/'web-other').mkdir()
            (root/'web-other/private.html').write_text('must stay outside')
            with patch.object(build_admin,'WEB_DIR',root/'web'):
                with self.assertRaises(ValueError): build_admin._read_part('../web-other/private.html')


if __name__ == '__main__':
    unittest.main()
