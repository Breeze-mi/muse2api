"""Offline scheduling, budget, persistence and provenance regressions."""
import json
import asyncio
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
HOME = tempfile.TemporaryDirectory(prefix='muse-scheduler-test-')
os.environ.update(MUSE2API_HOME=HOME.name, MUSE2API_PROFILE_ROOT=HOME.name,
                  MUSE2API_KEY='scheduler-test', MUSE2API_AUTO_UPDATE='0')
import app
from generation_timing import QueuePolicy, QueueSettings, TaskTiming



class GenerationQueueTests(unittest.TestCase):
    def setUp(self):
        app.store.accounts=[];app.store.tasks={}
        self.accounts=[app.store.add_account({"hatch_sess":n},n) for n in ["a","b","c"]]
        policy=QueuePolicy(str(Path(HOME.name)/"queue-test.json"));policy.save(QueueSettings())
        self.patches=[patch.object(app,"QUEUE_POLICY",policy),patch.object(app,"GEN_LOCK",app.ConcurrencyLock(2)),
          patch.object(app,"ACCOUNT_POOL",app.AccountPoolManager(app.store)),patch.object(app,"_renew_and_persist",return_value=None),
          patch.object(app,"_sync_cookies"),patch.object(app.engine,"start"),patch.object(app.engine,"close_current_page"),patch.object(app.engine,"reset_thread")]
        for p in self.patches:p.start()
        self.addCleanup(lambda:[p.stop() for p in reversed(self.patches)])

    def test_queue_wait_does_not_consume_generation_budget(self):
        clock=[0.0];seen={};real_pool=app.ACCOUNT_POOL
        class QueuedLock:
            def acquire(self,timeout):clock[0]+=515;return True
            def release(self):seen['released']=True
        def lease(**kwargs):clock[0]+=20;return real_pool.acquire(**kwargs)
        def generate(*args,**kwargs):seen['timeout']=kwargs['timeout'];return {'filename':'x.mp4'}
        queues=[]
        with patch.object(app,'time',SimpleNamespace(monotonic=lambda:clock[0],time=time.time)), \
             patch.object(app,'GEN_LOCK',QueuedLock()),patch.object(real_pool,'acquire',wraps=real_pool.acquire) as acquire, \
             patch.object(app.engine,'generate',side_effect=generate):
            original=acquire._mock_wraps
            def delayed(**kwargs):clock[0]+=20;return original(**kwargs)
            acquire.side_effect=delayed
            app._run_generation('x','video',600,on_queue=queues.append)
        self.assertEqual(seen['timeout'],600)
        self.assertEqual(queues[-1],535)
        self.assertTrue(seen['released']);self.assertFalse(real_pool.busy_accounts)

    def test_retry_account_wait_does_not_consume_generation_budget(self):
        clock=[0.0];timeouts=[];real_acquire=app.ACCOUNT_POOL.acquire
        def lease(**kwargs):clock[0]+=50 if not timeouts else 90;return real_acquire(**kwargs)
        def generate(*args,**kwargs):
            timeouts.append(kwargs['timeout'])
            if len(timeouts)==1:clock[0]+=30;raise app.MuseAuthError('expired login')
            return {'filename':'x.mp4'}
        with patch.object(app,'time',SimpleNamespace(monotonic=lambda:clock[0],time=time.time)), \
             patch.object(app.ACCOUNT_POOL,'acquire',side_effect=lease),patch.object(app.engine,'generate',side_effect=generate):
            app._run_generation('x','video',600)
        self.assertEqual(timeouts,[600,570])

    def test_original_timeout_is_not_overwritten(self):
        clock=[0.0];calls=[]
        def generate(*args,**kwargs):clock[0]+=605;calls.append(1);raise app.MuseGenerationError('original upstream timeout')
        with patch.object(app,'time',SimpleNamespace(monotonic=lambda:clock[0],time=time.time)),patch.object(app.engine,'generate',side_effect=generate):
            with self.assertRaisesRegex(app.MuseGenerationError,'original upstream timeout'):
                app._run_generation('x','video',600)
        self.assertEqual(calls,[1]);self.assertFalse(app.GEN_LOCK.locked());self.assertFalse(app.ACCOUNT_POOL.busy_accounts)

    def test_queue_failure_never_generates(self):
        with patch.object(app.GEN_LOCK,'acquire',return_value=False),patch.object(app.engine,'generate') as generate:
            with self.assertRaisesRegex(app.MuseGenerationError,'排队时限'):app._run_generation('x','video',1)
        generate.assert_not_called()

    def test_failed_job_keeps_account_and_durations(self):
        with patch.object(app.engine,'generate',side_effect=app.MuseModelRefusalError('只有文字，无媒体')):
            result=asyncio.run(app.create_video(app.VideoRequest(prompt='x')))
            until=time.monotonic()+2
            while app.store.get_task(result['id'])['status'] in ['queued','processing'] and time.monotonic()<until:time.sleep(.01)
        task=app.store.get_task(result['id'])
        self.assertEqual(task['status'],'failed');self.assertIn(task['account'],[a['id'] for a in self.accounts])
        self.assertIn('只有文字',task['last_error']);self.assertEqual(task['attempt'],1)
        self.assertGreaterEqual(task['total_elapsed'],task['elapsed']);self.assertIn('queue_elapsed',task)

    def test_panel_overrides_persist_and_request_timeout_takes_priority(self):
        with patch.object(app.CFG,'chat_timeout',300), patch.object(app.CFG,'image_timeout',240), patch.object(app.CFG,'video_timeout',600):
            self.assertEqual(app.generation_timeout('chat'),300)
            self.assertEqual(app.generation_timeout('image'),240)
            self.assertEqual(app.generation_timeout('video',duration=10),600)
            self.assertEqual(app.generation_timeout('video',duration=25),840)
            app.save_generation_queue(QueueSettings(chat_timeout=900,image_timeout=1800,video_timeout=2400))
            persisted=QueuePolicy(str(app.QUEUE_POLICY.path)).settings()
            self.assertEqual(persisted['video_timeout'],2400)
            self.assertEqual(app.generation_timeout('chat'),900)
            self.assertEqual(app.generation_timeout('image'),1800)
            self.assertEqual(app.generation_timeout('video',duration=25),2400)
            self.assertEqual(app.generation_timeout('video',requested=75,duration=25),75)
            app.save_generation_queue(QueueSettings(queue_timeout=600))
            self.assertEqual(app.generation_timeout('video'),2400,'Old queue-only clients must preserve timeouts')
            app.save_generation_queue(QueueSettings(video_timeout=None))
            self.assertEqual(app.generation_timeout('video',duration=25),840)
            self.assertEqual(app.admin_status()['config']['image_timeout'],1800)

    def test_panel_timeout_validation_and_extended_image_budget(self):
        from pydantic import ValidationError
        for field in ('chat_timeout','image_timeout','video_timeout'):
            for value in (0,-1,86401):
                with self.assertRaises(ValidationError):QueueSettings(**{field:value})
        self.assertEqual(app.ImageRequest(prompt='x',timeout=1800).timeout,1800)
        for model,kwargs in [(app.ImageRequest,{'prompt':'x'}),(app.VideoRequest,{'prompt':'x'}),
                             (app.ChatRequest,{}),(app.ResponsesRequest,{})]:
            with self.assertRaises(ValidationError):model(**kwargs,timeout=-1)

    def test_legacy_queue_file_preserves_original_defaults(self):
        path=Path(HOME.name)/'legacy-queue.json'
        path.write_text('{"queue_timeout":7200}')
        old=QueuePolicy(str(path)).settings()
        self.assertEqual(old['queue_timeout'],7200)
        self.assertIsNone(old['video_timeout'])

    def test_chat_retry_shares_generation_budget_and_excludes_account_wait(self):
        clock=[0.0];timeouts=[];real_acquire=app.ACCOUNT_POOL.acquire
        def lease(**kwargs):
            clock[0]+=50 if not timeouts else 90
            return real_acquire(**kwargs)
        def stream(*args,**kwargs):
            timeouts.append(args[3])
            if len(timeouts)==1:
                clock[0]+=30
                raise app.MuseAuthError('expired login')
            return iter(['ok'])
        with patch.object(app,'time',SimpleNamespace(monotonic=lambda:clock[0],time=time.time)), \
             patch.object(app.ACCOUNT_POOL,'acquire',side_effect=lease),patch.object(app.engine,'chat_stream',side_effect=stream):
            result=list(app.safe_chat_stream(self.accounts[0]['cookies'],'hello',None,600,self.accounts[0]['id']))
        self.assertEqual(result,['ok'])
        self.assertEqual(timeouts,[600,570])
        self.assertFalse(app.GEN_LOCK.locked());self.assertFalse(app.ACCOUNT_POOL.busy_accounts)

    def test_busy_account_inventory_and_quota_conflict_preserve_cache(self):
        account=self.accounts[0]
        cached={'found':True,'weekly_used_pct':39,'checked_at':123}
        app.store.update_account(account['id'],ok=True,quota=cached)
        task=app.store.create_task('video','fixture')
        app.store.update_task(task['id'],status='processing',account=account['id'])
        app.ACCOUNT_POOL.acquire(account_id=account['id'],kind='video',timeout=1)
        try:
            view=app.list_accounts()
            current=next(a for a in view['accounts'] if a['id']==account['id'])
            self.assertTrue(current['busy'])
            self.assertEqual(current['busy_kind'],'video')
            self.assertEqual(current['busy_task_id'],task['id'])
            self.assertEqual(view['stats']['busy'],1)
            self.assertEqual(app.admin_status()['accounts'][0]['busy'],True)
            self.assertNotIn('cookies',current)
            with patch.object(app.engine,'quota') as probe:
                with self.assertRaises(app.HTTPException) as caught:asyncio.run(app.query_quota(account['id']))
            self.assertEqual(caught.exception.status_code,409)
            probe.assert_not_called()
            self.assertEqual(app.store.get_account(account['id'])['quota'],cached)
            self.assertTrue(app.store.get_account(account['id'])['ok'])
            with self.assertRaises(app.HTTPException) as caught:app.del_account(account['id'])
            self.assertEqual(caught.exception.status_code,409)
        finally:app.ACCOUNT_POOL.release(account['id'])
        self.assertFalse(app.list_accounts()['accounts'][0]['busy'])
        self.assertNotIn(account['id'],app.ACCOUNT_POOL.lease_info)

    def test_quota_does_not_block_behind_full_generation_capacity(self):
        app.GEN_LOCK.acquire();app.GEN_LOCK.acquire()
        try:
            with patch.object(app.engine,'quota') as probe:
                with self.assertRaises(app.HTTPException) as caught:asyncio.run(app.query_quota(self.accounts[0]['id']))
            self.assertEqual(caught.exception.status_code,409)
            probe.assert_not_called()
        finally:app.GEN_LOCK.release();app.GEN_LOCK.release()

    def test_unfinished_tasks_survive_delete_and_clear(self):
        running=app.store.create_task('video','running')
        app.store.update_task(running['id'],status='processing')
        queued=app.store.create_task('image','queued')
        done=app.store.create_task('image','done')
        app.store.update_task(done['id'],status='completed')
        with self.assertRaises(app.HTTPException) as caught:app.del_task(running['id'])
        self.assertEqual(caught.exception.status_code,409)
        self.assertEqual(app.clear_tasks({})['removed'],1)
        self.assertIsNotNone(app.store.get_task(running['id']))
        self.assertIsNotNone(app.store.get_task(queued['id']))
        app.store.update_task(running['id'],status='failed')
        self.assertEqual(app.del_task(running['id']),{'deleted':True})

if __name__=="__main__":unittest.main(verbosity=2)
