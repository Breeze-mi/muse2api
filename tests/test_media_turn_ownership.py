"""Real Chromium checks for late/remounted history and exact viewer selection."""
import json
from pathlib import Path
import socket
import sys
import tempfile
from types import SimpleNamespace

from browser_fixture import find_chromium

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from engine import MuseEngine


def main():
    with tempfile.TemporaryDirectory(prefix='muse-turn-', ignore_cleanup_errors=True) as home:
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        cfg = SimpleNamespace(chromium=find_chromium(), cdp_port=port,
            home_dir=str(Path.home()), extra_path='', profile_dir=home+'/profile',
            data_dir=home, media_dir=home+'/media', download_dir=home+'/downloads')
        Path(cfg.download_dir).mkdir()
        engine = MuseEngine(cfg)
        try:
            engine.start()
            engine.page = page = engine._open_page()
            raw_js = page.js
            def checked_js(expression, *args, **kwargs):
                result = raw_js(expression, *args, **kwargs)
                if isinstance(result, dict) and result.get('exceptionDetails'):
                    raise AssertionError(str(result))
                return result
            page.js = checked_js
            page.js(r"""
              window.user=(id,text)=>`<div data-message-id="${id}" data-message-role="user">
                <div class="hatch-chat-groupable-bubble bg-chat-user-bubble">你：\n${text}</div></div>`;
              window.reply=(id,text)=>`<div data-message-id="${id}" data-message-role="assistant">
                <div class="hatch-chat-groupable-bubble hatch-agent-bubble-bg">${text}</div></div>`;
              window.card=(src)=>`<div data-testid="hatch-chat-attachment-presentation-video">
                <div role="button" data-hatch-video-wrapper="true"><img src="${src}"></div></div>`;
              document.body.innerHTML=user('old-user','生成喜羊羊')+reply('old-result','旧的小猫已完成');
            """)
            page.js(engine._BEGIN_MEDIA_TURN_JS % json.dumps('生成喜羊羊'))
            # The previous result was text-only at submission; its standalone
            # video card loads after the new request and acquires a fresh URL.
            page.js("document.querySelector('[data-message-id=old-result]').insertAdjacentHTML('beforeend',card('data:image/png;base64,b2xk'));document.body.insertAdjacentHTML('beforeend',user('new-user','生成喜羊羊')+reply('new-result','已经开始生成'))")
            assert engine.attachments() == [], 'late historical sibling card must not complete the new task'
            page.js("document.body.innerHTML=document.body.innerHTML")
            assert engine.attachments() == [], 'remounting history must not bypass ownership'
            page.js("document.querySelector('[data-message-id=new-result]').insertAdjacentHTML('beforeend',card('data:image/png;base64,bmV3'))")
            fresh = engine.attachments()
            assert len(fresh) == 1 and fresh[0]['src'].endswith('bmV3'), fresh
            page.js("document.body.innerHTML=document.body.innerHTML")
            fresh = engine.attachments()
            assert len(fresh) == 1 and fresh[0]['src'].endswith('bmV3'), 'new user anchor must survive remount'
            # Duplicate poster URLs cannot make the opener click the first old
            # image in history or an image from an existing viewer/sidebar.
            shared = 'data:image/png;base64,c2hhcmVk'
            page.js("document.querySelectorAll('img').forEach(m=>m.src="+json.dumps(shared)+");window.oldClicks=0;window.newClicks=0;document.querySelector('[data-message-id=old-result] [role=button]').onclick=()=>window.oldClicks++;document.querySelector('[data-message-id=new-result] [role=button]').onclick=()=>window.newClicks++")
            assert page.js(engine._OPEN_VIDEO_VIEWER_JS % json.dumps(shared)) == 'clicked'
            assert page.js('window.oldClicks===0 && window.newClicks===1')
            assert page.js(engine._OPEN_VIEWER_JS % json.dumps(shared)) == 'clicked'
            assert page.js('window.oldClicks===0 && window.newClicks===2')
            page.js("window.oldDownloads=0;window.newDownloads=0;for(const id of ['old-result','new-result']){const b=document.createElement('button');b.setAttribute('aria-label','Download');b.onclick=()=>id==='old-result'?window.oldDownloads++:window.newDownloads++;document.querySelector('[data-message-id='+id+'] [data-testid]').appendChild(b)}")
            assert engine._download_fallback(shared, timeout=0) is None
            assert page.js('window.oldDownloads===0 && window.newDownloads===1'), 'download fallback must use the selected current card'
            page.js("document.body.insertAdjacentHTML('beforeend','<aside>'+card('data:image/png;base64,c2lkZQ==')+'</aside><div role=dialog>'+card('data:image/png;base64,ZGlhbG9n')+'</div><form>'+card('data:image/png;base64,aW5wdXQ=')+'</form>')")
            assert len(engine.attachments()) == 1, 'viewer, sidebar and upload media must be excluded'
            page.js("document.body.insertAdjacentHTML('beforeend','<div class=hatch-agent-bubble-bg><img src=\"data:image/png;base64,b3JwaGFu\"></div>'+card('data:image/png;base64,b3JwaGFuMg=='))")
            assert len(engine.attachments()) == 1, 'unowned portal/background media must be excluded on pages with message IDs'
            # Nothing is accepted until the exact submitted prompt is visible.
            page.js(engine._BEGIN_MEDIA_TURN_JS % json.dumps('下一条新视频'))
            assert engine.attachments() == []
            page.js("document.body.innerHTML=user('last-user','下一条新视频')+reply('last-result','处理中')")
            assert engine.attachments() == []
            page.js("document.querySelector('[data-message-id=last-result]').insertAdjacentHTML('beforeend',card('data:image/png;base64,bGFzdA=='))")
            assert len(engine.attachments()) == 1
            # Legacy pages without message IDs still have a user-turn boundary.
            page.js("delete window.__muse2apiMediaTurn;delete window.__muse2apiHistoricalMedia;document.body.innerHTML='<div class=\"hatch-chat-groupable-bubble bg-chat-user-bubble\">旧请求</div><div id=old></div>'")
            page.js(engine._BEGIN_MEDIA_TURN_JS % json.dumps('新请求'))
            page.js("document.getElementById('old').innerHTML=card('data:image/png;base64,b2xk');document.body.insertAdjacentHTML('beforeend','<div class=\"hatch-chat-groupable-bubble bg-chat-user-bubble\">新请求</div><div id=fresh>'+card('data:image/png;base64,bmV3')+'</div>')")
            fresh = engine.attachments()
            assert len(fresh) == 1 and fresh[0]['src'].endswith('bmV3'), fresh
            # Images use the same ownership guard, including standalone cards
            # which arrive after a prior assistant message has been remounted.
            page.js("delete window.__muse2apiMediaTurn;delete window.__muse2apiHistoricalMedia;document.body.innerHTML=user('poster-old-user','旧的舞者图片')+reply('poster-old-result','旧图已生成')")
            page.js(engine._BEGIN_MEDIA_TURN_JS % json.dumps('广州宣传海报'))
            page.js("document.querySelector('[data-message-id=poster-old-result]').innerHTML+='<div data-testid=\"hatch-chat-attachment-presentation-image\"><img src=\"data:image/png;base64,b2xk\"></div>';document.body.insertAdjacentHTML('beforeend',user('poster-user','广州宣传海报')+reply('poster-result','已经开始生成'));document.body.innerHTML=document.body.innerHTML")
            assert engine.attachments() == [], 'an old image must not complete a new poster task'
            poster = 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/l9sAAAAASUVORK5CYII='
            page.js("document.querySelector('[data-message-id=poster-result]').innerHTML+='<div data-testid=\"hatch-chat-attachment-presentation-image\"><img src=\"'+"+json.dumps(poster)+"+'\"></div>'")
            engine._scroll_bottom = lambda: None
            selected = engine._wait_attachment('', 3, 'image')
            assert selected and selected['src'] == poster, selected
            # An old viewer is closed before reading the newly clicked viewer.
            page.js(r"""
              delete window.__muse2apiMediaTurn;delete window.__muse2apiHistoricalMedia;
              document.body.innerHTML=card('data:image/png;base64,cG9zdGVy');
              window.makeViewer=(src)=>{
                const d=document.createElement('div');d.setAttribute('role','dialog');
                d.innerHTML='<button aria-label="Close">Close</button><video src="'+src+'"></video>';
                d.querySelector('button').onclick=()=>d.remove();
                document.body.appendChild(d);const v=d.querySelector('video');
                Object.defineProperties(v,{videoWidth:{value:720},videoHeight:{value:1280},duration:{value:5}});
              };
              makeViewer('old-clip.mp4');
              document.querySelector('[data-hatch-video-wrapper]').onclick=()=>makeViewer('new-clip.mp4');
            """)
            resolved = engine._open_video_viewer('data:image/png;base64,cG9zdGVy', timeout=4)
            assert resolved and resolved['src'].endswith('new-clip.mp4'), resolved
            assert page.js("document.querySelectorAll('[role=dialog]').length===1")
            print('PASS: stable message IDs, late sibling cards, remounted history, repeated prompts, exact viewer, legacy boundary and stale viewer cleanup')
        finally:
            engine.stop()


if __name__ == '__main__':
    main()
