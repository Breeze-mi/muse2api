"""OpenAI wire-format checks using the actual ASGI application; no live account."""
import asyncio
import base64
import json
from pathlib import Path
import unittest
from unittest.mock import patch
from test_chat_vision import app
from test_async_images import Client


def events(body):
    return [json.loads(line[6:]) for line in body.decode().splitlines() if line.startswith('data: ') and line[6:] != '[DONE]']


class OpenAIContractTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        app.store.accounts = []
        app.store.tasks = {}
        app.store.add_account({'hatch_sess':'offline'}, 'offline')
        self.client = Client(app.app, {'Authorization':'Bearer vision-test-key'})
        item = patch.object(app, 'safe_chat_stream', return_value=iter(['Hello ', 'world']))
        item.start()
        self.addCleanup(item.stop)

    async def test_chat_fields_and_validation(self):
        response = await self.client.post('/v1/chat/completions', json={
            'model':'muse-spark', 'messages':[{'role':'user','content':'hello'}],
            'max_completion_tokens':128, 'temperature':0.5, 'top_p':0.9, 'n':1})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['object'], 'chat.completion')
        self.assertEqual(data['choices'][0]['message']['content'], 'Hello world')
        for field, value in [('temperature',3), ('top_p',2), ('max_completion_tokens',0)]:
            response = await self.client.post('/v1/chat/completions', json={
                'messages':[{'role':'user','content':'hello'}], field:value})
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json()['error']['type'], 'invalid_request_error')

    async def test_responses_sequence_and_completion(self):
        response = await self.client.post('/v1/responses', json={
            'input':'hello', 'stream':True, 'metadata':{'shot':'03'}})
        self.assertEqual(response.status_code, 200)
        stream = events(response.body)
        self.assertEqual([e['sequence_number'] for e in stream], list(range(len(stream))))
        types = [e['type'] for e in stream]
        self.assertEqual(types[:2], ['response.created', 'response.in_progress'])
        self.assertEqual(stream[0]['response']['output'], [])
        self.assertEqual(stream[1]['response']['output'], [])
        self.assertLess(types.index('response.output_text.done'), types.index('response.content_part.done'))
        self.assertLess(types.index('response.content_part.done'), types.index('response.output_item.done'))
        self.assertEqual(types[-1], 'response.completed')
        data = stream[-1]['response']
        self.assertEqual(data['metadata'], {'shot':'03'})
        self.assertIsNone(data['error'])
        self.assertEqual(data['tools'], [])
        self.assertEqual(data['tool_choice'], 'none')
        self.assertEqual(data['output'][0]['content'][0]['text'], 'Hello world')

    async def test_responses_failure_is_structured(self):
        with patch.object(app, 'safe_chat_stream', side_effect=app.MuseGenerationError('upstream failed')):
            response = await self.client.post('/v1/responses', json={'input':'hello', 'stream':True})
        final = events(response.body)[-1]
        self.assertEqual(final['type'], 'response.failed')
        self.assertEqual(final['response']['error']['message'], 'upstream failed')
        self.assertEqual(final['response']['output'][0]['status'], 'incomplete')

    async def test_responses_failure_preserves_already_streamed_text(self):
        def partial(*args, **kwargs):
            yield 'Already received'
            raise app.MuseGenerationError('connection interrupted')
        with patch.object(app, 'safe_chat_stream', side_effect=partial):
            response = await self.client.post('/v1/responses', json={'input':'hello', 'stream':True})
        stream = events(response.body)
        self.assertEqual(stream[-1]['type'], 'response.failed')
        self.assertEqual(stream[-1]['response']['output'][0]['content'][0]['text'], 'Already received')
        self.assertEqual(stream[-1]['response']['output'][0]['status'], 'incomplete')
        self.assertNotIn('response.completed', [event['type'] for event in stream])

    async def test_unsupported_image_controls_never_generate(self):
        with patch.object(app, '_run_generation') as generate:
            for path, fields in [('/v1/images/generations',{'response_format':'invalid'}),
                                 ('/v1/images/generations',{'stream':True}),
                                 ('/v1/images/generations',{'prompt':' '}),
                                 ('/v1/images/edits',{'stream':True})]:
                response = await self.client.post(path, json={'prompt':'image', **fields})
                self.assertEqual(response.status_code, 400, response.json())
                self.assertIn('message', response.json()['error'])
            generate.assert_not_called()

    async def test_existing_n_and_mask_compatibility_is_preserved(self):
        result = {'filename':'fixture.png', 'size':12, 'kind':'image'}
        with patch.object(app, '_run_generation', return_value=(result, 'fixture-account')) as generate:
            response = await self.client.post('/v1/images/generations', json={'prompt':'image', 'n':2})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(response.json()['data']), 1)
            response = await self.client.post('/v1/images/edits', json={'prompt':'image', 'n':2, 'mask':'legacy-mask'})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(response.json()['data']), 1)
            self.assertEqual(generate.call_count, 2)

    async def test_invalid_video_seconds_and_stateful_response(self):
        response = await self.client.post('/v1/videos', json={'prompt':'video','seconds':'invalid'})
        self.assertEqual(response.status_code, 400)
        response = await self.client.post('/v1/responses', json={'input':'hello','previous_response_id':'resp_missing'})
        self.assertEqual(response.status_code, 400)
        self.assertIn('完整历史', response.json()['error']['message'])
        response = await self.client.get('/v1/videos/missing/content?variant=thumbnail')
        self.assertEqual(response.status_code, 400)
        self.assertIn('variant=video', response.json()['error']['message'])

    async def test_models_pagination_and_http_errors(self):
        models = (await self.client.get('/v1/models')).json()
        self.assertEqual(models['object'], 'list')
        self.assertTrue(all(isinstance(m['created'], int) for m in models['data']))
        for advertised in models['data']:
            detail=(await self.client.get('/v1/models/'+advertised['id'])).json()
            self.assertEqual(detail['id'],advertised['id'],'Model details must match the advertised ID, including versioned Muse models')
        tasks = [app.store.create_task('video','video') for _ in range(3)]
        first = (await self.client.get('/v1/videos?limit=1&order=asc')).json()
        self.assertEqual(len(first['data']), 1)
        self.assertTrue(first['has_more'])
        next_page = (await self.client.get('/v1/videos?limit=1&order=asc&after='+first['last_id'])).json()
        self.assertNotEqual(first['first_id'], next_page['first_id'])
        error = await self.client.get('/v1/not-an-endpoint')
        self.assertEqual(error.status_code, 404)
        self.assertEqual(set(error.json()['error']), {'type','message','param','code'})
        method = await self.client.post('/v1/models', json={})
        self.assertEqual(method.status_code, 405)
        self.assertIn('error', method.json())

    async def test_unhandled_failure_has_openai_envelope(self):
        @app.app.get('/v1/contract-error-fixture')
        def fail():
            raise RuntimeError('private implementation detail')
        response = await self.client.get('/v1/contract-error-fixture')
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json()['error']['code'], 'internal_error')
        self.assertNotIn('private implementation detail', response.body.decode())

    async def test_media_urls_are_absolute_without_public_base_and_consistent(self):
        result={'filename':'fixture.png','kind':'image','size':12}
        with patch.object(app.CFG,'public_base',''), patch.object(app,'_run_generation',return_value=(result,'offline')):
            response=await self.client.post('/v1/images/generations',json={'prompt':'image'},headers={'host':'canvas.example:18610'})
        self.assertEqual(response.json()['data'][0]['url'],'http://canvas.example:18610/v1/media/fixture.png')
        task=app.store.create_task('video','video')
        original={'filename':'fixture.mp4','bytes':42,'url':'/v1/media/fixture.mp4','kind':'video'}
        app.store.update_task(task['id'],status='completed',result=original,url=original['url'],video={'url':original['url']})
        with patch.object(app.CFG,'public_base',''):
            response=await self.client.get('/v1/videos/'+task['id'],headers={'host':'canvas.example:18610'})
        data=response.json()
        expected='http://canvas.example:18610/v1/media/fixture.mp4'
        self.assertEqual(data['url'],expected)
        self.assertEqual(data['video']['url'],expected)
        self.assertEqual(data['result']['url'],expected)
        self.assertEqual(app.store.get_task(task['id'])['result']['url'],original['url'],'Reading must not rewrite persisted tasks')
        with patch.object(app.CFG,'public_base','https://api.example/muse'):
            response=await self.client.get('/v1/videos/'+task['id'],headers={'host':'internal:18610'})
        self.assertEqual(response.json()['url'],'https://api.example/muse/v1/media/fixture.mp4')

    async def test_chat_stream_error_shape_terminates_without_success_finish(self):
        def partial(*args,**kwargs):
            yield 'received'
            raise app.MuseGenerationError('upstream interrupted')
        with patch.object(app,'safe_chat_stream',side_effect=partial):
            response=await self.client.post('/v1/chat/completions',json={'messages':[{'role':'user','content':'hello'}],'stream':True})
        stream=events(response.body)
        self.assertEqual(set(stream[-1]['error']),{'message','type','param','code'})
        self.assertEqual(stream[-1]['error']['code'],'502')
        self.assertTrue(response.body.rstrip().endswith(b'data: [DONE]'))
        self.assertFalse(any(c.get('finish_reason')=='stop' for e in stream for c in e.get('choices',[])))
        self.assertEqual(''.join(c.get('delta',{}).get('content','') for e in stream for c in e.get('choices',[])),'received')

    async def test_chat_stream_usage_chunk_matches_third_party_parsers(self):
        response=await self.client.post('/v1/chat/completions',json={'messages':[{'role':'user','content':'hello'}],
            'stream':True,'stream_options':{'include_usage':True},'tools':[{'type':'function','function':{'name':'ignored'}}],
            'tool_choice':'required','seed':42,'presence_penalty':0,'frequency_penalty':0})
        stream=events(response.body)
        self.assertTrue(all(e['usage'] is None for e in stream[:-1]))
        self.assertEqual(stream[-1]['choices'],[])
        self.assertIsInstance(stream[-1]['usage'],dict)
        self.assertEqual(stream[-2]['choices'][0]['finish_reason'],'stop')

    async def test_stream_heartbeat_is_not_output_text_or_an_event(self):
        for path,payload in [('/v1/chat/completions',{'messages':[{'role':'user','content':'hello'}],'stream':True}),
                             ('/v1/responses',{'input':'hello','stream':True})]:
            with patch.object(app,'safe_chat_stream',return_value=iter([None,'Hello world'])):
                response=await self.client.post(path,json=payload)
            self.assertIn(b': keep-alive\n\n',response.body)
            stream=events(response.body)
            if path.endswith('completions'):
                text=''.join(c.get('delta',{}).get('content','') for e in stream for c in e.get('choices',[]))
            else:
                text=stream[-1]['response']['output'][0]['content'][0]['text']
            self.assertEqual(text,'Hello world')

    async def test_media_head_supports_third_party_preflight(self):
        raw=base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/l9sAAAAASUVORK5CYII=')
        Path(app.CFG.media_dir,'head-fixture.png').write_bytes(raw)
        response=await self.client.request('HEAD','/v1/media/head-fixture.png')
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.body,b'')
        response=await self.client.get('/v1/media/head-fixture.png')
        self.assertEqual(response.body,raw)
        self.assertTrue(app.media_url('preview #1.png').endswith('/preview%20%231.png'))
        response=await self.client.request('HEAD','/v1/media/missing.png')
        self.assertEqual(response.status_code,404)
        self.assertIn('head',app.app.openapi()['paths']['/v1/media/{name}/thumbnail'])


if __name__ == '__main__': unittest.main(verbosity=2)
