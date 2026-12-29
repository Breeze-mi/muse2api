"""Offline Markdown preservation and append-only chat regressions for issue #108."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from html_markdown import html_to_markdown
from engine import MuseEngine


class MarkdownTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory(prefix='muse-markdown-')
        self.addCleanup(home.cleanup)
        self.cfg = SimpleNamespace(profile_dir=home.name)

    def test_headings_emphasis_links_and_literals(self):
        html = '<h2>说明</h2><p><strong>重要</strong>、<em>斜体</em>、<del>旧值</del>，<a href="https://example.com/a(b)">文档</a> &amp; 更多。</p>'
        self.assertEqual(html_to_markdown(html), '## 说明\n\n**重要**、*斜体*、~~旧值~~，\n'.rstrip('\n') + '[文档](<https://example.com/a(b)>) & 更多。')
        self.assertEqual(html_to_markdown('<p>*原样* [方括号]</p>'), r'\*原样\* \[方括号\]')

    def test_lists_and_ordered_start(self):
        self.assertEqual(html_to_markdown('<ul><li>A<ul><li>B</li></ul></li><li>C</li></ul>'), '- A\n  - B\n- C')
        result = html_to_markdown('<ol start="10"><li>A<ul><li>B</li></ul></li></ol>')
        self.assertEqual(result, '10. A\n    - B')
        self.assertEqual(html_to_markdown('<ul><li>-\u200b 一项</li></ul>'), '- 一项')

    def test_code_keeps_indentation_and_backticks(self):
        html = '<pre><code class="language-python"><span>def f():</span>\n    return "``` &amp; 👩\u200d💻"</code></pre>'
        self.assertEqual(html_to_markdown(html), '````python\ndef f():\n    return "``` & 👩\u200d💻"\n````')
        self.assertEqual(html_to_markdown('<p><code>a  b</code></p>'), '`a  b`')
        self.assertEqual(html_to_markdown('<pre><code>x<br>  y</code></pre>'), '```\nx\n  y\n```')

    def test_tables_breaks_quotes_and_ui_noise(self):
        html = '<table><tr><th>A</th><th>B</th></tr><tr><td>x|y</td><td>1<br>2</td></tr></table>'
        self.assertEqual(html_to_markdown(html), '| A | B |\n| --- | --- |\n| x\\|y | 1<br>2 |')
        self.assertEqual(html_to_markdown('<p>第一行<br>第二行</p>'), '第一行  \n第二行')
        self.assertEqual(html_to_markdown('<blockquote><p>引用</p></blockquote><hr>'), '> 引用\n\n---')
        self.assertEqual(html_to_markdown('<button>复制<br><img src="x"></button><p>内容</p>'), '内容')

    def test_real_muse_code_wrapper_keeps_language_without_toolbar_text(self):
        html = ('<div data-hatch-code-block="true" class="hatch-md-code">'
                '<div class="hatch-md-code-header"><span>python</span><button>复制代码</button></div>'
                '<div data-lang="python"><div><pre class="chl"><code><div class="chl-group">'
                '<span class="chl-line"><span>def add(a, b):</span>\n</span>'
                '<span class="chl-line"><span>    return a + b</span>\n</span>'
                '</div></code></pre></div></div></div><p>说明。</p>')
        self.assertEqual(html_to_markdown(html), '```python\ndef add(a, b):\n    return a + b\n```\n\n说明。')
        self.assertEqual(html_to_markdown('<div data-hatch-code-block="true"><span>python</span></div>'), '')
        self.assertEqual(html_to_markdown('<span hidden>隐藏文本</span><p>可见</p>'), '可见')
        self.assertEqual(html_to_markdown('<ul><li><input type="checkbox" checked>完成</li></ul>'), '- [x] 完成')
        self.assertIn('| ---: |', html_to_markdown('<table><tr><th style="text-align:right">价格</th></tr><tr><td>1</td></tr></table>'))

    def test_unicode_joiners_and_renderer_artifacts(self):
        self.assertEqual(html_to_markdown('<p>你\u200b好\ufeff 👩\u200d💻 a\u200cb</p>'), '你好 👩\u200d💻 a\u200cb')

    def test_lazy_markdown_placeholder_is_not_reply_text(self):
        placeholder = ('<div data-hatch-loading-state="chat_message" data-visualcompletion="loading-state">'
                       '<div role="status" aria-busy="true" aria-label="正在加载带格式的消息">'
                       '<div aria-hidden="true" class="invisible whitespace-pre-line">'
                       'python\ndef add(a, b):\n    return a + b\n</div>'
                       '<div data-slot="skeleton" aria-hidden="true"></div></div></div>')
        self.assertEqual(html_to_markdown(placeholder), '')
        self.assertEqual(html_to_markdown('<p>说明。</p>' + placeholder), '说明。')
        self.assertEqual(html_to_markdown('<p>说明。</p>' + placeholder, partial=True), '')
        # Syntax highlighting initially hides the real code lines. Keep their
        # contents; only the whole-message loader above is a placeholder.
        code = ('<div data-hatch-code-block="true"><div data-lang="python"><pre><code>'
                '<span class="chl-line" style="visibility:hidden;display:block">def add(a, b):\n</span>'
                '<span class="chl-line" style="visibility:hidden;display:block">    return a + b\n</span>'
                '</code></pre></div></div>')
        self.assertEqual(html_to_markdown(code), '```python\ndef add(a, b):\n    return a + b\n```')

    def test_stream_waits_for_lazy_formatted_message(self):
        engine = MuseEngine(self.cfg)
        engine.page = Mock()
        engine._send = Mock()
        placeholder = ('<div data-hatch-loading-state="chat_message"><div role="status" aria-busy="true">'
                       '<div aria-hidden="true" class="invisible whitespace-pre-line">'
                       'python\ndef add(a, b):\n    return a + b\n</div></div></div>')
        formatted = ('<div data-hatch-code-block="true"><div data-lang="python"><pre><code>'
                     'def add(a, b):\n    return a + b\n</code></pre></div></div>')
        snapshots = [('<p>历史</p>', False, 1)] + [(placeholder, True, 2)] * 25 + [(formatted, False, 2)] * 15
        def poll(_):
            html, busy, count = snapshots.pop(0) if len(snapshots) > 1 else snapshots[0]
            return json.dumps({'cnt': count, 'total': count, 'html': html,
                               'txt': 'python def add(a, b): return a + b', 'stop': busy})
        engine.page.js.side_effect = poll
        clock = [0.0]
        def sleep(seconds): clock[0] += seconds
        with patch('engine.time', SimpleNamespace(time=lambda: clock[0], sleep=sleep)):
            chunks = list(engine._chat_stream_turn('hello', 10, None))
        self.assertEqual(''.join(chunks), '```python\ndef add(a, b):\n    return a + b\n```')

    def test_partial_conversion_holds_only_unfinished_block(self):
        html = '<div><h2>标题</h2><p>第一段</p><pre><code class="language-python">par</code></pre></div>'
        self.assertEqual(html_to_markdown(html, partial=True), '## 标题\n\n第一段\n\n')
        self.assertEqual(html_to_markdown('<p><strong>半段</strong></p>', partial=True), '')

    def test_engine_reads_html_instead_of_flattened_text(self):
        engine = MuseEngine(self.cfg)
        engine.page = Mock()
        engine.page.js.return_value = json.dumps({'cnt':1, 'total':1, 'txt':'标题正文', 'html':'<h2>标题</h2><p>正文</p>', 'stop':True})
        count, text, busy = engine._poll_chat()
        self.assertEqual((count, text, busy), (1, '## 标题\n\n正文', True))
        self.assertEqual(engine._chat_partial_text, '## 标题\n\n')

    def test_concurrent_chat_formatting_state_is_isolated(self):
        engine = MuseEngine(self.cfg)
        barrier = threading.Barrier(2)
        def worker(index):
            engine._chat_partial_text = f'account-{index}'
            engine._chat_reply_start = index
            barrier.wait(timeout=2)
            return engine._chat_partial_text, engine._chat_reply_start
        with ThreadPoolExecutor(max_workers=2) as pool:
            values = list(pool.map(worker, [1, 2]))
        self.assertEqual(values, [('account-1', 1), ('account-2', 2)])

    def test_stream_does_not_duplicate_rerendered_inline_or_code(self):
        engine = MuseEngine(self.cfg)
        engine.page = Mock()
        engine._send = Mock()
        snapshots = [
            ('<p>历史</p>', False, 1),
            ('<p><strong>Hel</strong></p>', True, 2),
            ('<p><strong>Hello</strong></p><pre><code class="language-python">p</code></pre>', True, 2),
            ('<p><strong>Hello</strong></p><pre><code class="language-python">print(1)\n</code></pre>', True, 2),
            ('<p><strong>Hello</strong></p><pre><code class="language-python">print(1)\n</code></pre><p>结束</p>', False, 2),
        ]
        def poll(_):
            if len(snapshots) > 1:
                html, busy, count = snapshots.pop(0)
            else:
                html, busy, count = snapshots[0]
            return json.dumps({'cnt':count, 'total':count, 'html':html, 'txt':'flattened', 'stop':busy})
        engine.page.js.side_effect = poll
        clock = [0.0]
        def sleep(seconds): clock[0] += seconds
        with patch('engine.time', SimpleNamespace(time=lambda:clock[0], sleep=sleep)):
            chunks = list(engine._chat_stream_turn('hello', 10, None))
        expected = '**Hello**\n\n```python\nprint(1)\n```\n\n结束'
        self.assertEqual(''.join(chunks), expected)
        self.assertEqual(chunks[0], '**Hello**\n\n')
        self.assertEqual(''.join(chunks).count('print(1)'), 1)


if __name__ == '__main__': unittest.main(verbosity=2)
