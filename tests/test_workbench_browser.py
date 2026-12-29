"""Real Chromium UI checks against local fixtures; no live account or generation."""
import argparse
import base64
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import requests
from cdp import CDP


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    now = int(time.time())
    full_prompt = ('角色 @Image1 与场景 @Image2：保留换行、引号 \'\" 与 <b>文字</b>。\n' * 100) + '提示词末尾标记'
    actual_prompt = full_prompt + '\n9:16，直接生成。'
    media = [{"name": "character.svg", "kind": "image", "url": "/fixture/character.svg", "bytes": 2048, "mtime": now},
             {"name": "scene.svg", "kind": "image", "url": "/fixture/scene.svg", "bytes": 3072, "mtime": now},
             {"name": "shot.mp4", "kind": "video", "url": "/fixture/shot.mp4", "bytes": 4096, "mtime": now}]
    media[0].update(prompt=full_prompt, api_prompt=actual_prompt, model='muse-image')
    tasks = [{'id':'task-fixture','kind':'image','prompt':full_prompt,'api_prompt':actual_prompt,
              'status':'completed','created_at':now,'result':{'filename':'character.svg','url':'/fixture/character.svg'}}]
    media_requests = []
    queue_settings = {'queue_timeout':3600,'chat_timeout':None,'image_timeout':None,'video_timeout':None}
    accounts = []
    for index, label in enumerate(["短剧 · 主角", "短剧 · 场景", "备用账号", "待重新登录", "暂停使用"]):
        accounts.append({"id": f"fixture-{index}", "label": label, "enabled": index != 4,
                         "ok": index != 3, "essential_ok": True, "cookie_count": 8,
                         "last_used": now-300*(index+1), "expires_at": now+36*3600,
                         "sess_expires_at": now+28*86400, "one_tap_ready": True,
                         "media_success_count": 12+index, "media_fail_count": index,
                         "quota": {"found": True, "plan": "Free plan", "weekly_used_pct": 7+index*17,
                                   "weekly_reset": "12-30", "checked_at": now-300},
                         "video_24h_count": 3+index,
                         "video_cooldown_left": 3600 if index == 2 else 0,
                         "video_cooldown_until": now+3600 if index == 2 else 0,
                         "note": "视频额度冷却，图片与对话可用" if index == 2 else "会话有效 · 自动保活 (VM: RUNNING)"})

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_GET(self):
            path = self.path.split("?")[0]
            if path in ("/", "/admin"):
                body, kind = (ROOT / "admin.html").read_bytes(), "text/html; charset=utf-8"
            elif path.startswith('/fixture/'):
                media_requests.append(path)
                if path.endswith('.svg'):
                    body = b'<svg xmlns="http://www.w3.org/2000/svg" width="720" height="960"><defs><linearGradient id="g" x2="1" y2="1"><stop stop-color="#314c7e"/><stop offset="1" stop-color="#db9f6f"/></linearGradient></defs><rect width="720" height="960" fill="url(#g)"/><circle cx="360" cy="330" r="145" fill="#edd3b6"/><path d="M130 900 Q130 510 360 510 Q590 510 590 900" fill="#263d5e"/><text x="360" y="940" text-anchor="middle" fill="white" font-size="22">Offline preview fixture</text></svg>'
                    kind = 'image/svg+xml'
                else:
                    body, kind = b'', 'video/mp4'
            else:
                data = {"accounts": accounts, "stats": {"total": 5, "healthy": 3, "error": 1, "disabled": 1},
                        "tasks": tasks, "media": media, "count": len(tasks), "browser_running": False,
                        "media_count": 0, "api_key": "offline-ui", "config": {},
                        "generation_queue": queue_settings, "up_to_date": True,
                        "has_update": False, "managed_deployment": False}
                body, kind = json.dumps(data).encode(), "application/json"
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.end_headers()
            self.wfile.write(body)
        def do_PUT(self):
            assert self.path == '/admin/generation-queue', 'Only timeout settings may change in this fixture'
            queue_settings.update(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            body=json.dumps(queue_settings).encode()
            self.send_response(200)
            self.send_header('Content-Type','application/json')
            self.end_headers()
            self.wfile.write(body)
        def do_POST(self):
            raise AssertionError("The UI test must not submit generation or account actions")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    chrome = os.environ.get("MUSE2API_TEST_CHROMIUM") or shutil.which("chromium") or shutil.which("google-chrome")
    if not chrome and os.name == "nt":
        chrome = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
    assert chrome and Path(chrome).exists(), "Set MUSE2API_TEST_CHROMIUM to a Chromium executable"
    with tempfile.TemporaryDirectory(prefix="muse-workbench-ui-", ignore_cleanup_errors=True) as home:
        proc = subprocess.Popen([chrome, "--headless=new", "--disable-gpu", "--no-first-run",
                                 "--no-default-browser-check", "--remote-allow-origins=*",
                                 f"--remote-debugging-port={port}", f"--user-data-dir={home}/profile",
                                 "--window-size=1440,1120", "about:blank"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        page = None
        try:
            session = requests.Session()
            session.trust_env = False
            deadline = time.monotonic()+20
            while time.monotonic() < deadline:
                try:
                    tab = next(t for t in session.get(f"http://127.0.0.1:{port}/json/list", timeout=1).json() if t.get("type") == "page")
                    page = CDP(tab["webSocketDebuggerUrl"], timeout=10)
                    break
                except (requests.RequestException, StopIteration): time.sleep(.1)
            assert page, "Isolated Chromium did not start"
            raw_js = page.js
            def checked_js(expression, *args, **kwargs):
                result = raw_js(expression, *args, **kwargs)
                if isinstance(result, dict) and result.get('exceptionDetails'):
                    raise AssertionError(expression + '\n' + json.dumps(result, ensure_ascii=False))
                return result
            page.js = checked_js
            page.send("Page.enable")
            page.send("Page.addScriptToEvaluateOnNewDocument", {"source": "window.uiErrors=[];window.addEventListener('error',e=>uiErrors.push(e.message));localStorage.setItem('muse2api_lang','zh');localStorage.setItem('muse2api_key','offline-ui');"})
            page.send("Page.navigate", {"url": f"http://127.0.0.1:{server.server_port}/admin"})

            def wait(expression):
                deadline = time.monotonic()+15
                while time.monotonic() < deadline:
                    if page.js(expression): return
                    time.sleep(.1)
                raise AssertionError(expression + '\n' + str(page.js("JSON.stringify({errors:window.uiErrors, tasks:typeof allTasks==='undefined'?null:allTasks.length, taskBody:$('taskBody')?.textContent.slice(0,500), active:document.querySelector('nav.tabs button.active')?.dataset.t})")))

            def screenshot(name):
                if args.screenshots:
                    args.screenshots.mkdir(parents=True, exist_ok=True)
                    result = page.send("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": True})
                    (args.screenshots / (name + ".png")).write_bytes(base64.b64decode(result["result"]["data"]))

            wait("typeof setPoolView==='function' && document.querySelectorAll('#poolCards article').length===5")
            wait("generationQueueLoaded && $('generationChatTimeout').value==='300'")
            assert page.js("$('generationVideoAuto').checked && $('generationVideoTimeout').disabled")
            page.js("$('generationVideoAuto').click();$('generationVideoTimeout').value='1800';$('generationChatTimeout').value='900';$('generationImageTimeout').value='1200';saveGenerationQueue()")
            wait("generationQueueLoaded && !$('generationQueueSave').disabled && $('generationVideoTimeout').value==='1800'")
            assert queue_settings['video_timeout']==1800 and queue_settings['image_timeout']==1200 and queue_settings['chat_timeout']==900
            assert page.js("!$('generationVideoTimeout').disabled")
            page.js("$('generationVideoAuto').click();saveGenerationQueue()")
            wait("generationQueueLoaded && !$('generationQueueSave').disabled && $('generationVideoAuto').checked && $('generationVideoTimeout').disabled")
            assert queue_settings['video_timeout'] is None
            # Busy health is displayed separately and maintenance controls cannot
            # submit while this account is leased by a generation worker.
            page.js("accounts[0].busy=true;accounts[0].busy_kind='video';accounts[0].busy_reason='正在生成视频';accounts[0].busy_task_id='fixture-busy';renderPool()")
            assert page.js("document.querySelector('[data-id=fixture-0]').textContent.includes('占用中') && document.querySelector('[data-id=fixture-0]').textContent.includes('正在生成视频')")
            assert page.js("Array.from(document.querySelectorAll('[data-id=fixture-0] .account-actions > button')).slice(0,3).every(b=>b.disabled)")
            page.js("queryQuota('fixture-0');testAcc('fixture-0');keepaliveOne('fixture-0')")
            page.js("setPoolView('table')")
            assert page.js("Array.from(document.querySelectorAll('#poolBody tr')).find(r=>r.children[1].textContent==='fixture-0').textContent.includes('占用中')")
            assert page.js("Array.from(document.querySelectorAll('#poolBody tr')).find(r=>r.children[1].textContent==='fixture-0').querySelectorAll('.act-btn:disabled').length===3")
            page.js("accounts[0].busy=false;setPoolView('cards');renderPool()")
            assert page.js("!document.querySelector('[data-id=fixture-0] .account-actions > button').disabled")
            page.js("loadTasks()")
            wait("allTasks.some(t=>t.id==='task-fixture')")
            page.js("allTasks.find(t=>t.id==='task-fixture').status='processing';renderTasks()")
            assert page.js("document.querySelector('#taskBody button.danger').disabled")
            page.js("allTasks.find(t=>t.id==='task-fixture').status='completed';renderTasks()")
            assert page.js("!document.querySelector('#taskBody button.danger').disabled")
            assert page.js("accountImportBody('[{\"name\":\"hatch_sess\",\"value\":\"fixture\",\"expirationDate\":2000000000}]','label').expires.hatch_sess===2000000000")
            assert page.js("accountImportBody('{\"hatch_sess\":\"fixture\"}','label').cookie_header.includes('hatch_sess')")
            assert page.js("accountImportBody('a | hatch_sess=a\\nb | hatch_sess=b','').batch.includes('hatch_sess=b')")
            assert page.js("!$('poolCards').hidden && $('poolTable').hidden")
            page.js("setTheme('light')")
            wait("document.documentElement.dataset.theme==='light' && $('themeToggle').title.includes('夜间')")
            assert page.js("!document.querySelector('#themeSel') && getComputedStyle(document.querySelector('.theme-moon')).display!=='none'")
            page.js("$('themeToggle').click()")
            wait("document.documentElement.dataset.theme==='dark' && $('themeToggle').title.includes('日间')")
            assert page.js("getComputedStyle(document.querySelector('.theme-sun')).display!=='none'")
            page.js("$('themeToggle').click()")
            wait("document.documentElement.dataset.theme==='light'")
            screenshot("accounts-light")
            page.js("$('poolSearch').value='主角';renderPool()")
            assert page.js("document.querySelectorAll('#poolCards article').length===1")
            page.js("$('poolSearch').value='';filterPool('cooling')")
            assert page.js("document.querySelectorAll('#poolCards article').length===1 && $('poolCards').textContent.includes('视频冷却')")
            page.js("filterPool('all');setPoolView('table')")
            assert page.js("!$('poolTable').hidden && $('poolCards').hidden && document.querySelectorAll('#poolBody tr').length===5")
            assert page.js("getComputedStyle($('poolTable')).backgroundColor==='rgb(255, 255, 255)'")
            screenshot("accounts-table")
            page.js("setPoolView('cards');setTheme('dark')")
            screenshot("accounts-dark")
            page.js("location.reload()")
            wait("typeof poolView!=='undefined' && document.querySelectorAll('#poolCards article').length===5")
            assert page.js("document.documentElement.dataset.theme==='dark' && $('themeToggle').title.includes('日间') && !$('poolCards').hidden")
            page.send("Emulation.setEmulatedMedia", {"features": [{"name": "prefers-color-scheme", "value": "light"}]})
            page.js("setTheme('auto')")
            wait("document.documentElement.dataset.theme==='light'")
            page.send("Emulation.setEmulatedMedia", {"features": [{"name": "prefers-color-scheme", "value": "dark"}]})
            wait("document.documentElement.dataset.theme==='dark'")
            page.js("setTheme('light');goTab('play');applyShotTemplate('dialogue')")
            assert page.js("!$('videoComposer').hidden && $('imageComposer').hidden")
            page.js("$('playImageTab').click()")
            assert page.js("!$('imageComposer').hidden && $('videoComposer').hidden")
            page.js("$('playVideoTab').click()")
            assert page.js("getComputedStyle(document.querySelector('.composer-settings')).position==='sticky'")
            assert page.js("$('vidMode').value==='image' && $('vidDur').value==='10' && $('vidSize').value==='9:16'")
            assert page.js("!$('vidReferenceArea').hidden && $('vidSourceField').hidden")
            image = Path(home) / "character.png"
            image.write_bytes(base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/l9sAAAAASUVORK5CYII="))
            scene = Path(home) / "scene.png"
            scene.write_bytes(image.read_bytes())
            node = page.send("DOM.getDocument")["result"]["root"]["nodeId"]
            upload = page.send("DOM.querySelector", {"nodeId": node, "selector": "#vidRefFiles"})["result"]["nodeId"]
            page.send("DOM.setFileInputFiles", {"nodeId": upload, "files": [str(image), str(scene)]})
            wait("document.querySelectorAll('#vidRefList .reference-item').length===2")
            assert page.js("$('vidRefList').textContent.includes('@Image1') && $('vidRefList').textContent.includes('@Image2')")
            screenshot("video-workbench-light")
            page.js("removePlayReference('vid',0)")
            assert page.js("playReferences.vid.length===1 && $('vidRefList').textContent.includes('@Image1') && !$('vidRefList').textContent.includes('@Image2')")
            # Both upload entry points share ordering, deduplication and validation.
            page.js("""window.dropFiles=(kind, files)=>{
              const dt=new DataTransfer();files.forEach(file=>dt.items.add(file));
              const zone=$(kind+'DropZone');
              const enter=new DragEvent('dragenter',{bubbles:true,cancelable:true,dataTransfer:dt});
              zone.dispatchEvent(enter);
              if(!zone.classList.contains('is-dragging')) throw new Error('Drop hover missing');
              const over=new DragEvent('dragover',{bubbles:true,cancelable:true,dataTransfer:dt});zone.dispatchEvent(over);
              if(!over.defaultPrevented) throw new Error('Drop not enabled');
              const drop=new DragEvent('drop',{bubbles:true,cancelable:true,dataTransfer:dt});zone.dispatchEvent(drop);
              if(!drop.defaultPrevented || zone.classList.contains('is-dragging')) throw new Error('Drop cleanup failed');
            };clearPlayReferences('vid');
            window.ref1=new File(['fixture'],'actor.png',{type:'image/png',lastModified:1});
            window.ref2=new File(['fixture'],'set.png',{type:'image/png',lastModified:2});
            dropFiles('vid',[ref1,ref2]);dropFiles('vid',[ref1]);""")
            assert page.js("playReferences.vid.length===2 && $('vidRefList').textContent.includes('@Image2')")
            page.js("dropFiles('vid',[new File(['fixture'],'voice.wav',{type:'audio/wav'})])")
            assert page.js("playReferences.vid.length===3 && $('vidRefList').textContent.includes('@Audio1')")
            page.js("$('playImageTab').click();dropFiles('img',[ref1,ref2]);dropFiles('img',[ref1])")
            assert page.js("playReferences.img.length===2 && $('imgRefList').textContent.includes('@Image2')")
            page.js("dropFiles('img',[new File(['no'],'bad.txt',{type:'text/plain'})])")
            assert page.js("playReferences.img.length===2")
            page.js("dropFiles('img',Array.from({length:9},(_,i)=>new File(['x'],'extra'+i+'.png',{type:'image/png'})))")
            assert page.js("playReferences.img.length===2"), 'An oversized batch must leave existing references intact'
            page.js("dropFiles('img',[new File([new Uint8Array(41*1024*1024)],'large.png',{type:'image/png'})])")
            assert page.js("playReferences.img.length===2")
            page.js("dropFiles('vid',Array.from({length:3},(_,i)=>new File([new Uint8Array(35*1024*1024)],'large'+i+'.wav',{type:'audio/wav'})))")
            assert page.js("playReferences.vid.length===3"), 'Total-size overflow must leave existing references intact'
            assert page.js("(()=>{const d=new DataTransfer();d.items.add(ref1);const e=new DragEvent('drop',{bubbles:true,cancelable:true,dataTransfer:d});document.body.dispatchEvent(e);return e.defaultPrevented})()")
            # Use valid local PNGs for the workbench screenshot after exercising drop events.
            page.js("clearPlayReferences('img')")
            upload = page.send("DOM.querySelector", {"nodeId": node, "selector": "#imgRefFiles"})["result"]["nodeId"]
            page.send("DOM.setFileInputFiles", {"nodeId": upload, "files": [str(image), str(scene)]})
            wait("playReferences.img.length===2")
            page.js("$('toasts').replaceChildren()")
            screenshot("image-dropzone-light")
            page.js("goTab('media');setMediaKind('')")
            wait("document.querySelectorAll('#mediaGrid .tile').length===3")
            assert page.js("!document.querySelector('#mediaGrid video')")
            assert '/fixture/shot.mp4' not in media_requests, 'Video listing must not fetch original videos'
            page.js("document.querySelector('#mediaGrid [data-preview-media]').click()")
            wait("$('mediaDialog').open && $('mediaPlayer').querySelector('img')?.naturalWidth===720")
            assert page.js("$('mediaPreviewInfo').textContent.includes('720 × 960') && $('mediaPreviewPrev').disabled && !$('mediaPreviewNext').disabled")
            assert page.js("$('mediaPreviewPrompt').textContent===" + json.dumps(full_prompt))
            assert page.js("!$('mediaApiPromptDetails').hidden && $('mediaPreviewApiPrompt').textContent===" + json.dumps(actual_prompt))
            assert page.js("!$('mediaPreviewPrompt').querySelector('b') && $('mediaPreviewPrompt').textContent.endsWith('提示词末尾标记')")
            wait("_mediaZoom.width>0 && $('mediaPlayer').clientWidth>0")
            # Let the initial dialog ResizeObserver finish before asserting zoom.
            page.js("new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))", await_promise=True)
            # Keep the pixel under the mouse fixed while zooming, across wheel units.
            page.js("""window.zoomAt=(delta,mode=0)=>{const r=$('mediaPlayer').getBoundingClientRect();
              window.wheelPoint={x:Math.round(r.left+r.width*.52),y:Math.round(r.top+r.height*.48)};
              const e=new WheelEvent('wheel',{deltaY:delta,deltaMode:mode,clientX:wheelPoint.x,clientY:wheelPoint.y,bubbles:true,cancelable:true});
              $('mediaPlayer').dispatchEvent(e);return e.defaultPrevented;};
              zoomMediaBy(2);zoomAt(0);window.stageRect=$('mediaPlayer').getBoundingClientRect();window.anchorBefore={x:(wheelPoint.x-stageRect.left-_mediaZoom.x)/_mediaZoom.scale,y:(wheelPoint.y-stageRect.top-_mediaZoom.y)/_mediaZoom.scale};""")
            assert page.js("zoomAt(-40) && _mediaZoom.scale>2")
            assert page.js("Math.abs((wheelPoint.x-stageRect.left-_mediaZoom.x)/_mediaZoom.scale-anchorBefore.x)<.01 && Math.abs((wheelPoint.y-stageRect.top-_mediaZoom.y)/_mediaZoom.scale-anchorBefore.y)<.01")
            assert page.js("zoomAt(2,1) && _mediaZoom.scale>1")
            # Use real pointer capture, then drag the enlarged image.
            point = json.loads(page.js("JSON.stringify((()=>{const r=$('mediaPlayer').getBoundingClientRect();return {x:r.left+r.width/2,y:r.top+r.height/2}})())"))
            before = page.js('_mediaZoom.x')
            page.send('Input.dispatchMouseEvent', {'type':'mousePressed',**point,'button':'left','clickCount':1})
            page.send('Input.dispatchMouseEvent', {'type':'mouseMoved','x':point['x']+30,'y':point['y']+20,'button':'left','buttons':1})
            page.send('Input.dispatchMouseEvent', {'type':'mouseReleased','x':point['x']+30,'y':point['y']+20,'button':'left','clickCount':1})
            wait("_mediaZoom.drag===null && !$('mediaPlayer').classList.contains('is-dragging')")
            assert abs(page.js('_mediaZoom.x') - before - 30) < .1, 'Drag must pan the image'
            page.js("zoomMediaBy(1000)")
            assert page.js("_mediaZoom.scale===8 && $('mediaZoomLevel').textContent==='800%'")
            page.js("zoomMediaBy(.00001)")
            assert page.js("_mediaZoom.scale===.25 && _mediaZoom.x>=0 && _mediaZoom.y>=0")
            page.js("$('mediaPlayer').dispatchEvent(new MouseEvent('dblclick',{bubbles:true}))")
            assert page.js("_mediaZoom.scale===1 && $('mediaZoomLevel').textContent==='100%'")
            # Clipboard fallback stays inside the modal, preserving the entire prompt.
            page.js("""window.savedWrite=navigator.clipboard.writeText;window.savedExec=document.execCommand;
              navigator.clipboard.writeText=async()=>{throw new Error('offline fallback')};
              document.execCommand=()=>{window.copiedPrompt=document.activeElement.value;window.copyInsideModal=$('mediaDialog').contains(document.activeElement);return true;};
              $('mediaCopyPrompt').click();""")
            wait("window.copyInsideModal===true")
            assert page.js("copiedPrompt===" + json.dumps(full_prompt))
            page.js("navigator.clipboard.writeText=savedWrite;document.execCommand=savedExec")
            screenshot("media-image-preview")
            page.js("$('mediaPreviewNext').click()")
            wait("$('mediaPreviewTitle').textContent==='scene.svg' && $('mediaPlayer').querySelector('img')?.naturalWidth===720")
            assert page.js("_mediaZoom.scale===1 && $('mediaPromptMissing').hidden===false && $('mediaCopyPrompt').disabled && $('mediaApiPromptDetails').hidden")
            page.send('Input.dispatchKeyEvent', {'type':'keyDown','key':'ArrowLeft','code':'ArrowLeft','windowsVirtualKeyCode':37})
            wait("$('mediaPreviewTitle').textContent==='character.svg'")
            page.send('Input.dispatchKeyEvent', {'type':'keyDown','key':'Escape','code':'Escape','windowsVirtualKeyCode':27})
            page.send('Input.dispatchKeyEvent', {'type':'keyUp','key':'Escape','code':'Escape','windowsVirtualKeyCode':27})
            wait("!$('mediaDialog').open && !$('mediaPlayer').children.length")
            page.js("document.querySelector('#mediaGrid .tile-check').click()")
            assert page.js("!$('mediaDialog').open && _selectedMedia.size===1"), 'Selection must not open preview'
            page.js("document.querySelector('#mediaGrid a[download]').addEventListener('click',e=>e.preventDefault(),{once:true});document.querySelector('#mediaGrid a[download]').click()")
            assert page.js("!$('mediaDialog').open"), 'Download must not open preview'
            page.js("_allMedia[0].url='/fixture/missing.png';openMediaPreview('character.svg')")
            wait("$('mediaPreviewInfo').textContent.includes('图片加载失败')")
            page.js("closeMediaPreview();_allMedia[0].url='/fixture/character.svg'")
            page.js("document.querySelector('#mediaGrid [data-play-video]').click()")
            wait("$('mediaDialog').open && !!$('mediaPlayer').querySelector('video')")
            assert page.js("$('mediaPlayer').querySelector('video').getAttribute('src')==='/fixture/shot.mp4'") is True
            assert page.js("$('mediaZoomControls').hidden && !zoomAt(-120)")
            page.js("closeMediaPreview()")
            assert page.js("!$('mediaDialog').open && !$('mediaPlayer').children.length")
            page.js("""_allMedia[0].name="actor's \\\"frame\\\".svg";renderMedia();
              document.querySelector('#mediaGrid .tile-check').click();
              document.querySelector('#mediaGrid [data-preview-media]').click();""")
            wait("$('mediaDialog').open && $('mediaPreviewTitle').textContent===_allMedia[0].name")
            assert page.js("_selectedMedia.has(_allMedia[0].name)")
            page.js("""closeMediaPreview();window.savedConfirm=window.confirm;
              window.confirm=message=>{window.lastConfirmation=message;return false;};
              document.querySelector('#mediaGrid [data-delete-media]').click();
              window.confirm=savedConfirm;""")
            assert page.js("lastConfirmation.includes(_allMedia[0].name) && !$('mediaDialog').open")
            page.js("_selectedMedia.clear();_allMedia[0].name='character.svg';renderMedia()")
            page.js("goTab('tasks')")
            wait("!!document.querySelector('#taskBody [data-task-prompt]')")
            page.js("document.querySelector('#taskBody button[data-task-prompt]').click()")
            wait("$('mediaDialog').open && $('mediaPreviewPrompt').textContent.endsWith('提示词末尾标记')")
            assert page.js("$('mediaPreviewPrev').disabled && $('mediaPreviewNext').disabled")
            page.js("closeMediaPreview();goTab('play');$('playImageTab').click()")
            # Completed workbench results bind the prompt captured at submission.
            page.js("""$('imgRes').className='result show';$('imgEmpty').hidden=true;
              $('imgRes').innerHTML='<button type="button" data-generated-preview>View result</button>';
              bindGenerationPreview($('imgRes'),allTasks[0],'ignored fallback','image','/fixture/character.svg',2048);
              $('imgPrompt').value='different draft';$('imgRes').querySelector('button').click();""")
            assert page.js("$('mediaDialog').open"), str(page.js("JSON.stringify({handler:String($('imgRes').onclick),tail:$('mediaPreviewPrompt').textContent.slice(-50),errors:uiErrors})"))
            wait("$('mediaDialog').open && $('mediaPreviewPrompt').textContent.endsWith('提示词末尾标记')")
            page.js("closeMediaPreview()")
            page.js("goTab('play');$('playVideoTab').click()")
            page.send("Emulation.setDeviceMetricsOverride", {"width": 375, "height": 900, "deviceScaleFactor": 1, "mobile": False})
            page.js("goTab('pool')")
            time.sleep(.2)
            assert page.js("document.documentElement.scrollWidth<=innerWidth"), "Mobile pool overflows"
            screenshot("accounts-mobile")
            page.js("goTab('play')")
            assert page.js("document.documentElement.scrollWidth<=innerWidth"), "Mobile workbench overflows"
            assert page.js("getComputedStyle(document.querySelector('.composer-settings')).position==='static'")
            page.js("goTab('media');openMediaPreview('character.svg');setTheme('dark')")
            wait("$('mediaPlayer').querySelector('img')?.naturalWidth===720")
            assert page.js("document.documentElement.scrollWidth<=innerWidth && $('mediaDialog').getBoundingClientRect().width<=innerWidth"), 'Mobile preview overflows'
            screenshot('media-preview-mobile-dark')
            page.js("closeMediaPreview();setTheme('light');goTab('play')")
            page.js("setVideoMode('extend')")
            assert page.js("!$('vidSourceField').hidden && document.querySelector('[data-video-mode=extend]').getAttribute('aria-pressed')==='true'")
            from engine import MuseEngine
            from html_markdown import html_to_markdown
            fixture = '<h2>Markdown 保真</h2><ul><li>第一项</li><li>第二项</li></ul><pre><code class="language-python">def f():\n    return 1</code></pre>'
            page.js("var e=document.createElement('div');e.id='markdownFixture';e.className='hatch-chat-groupable-bubble hatch-agent-bubble-bg';e.innerHTML="+json.dumps(fixture)+";document.querySelector('main').appendChild(e)")
            state = json.loads(page.js(MuseEngine._POLL_CHAT_JS % -1))
            markdown = html_to_markdown(state['html'])
            assert '## Markdown 保真' in markdown and '- 第一项' in markdown and '```python\ndef f():\n    return 1\n```' in markdown
            placeholder = ('<div data-hatch-loading-state="chat_message"><div role="status" aria-busy="true">'
                           '<div aria-hidden="true" class="invisible whitespace-pre-line">'
                           'python\ndef add(a, b):\n    return a + b\n</div></div></div>')
            page.js("document.getElementById('markdownFixture').innerHTML=" + json.dumps(placeholder))
            state = json.loads(page.js(MuseEngine._POLL_CHAT_JS % 0))
            assert state['stop'] and html_to_markdown(state['html']) == '', 'Lazy Markdown must remain pending even without a Stop button'
            page.js("document.getElementById('markdownFixture').innerHTML='<div data-hatch-markdown-streaming=\"true\"><p>还在生成</p></div>'")
            state = json.loads(page.js(MuseEngine._POLL_CHAT_JS % 0))
            assert state['stop'], 'Active Markdown rendering must keep the stream open'
            page.js("document.querySelector('#markdownFixture [data-hatch-markdown-streaming]').setAttribute('data-hatch-markdown-streaming','false')")
            state = json.loads(page.js(MuseEngine._POLL_CHAT_JS % 0))
            assert not state['stop'] and html_to_markdown(state['html']) == '还在生成'
            page.js("document.getElementById('markdownFixture').remove()")
            assert page.js("JSON.stringify(window.uiErrors)") == "[]"
            print("PASS: themes, pool views, file picker/drop uploads, deduplication/limits, image/video preview, keyboard navigation, selection isolation and mobile layout")
        finally:
            if page:
                try: page.close()
                except Exception: pass
            proc.terminate()
            try: proc.wait(timeout=10)
            except subprocess.TimeoutExpired: proc.kill(); proc.wait(timeout=5)
    server.shutdown()
    server.server_close()


if __name__ == "__main__": main()
