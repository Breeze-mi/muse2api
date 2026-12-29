"""Prompt persistence and media association without live accounts or generation."""
import asyncio
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
HOME = tempfile.TemporaryDirectory(prefix='muse-media-prompts-')
os.environ.update(MUSE2API_HOME=HOME.name, MUSE2API_PROFILE_ROOT=HOME.name,
                  MUSE2API_KEY='offline-prompts', MUSE2API_AUTO_UPDATE='0')
import app
from test_media_delete import Client
from store import Store

PROMPT = ('@Image1: 角色\n完整文本、引号 \'\" 与 <script>纯文字</script>\n' * 120) + '完整末尾'


class MediaPromptTests(unittest.TestCase):
    def setUp(self):
        app.store.tasks = {}
        app.store.media_metadata = {}
        app.store.accounts = []
        self.client = Client(app.app, {'Authorization':'Bearer offline-prompts'})
        self.file = "actor's scene.png"
        Path(app.CFG.media_dir, self.file).write_bytes(b'fixture')
        self.result = {'filename':self.file, 'kind':'image', 'size':7,
                       'thread_id':'fixture-thread', 'thread_url':'https://muse.ai/thread/fixture-thread'}

    async def media(self, name):
        response = await self.client.get('/admin/media')
        self.assertEqual(response.status_code, 200)
        return next(item for item in response.json()['media'] if item['name'] == name)

    def test_sync_generation_and_edit_save_full_prompts(self):
        async def check():
            for endpoint in ['/v1/images/generations', '/v1/images/edits']:
                with self.subTest(endpoint=endpoint), patch.object(app, '_run_generation', return_value=(self.result,'fixture-account')) as generate:
                    response = await self.client.post(endpoint, json_data={'prompt':PROMPT, 'size':'9:16'})
                    self.assertEqual(response.status_code, 200, response.json())
                    item = await self.media(self.file)
                    self.assertEqual(item['prompt'], PROMPT)
                    self.assertEqual(item['api_prompt'], generate.call_args.args[0])
                    self.assertEqual(response.json()['data'][0]['revised_prompt'], PROMPT)
                    self.assertEqual(generate.call_args.args[1], 'image')
                    self.assertNotIn('cookies', item)
        asyncio.run(check())

    def test_async_image_and_video_save_metadata(self):
        async def check():
            with patch.object(app, '_run_generation', return_value=(self.result,'fixture-account')):
                response = await self.client.post('/v1/images/tasks', json_data={'prompt':PROMPT})
                self.assertEqual(response.status_code, 202, response.json())
                tid = response.json()['id']
                await self.wait_task(tid)
                item = await self.media(self.file)
                self.assertEqual(item['prompt'], PROMPT)
                self.assertEqual(item['task_id'], tid)
            name = 'fixture.mp4'
            Path(app.CFG.media_dir, name).write_bytes(b'fixture')
            video = {**self.result, 'filename':name, 'kind':'video', 'w':640, 'h':960}
            with patch.object(app, '_run_generation', return_value=(video,'fixture-account')) as generate:
                response = await self.client.post('/v1/videos', json_data={'prompt':PROMPT, 'seconds':'7', 'size':'9:16'})
                self.assertEqual(response.status_code, 200, response.json())
                tid = response.json()['id']
                await self.wait_task(tid)
                item = await self.media(name)
                self.assertEqual(item['prompt'], PROMPT)
                self.assertEqual(item['api_prompt'], generate.call_args.args[0])
                self.assertEqual(item['seconds'], 7)
                self.assertEqual(item['size'], '640x960')
                self.assertEqual(item['task_id'], tid)
        asyncio.run(check())

    async def wait_task(self, tid):
        for _ in range(200):
            task = app.store.get_task(tid)
            if task['status'] in ('completed','failed'):
                self.assertEqual(task['status'], 'completed', task)
                return
            await asyncio.sleep(.01)
        self.fail('Offline worker did not finish')

    def test_restart_task_clear_and_legacy_association(self):
        Path(app.CFG.media_dir, 'legacy file.png').write_bytes(b'legacy fixture')
        app.store.save_media_metadata(self.file, prompt=PROMPT, api_prompt=PROMPT+'\nsent',
                                      model='muse-image', cookies={'private':'excluded'}, images=['excluded'])
        task = app.store.create_task('image', 'legacy prompt')
        app.store.update_task(task['id'], status='completed', result={'url':'/v1/media/'+quote('legacy file.png')+'?download=1'},
                              api_prompt='legacy sent', cookies={'private':'excluded'})
        metadata = app.store.list_media_metadata()
        self.assertEqual(metadata['legacy file.png']['prompt'], 'legacy prompt')
        self.assertNotIn('cookies', metadata['legacy file.png'])
        app.store.clear_tasks()
        restarted = Store(app.CFG)
        self.assertEqual(restarted.list_media_metadata()['legacy file.png']['prompt'], 'legacy prompt')
        self.assertEqual(restarted.list_media_metadata()[self.file]['prompt'], PROMPT)
        self.assertNotIn('cookies', restarted.media_metadata[self.file])
        self.assertNotIn('images', restarted.media_metadata[self.file])
        response = asyncio.run(self.client.post('/admin/media/delete', json_data={'names':[self.file]}))
        self.assertEqual(response.json()['removed'], 1)
        self.assertNotIn(self.file, Store(app.CFG).media_metadata)

    def test_deleting_single_legacy_task_preserves_its_prompt(self):
        task = app.store.create_task('image', PROMPT)
        app.store.update_task(task['id'], status='completed', api_prompt=PROMPT+'\nsent',
                              result={'filename':self.file})
        self.assertTrue(app.store.delete_task(task['id']))
        self.assertEqual(Store(app.CFG).media_metadata[self.file]['prompt'], PROMPT)

    def test_missing_prompts_auth_and_metadata_failure(self):
        item = asyncio.run(self.media(self.file))
        self.assertNotIn('prompt', item)
        response = asyncio.run(Client(app.app, {}).get('/admin/media'))
        self.assertEqual(response.status_code, 401)
        with patch.object(app.store, 'save_media_metadata', side_effect=OSError('offline disk failure')):
            with patch.object(app, '_run_generation', return_value=(self.result,'fixture-account')):
                response = asyncio.run(self.client.post('/v1/images/generations', json_data={'prompt':'still succeeds'}))
        self.assertEqual(response.status_code, 200, response.json())


if __name__ == '__main__':
    unittest.main()
