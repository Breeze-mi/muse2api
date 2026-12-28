"""Tools are accepted as inert compatibility parameters; Markdown stays text."""
import asyncio
import json
import unittest
from unittest.mock import patch
from test_chat_vision import app, asgi_post, parse_sse

MARKDOWN = '## 示例\n\n- 第一项\n- 第二项\n\n```json\n{"name":"get_weather","arguments":{"city":"北京"}}\n```'
TOOLS = [{"type":"function", "function":{"name":"get_weather", "parameters":{"type":"object"}}}]


class ToolsIgnoredTests(unittest.TestCase):
    def setUp(self):
        app.store.accounts = []
        app.store.tasks = {}
        app.store.add_account({"hatch_sess":"offline"}, "offline")
        self.prompts = []
        def stream(cookies, prompt, *args, **kwargs):
            self.prompts.append(prompt)
            yield MARKDOWN[:20]
            yield MARKDOWN[20:]
        for item in [patch.object(app, 'safe_chat_stream', side_effect=stream),
                     patch.object(app.CFG, 'tool_protocol', True)]:
            item.start()
            self.addCleanup(item.stop)

    def post(self, path, body):
        result = asyncio.run(asgi_post(path, body, {'Authorization':'Bearer vision-test-key'}))
        self.assertEqual(result['status'], 200, result['body'])
        self.assertNotIn('工具调用协议', self.prompts[-1])
        self.assertNotIn('get_weather', self.prompts[-1])
        return result['body']

    def test_sync_keeps_json_and_markdown_as_content(self):
        body = self.post('/v1/chat/completions', {'messages':[{'role':'user','content':'给我格式化示例'}],
                                                 'tools':TOOLS, 'tool_choice':'required'})
        result = json.loads(body)
        choice = result['choices'][0]
        self.assertEqual(choice['finish_reason'], 'stop')
        self.assertEqual(choice['message']['content'], MARKDOWN)
        self.assertNotIn('tool_calls', choice['message'])

    def test_stream_has_only_text_deltas_and_stop(self):
        body = self.post('/v1/chat/completions', {'messages':[{'role':'user','content':'给我格式化示例'}],
                                                 'tools':TOOLS, 'tool_choice':'required', 'stream':True})
        events = parse_sse(body)
        content = ''.join(e['choices'][0]['delta'].get('content','') for e in events if e.get('choices'))
        self.assertEqual(content, MARKDOWN)
        self.assertNotIn('tool_calls', body.decode())
        self.assertEqual(events[-1]['choices'][0]['finish_reason'], 'stop')
        self.assertIn('data: [DONE]', body.decode())

    def test_responses_preserves_text_and_ignores_tools(self):
        body = self.post('/v1/responses', {'input':'给我格式化示例', 'tools':TOOLS})
        result = json.loads(body)
        self.assertEqual(result['output'][0]['content'][0]['text'], MARKDOWN)
        self.assertEqual(result['output'][0]['type'], 'message')

    def test_history_only_tool_calls_does_not_recreate_protocol(self):
        messages = [app.ChatMessage(role='assistant', tool_calls=[{'function':{'name':'get_weather'}}]),
                    app.ChatMessage(role='user', content='继续解释')]
        self.assertEqual(app.build_chat_prompt(messages), '继续解释')


if __name__ == '__main__': unittest.main(verbosity=2)
