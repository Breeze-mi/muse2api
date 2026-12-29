"""JSON encoding diagnostics and empty-edit safety; no real account or generation."""
import asyncio
import json
import unittest
from unittest.mock import patch
from test_chat_vision import app
from test_media_delete import Client


class RequestEncodingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        app.store.accounts=[]
        app.store.tasks={}
        app.store.add_account({'hatch_sess':'offline-encoding-fixture'},'offline')
        self.client=Client(app.app,{'Authorization':'Bearer vision-test-key'})

    async def post_bytes(self,body):
        return await self.client.request('POST','/v1/chat/completions',body=body,
                                         headers={'content-type':'application/json'})

    async def test_utf8_and_unicode_escaped_chinese_are_accepted(self):
        payload={'model':'muse-spark','messages':[{'role':'user','content':'写一个 Python 快排'}]}
        for ascii_only in (False,True):
            with self.subTest(ascii_only=ascii_only), patch.object(app,'safe_chat_stream',return_value=iter(['```python\npass\n```'])):
                response=await self.post_bytes(json.dumps(payload,ensure_ascii=ascii_only).encode('utf-8'))
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.json()['choices'][0]['message']['content'],'```python\npass\n```')

    async def test_gbk_chinese_is_normalized_without_changing_prompt(self):
        payload={'messages':[{'role':'user','content':'写一个 Python 快排'}]}
        for codec in ('gbk', 'gb18030'):
            with self.subTest(codec=codec), patch.object(app,'safe_chat_stream',return_value=iter(['成功'])) as generate:
                response=await self.post_bytes(json.dumps(payload,ensure_ascii=False).encode(codec))
            self.assertEqual(response.status_code,200)
            self.assertEqual(generate.call_args.args[1],'写一个 Python 快排')
            self.assertEqual(response.json()['choices'][0]['message']['content'],'成功')

    async def test_undecodable_input_fails_without_generation_or_echo(self):
        with patch.object(app,'safe_chat_stream') as generate:
            response=await self.post_bytes(b'{"messages":[{"role":"user","content":"private-marker\xff"}]}')
        self.assertEqual(response.status_code,400)
        error=response.json()['error']
        self.assertEqual(error['code'],'invalid_json_encoding')
        self.assertIn('UTF-8',error['message'])
        self.assertIn('--data-binary',error['message'])
        self.assertNotIn('private-marker',response.body.decode())
        generate.assert_not_called()

    async def test_legacy_encoding_for_responses_and_json_media(self):
        with patch.object(app,'safe_chat_stream',return_value=iter(['成功'])) as generate:
            response=await self.client.request('POST','/v1/responses',
                body=json.dumps({'input':'中文测试'},ensure_ascii=False).encode('gbk'),
                headers={'content-type':'application/json'})
        self.assertEqual(response.status_code,200)
        self.assertEqual(generate.call_args.args[1],'中文测试')
        with patch.object(app,'_run_generation',return_value=({'filename':'fixture.png','kind':'image','size':12},'offline')) as generate:
            response=await self.client.request('POST','/v1/images/generations',
                body=json.dumps({'prompt':'中文小猫'},ensure_ascii=False).encode('gbk'),
                headers={'content-type':'application/json'})
        self.assertEqual(response.status_code,200)
        self.assertIn('中文小猫',generate.call_args.args[0])

    async def test_normalizer_handles_split_multibyte_requests_and_updates_length(self):
        body=json.dumps({'prompt':'中文小猫'},ensure_ascii=False).encode('gbk')
        split=body.index('中'.encode('gbk'))+1
        inputs=[{'type':'http.request','body':body[:split],'more_body':True},
                {'type':'http.request','body':body[split:],'more_body':False}]
        scope={'type':'http','method':'POST','path':'/v1/images/generations',
               'headers':[(b'content-type',b'application/json'),(b'content-length',str(len(body)).encode())]}
        outputs=[]
        gate=asyncio.Event()
        async def receive(): return inputs.pop(0)
        async def send(message): outputs.append(message)
        async def application(inner_scope,inner_receive,inner_send):
            message=await inner_receive()
            self.assertEqual(json.loads(message['body']),{'prompt':'中文小猫'})
            self.assertEqual(dict(inner_scope['headers'])[b'content-length'],str(len(message['body'])).encode())
            await inner_send({'type':'http.response.start','status':200,'headers':[]})
            await inner_send({'type':'http.response.body','body':b'data: first\n\n','more_body':True})
            await gate.wait()
            await inner_send({'type':'http.response.body','body':b'data: [DONE]\n\n','more_body':False})
        task=asyncio.create_task(app.JSONRequestEncodingMiddleware(application)(scope,receive,send))
        await asyncio.sleep(0)
        self.assertEqual(outputs[1]['body'],b'data: first\n\n')
        self.assertEqual(dict(outputs[0]['headers'])[b'x-muse2api-request-encoding'],b'gb18030')
        self.assertFalse(task.done())
        gate.set();await task

    async def test_json_normalizer_leaves_multipart_untouched_and_preserves_disconnect(self):
        for mime in (b'multipart/form-data; boundary=fixture', b'application/json'):
            scope={'type':'http','method':'POST','path':'/v1/images/edits','headers':[(b'content-type',mime)]}
            messages=[{'type':'http.request','body':b'partial','more_body':True},{'type':'http.disconnect'}]
            expected=list(messages)
            async def receive(): return messages.pop(0)
            async def application(inner_scope,inner_receive,send):
                self.assertEqual(await inner_receive(),expected[0])
                self.assertEqual(await inner_receive(),expected[1])
            await app.JSONRequestEncodingMiddleware(application)(scope,receive,None)

    async def test_invalid_json_still_uses_openai_error_shape(self):
        response=await self.post_bytes(b'{"messages":')
        self.assertEqual(response.status_code,400)
        self.assertEqual(response.json()['error']['type'],'invalid_request_error')

    async def test_empty_edit_does_not_generate_but_prompt_only_legacy_edit_remains(self):
        result={'filename':'encoding-fixture.png','kind':'image','size':12}
        with patch.object(app,'_run_generation',return_value=(result,'offline-account')) as generate:
            response=await self.client.post('/v1/images/edits',json_data={})
            self.assertEqual(response.status_code,400)
            generate.assert_not_called()
            response=await self.client.post('/v1/images/edits',json_data={'prompt':'画一只小猫','n':2,'mask':'legacy-mask'})
            self.assertEqual(response.status_code,200)
            self.assertEqual(len(response.json()['data']),1)
            self.assertEqual(generate.call_count,1)

    async def test_request_trace_preserves_body_chunks_and_streaming(self):
        scope={'type':'http','method':'POST','path':'/v1/chat/completions','headers':[(b'x-request-id',b'encoding-test-001')]}
        inputs=[{'type':'http.request','body':b'{"message":','more_body':True},
                {'type':'http.request','body':b'"hello"}','more_body':False}]
        outputs=[]
        gate=asyncio.Event()
        async def receive():return inputs.pop(0)
        async def send(message):outputs.append(message)
        async def application(inner_scope,inner_receive,inner_send):
            self.assertEqual(inner_scope['state']['request_id'],'encoding-test-001')
            self.assertEqual((await inner_receive())['body'],b'{"message":')
            self.assertEqual((await inner_receive())['body'],b'"hello"}')
            await inner_send({'type':'http.response.start','status':200,'headers':[(b'content-type',b'text/event-stream')]})
            await inner_send({'type':'http.response.body','body':b'data: first\n\n','more_body':True})
            await gate.wait()
            await inner_send({'type':'http.response.body','body':b'data: [DONE]\n\n','more_body':False})
        task=asyncio.create_task(app.RequestTraceMiddleware(application)(scope,receive,send))
        await asyncio.sleep(0)
        self.assertEqual(outputs[1]['body'],b'data: first\n\n')
        self.assertEqual(dict(outputs[0]['headers'])[b'x-request-id'],b'encoding-test-001')
        self.assertFalse(task.done(),'SSE must stream before completion')
        gate.set();await task
        self.assertEqual(outputs[-1]['body'],b'data: [DONE]\n\n')

    async def test_request_trace_replaces_invalid_ids(self):
        scope={'type':'http','method':'GET','path':'/healthz','headers':[(b'x-request-id',b'bad\r\nvalue')]}
        sent=[]
        async def application(inner_scope,receive,send):
            await send({'type':'http.response.start','status':200,'headers':[]})
        async def send(message):sent.append(message)
        await app.RequestTraceMiddleware(application)(scope,None,send)
        value=dict(sent[0]['headers'])[b'x-request-id'].decode()
        self.assertEqual(len(value),32)
        self.assertEqual(scope['state']['request_id'],value)

    async def test_video_head_cors_preflight_is_allowed(self):
        response=await self.client.request('OPTIONS','/v1/videos/fixture/content',headers={
            'origin':'https://canvas.example','access-control-request-method':'HEAD',
            'access-control-request-headers':'authorization'})
        self.assertEqual(response.status_code,200)


if __name__=='__main__':unittest.main()
