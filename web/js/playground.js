/* ================= 在线测试 ================= */
const lastMediaThreads = new Map();
const playReferences = {img: [], vid: []};
function setPlayMode(mode){
  mode = mode === 'image' ? 'image' : 'video';
  $('imageComposer').hidden = mode !== 'image';
  $('videoComposer').hidden = mode !== 'video';
  $('playImageTab').setAttribute('aria-selected', String(mode === 'image'));
  $('playVideoTab').setAttribute('aria-selected', String(mode === 'video'));
  try { localStorage.setItem('muse2api_play_mode', mode); } catch (e) {}
}
function syncVideoControls(){
  const mode = $('vidMode')?.value || 'text';
  const hasRefs = playReferences.vid.length || playReferenceUrls('vid').length || $('vidSourceTask')?.value.trim();
  if ($('vidReferenceArea')) $('vidReferenceArea').hidden = mode === 'text' && !hasRefs;
  if ($('vidSourceField')) $('vidSourceField').hidden = !['edit','extend'].includes(mode) && !$('vidSourceTask')?.value.trim();
  if (typeof document !== 'undefined') document.querySelectorAll('[data-video-mode]').forEach(button => button.setAttribute('aria-pressed', String(button.dataset.videoMode === mode)));
}
function setVideoMode(mode){ $('vidMode').value = mode; syncVideoControls(); }
function playReferenceUrls(kind){
  return ($(kind + 'RefUrls')?.value || '').split(/\r?\n/).map(s => s.trim()).filter(Boolean);
}
function validatePlayReferences(kind){
  const files = playReferences[kind];
  if (files.length + playReferenceUrls(kind).length > 10) throw new Error('参考素材最多 10 个');
  if (files.some(ref => ref.file.size > 40 * 1024 * 1024)) throw new Error('单个参考素材不能超过 40 MiB');
  if (files.reduce((sum, ref) => sum + ref.file.size, 0) > 100 * 1024 * 1024) throw new Error('参考素材总大小不能超过 100 MiB');
}
function playFileType(file){
  const type = (file.type || '').split('/')[0];
  if (['image','video','audio'].includes(type)) return type;
  if (file.type && file.type !== 'application/octet-stream') return '';
  const ext = file.name.split('.').pop().toLowerCase();
  if (['png','jpg','jpeg','webp','gif','bmp','avif','heic','heif'].includes(ext)) return 'image';
  if (['mp4','webm','mov','m4v','avi','mkv'].includes(ext)) return 'video';
  if (['mp3','wav','m4a','aac','ogg','flac'].includes(ext)) return 'audio';
  return '';
}
function addPlayFiles(kind, files){
  files = Array.from(files || []);
  if (!files.length) return toast('请拖入本地文件，不支持文件夹', 'warn');
  if (files.some(file => !playFileType(file) || (kind === 'img' && playFileType(file) !== 'image'))) {
    return toast(kind === 'img' ? '参考图片仅支持图片文件' : '参考素材仅支持图片、视频或音频文件', 'warn');
  }
  const added = [];
  for (const file of files) {
    if (playReferences[kind].some(ref => ref.file.name === file.name && ref.file.size === file.size && ref.file.lastModified === file.lastModified)) continue;
    const ref = {file, preview: playFileType(file) === 'image' ? URL.createObjectURL(file) : ''};
    playReferences[kind].push(ref); added.push(ref);
  }
  try { validatePlayReferences(kind); }
  catch (e) {
    for (const ref of added) { if (ref.preview) URL.revokeObjectURL(ref.preview); playReferences[kind].splice(playReferences[kind].indexOf(ref), 1); }
    toast(e.message, 'warn');
  }
  renderPlayReferences(kind);
}
function addPlayReferences(kind, input){
  if (input.files?.length) addPlayFiles(kind, input.files);
  input.value = '';
}
function initReferenceDropZones(){
  const isFileDrag = e => Array.from(e.dataTransfer?.types || []).includes('Files');
  // Dropping outside the target must not navigate away from an active generation.
  for (const event of ['dragover','drop']) document.addEventListener(event, e => {
    if (isFileDrag(e)) e.preventDefault();
  });
  document.querySelectorAll('[data-ref-drop]').forEach(zone => {
    let depth = 0;
    zone.addEventListener('dragenter', e => {
      if (!isFileDrag(e)) return;
      e.preventDefault(); depth++; zone.classList.add('is-dragging');
    });
    zone.addEventListener('dragover', e => {
      if (!isFileDrag(e)) return;
      e.preventDefault(); e.dataTransfer.dropEffect = 'copy';
    });
    zone.addEventListener('dragleave', () => {
      if (--depth <= 0) { depth = 0; zone.classList.remove('is-dragging'); }
    });
    zone.addEventListener('drop', e => {
      if (!isFileDrag(e)) return;
      e.preventDefault(); e.stopPropagation(); depth = 0; zone.classList.remove('is-dragging');
      addPlayFiles(zone.dataset.refDrop, e.dataTransfer.files);
    });
  });
}
function removePlayReference(kind, index){
  const ref = playReferences[kind].splice(index, 1)[0];
  if (ref?.preview) URL.revokeObjectURL(ref.preview);
  renderPlayReferences(kind);
}
function clearPlayReferences(kind){
  for (const ref of playReferences[kind]) if (ref.preview) URL.revokeObjectURL(ref.preview);
  playReferences[kind] = [];
  if ($(kind + 'RefUrls')) $(kind + 'RefUrls').value = '';
  if (kind === 'vid' && $('vidSourceTask')) $('vidSourceTask').value = '';
  renderPlayReferences(kind);
}
function renderPlayReferences(kind){
  const counts = {image:0, video:0, audio:0, file:0};
  $(kind + 'RefList').innerHTML = playReferences[kind].map((ref, index) => {
    const type = playFileType(ref.file);
    const tag = {image:'Image',video:'Video',audio:'Audio'}[type] || 'File';
    const key = Object.hasOwn(counts, type) ? type : 'file';
    return `<div class="reference-item">${ref.preview ? `<img src="${esc(ref.preview)}" alt="">` : ''}<div class="ref-info"><b>@${tag}${++counts[key]}</b><small title="${esc(ref.file.name)}">${esc(ref.file.name)} · ${fmtBytes(ref.file.size)}</small></div><button type="button" aria-label="移除素材" onclick="removePlayReference('${kind}',${index})">×</button></div>`;
  }).join('') + playReferenceUrls(kind).map((url, index) => `<div class="reference-item"><div class="ref-info"><b>URL ${index+1}</b><small>类型在提交后识别</small></div></div>`).join('');
  if (kind === 'vid') syncVideoControls();
}
function fileDataUrl(file){
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = () => reject(new Error('读取参考素材失败'));
    reader.readAsDataURL(file);
  });
}
async function imageReferenceOptions(){
  validatePlayReferences('img');
  const images = [];
  const files = [...playReferences.img], urls = playReferenceUrls('img');
  for (const ref of files) images.push(await fileDataUrl(ref.file));
  images.push(...urls);
  return images.length ? {images} : {};
}
function videoRequestBody(payload){
  validatePlayReferences('vid');
  const urls = playReferenceUrls('vid');
  const refs = playReferences.vid;
  const mode = $('vidMode')?.value || 'text';
  const sourceId = ($('vidSourceTask')?.value || '').trim();
  const hasRefs = refs.length + urls.length > 0 || !!sourceId;
  if (mode === 'text' && hasRefs) throw new Error('已添加素材，请选择多素材生视频、编辑或续拍');
  if (mode !== 'text' && !hasRefs) throw new Error('请先添加参考素材');
  if (sourceId && !['edit','extend'].includes(mode)) throw new Error('参考视频任务 ID 仅用于编辑或续拍');
  if (sourceId && refs.length + urls.length >= 10) throw new Error('参考素材最多 10 个（包含参考视频任务）');
  if (['edit','extend'].includes(mode)) payload.video_mode = mode;
  const path = sourceId ? (mode === 'extend' ? '/v1/videos/extensions' : '/v1/videos/edits') : '/v1/videos';
  if (sourceId) payload.video = {id:sourceId};
  const preview = {...payload, ...(hasRefs ? {images: [...refs.map(ref => `[上传文件] ${ref.file.name}`), ...urls.map(url => url.startsWith('data:') ? '[Data URL 素材]' : url)]} : {})};
  if ($('vidRequestPreview')) $('vidRequestPreview').textContent = JSON.stringify(preview, null, 2);
  if (!refs.length) return {path, body: JSON.stringify({...payload, ...(urls.length ? {images:urls} : {})})};
  const form = new FormData();
  for (const [key, value] of Object.entries(payload)) form.append(key, typeof value === 'object' ? JSON.stringify(value) : String(value));
  for (const ref of refs) form.append('images', ref.file, ref.file.name);
  for (const url of urls) form.append('images', url);
  return {path, body:form};
}
function applyShotTemplate(kind){
  if (kind === 'character') {
    $('imgPrompt').value = '短剧角色定妆：一位年轻女性侦探，黑色风衣，短发，冷静坚定。生成同一人物的正面、侧面和半身参考，服装、面部特征和发型一致，纯净背景，无文字。';
    $('imgSize').value = '3:4';
    return;
  }
  const templates = {
    dialogue: ['image', '0–3秒：@Image1 的角色在咖啡馆窗边坐下，中景。\n3–7秒：切到 @Image2 的角色近景，轻声说：“你终于来了。”\n7–10秒：两人对视，镜头缓慢后拉。\n角色面部、服装和发型与参考图一致，动作自然，中文对白，无字幕、无水印。'],
    action: ['image', '0–3秒：@Image1 的角色进入 @Image2 的场景，镜头跟随。\n3–6秒：角色停下，注意到桌上的信封。\n6–10秒：手部特写拿起信封，切回角色表情。\n保持角色和场景一致，动作连贯，无字幕、无水印。'],
    edit: ['edit', '编辑 @Video1，不要续拍。保留原视频的角色、动作节奏和镜头运动，将场景改为雨夜，增加路灯反光和自然雨声。无字幕、无水印。'],
    extend: ['extend', '从 @Video1 的最后一帧无缝接续，保持人物、服装、场景、光线和声音一致。角色缓慢转身并走向门口，镜头跟随，不重复已有镜头。无字幕、无水印。']
  };
  const template = templates[kind];
  if (!template) return;
  setVideoMode(template[0]); $('vidPrompt').value = template[1];
  $('vidDur').value = '10'; $('vidSize').value = '9:16';
}
async function mediaThreadStoreKey(scope){
  // Keep API keys out of persisted storage names; origin already isolates servers.
  if (!globalThis.crypto?.subtle) return null;
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(scope));
  return 'muse2api_last_media_task_' + Array.from(new Uint8Array(digest), n => n.toString(16).padStart(2, '0')).join('');
}
async function mediaThreadOptions(selectId, scope){
  if ($(selectId).value !== 'continue') return {};
  let last = lastMediaThreads.get(scope);
  try {
    const key = await mediaThreadStoreKey(scope);
    if (!last && key) last = JSON.parse(localStorage.getItem(key) || 'null');
  } catch (e) {}
  return last?.id ? {previous_task_id: last.id} : {};
}
async function rememberMediaThread(task, scope){
  if (!task.id) return;
  const last = {id: task.id};
  lastMediaThreads.set(scope, last);
  try {
    const key = await mediaThreadStoreKey(scope);
    if (key) localStorage.setItem(key, JSON.stringify(last));
  } catch (e) {}
}
function mediaThreadLink(task){
  if (!/^[A-Za-z0-9_-]{1,256}$/.test(task.thread_id || '') || task.thread_id === 'new') return '';
  return `<p><a href="https://muse.ai/thread/${encodeURIComponent(task.thread_id)}" target="_blank" rel="noopener noreferrer">打开生成所在旁聊</a></p>`;
}
async function pollMediaTask(path, task, box, t0, scope){
  const taskId = task.id;
  if (typeof taskId !== 'string' || !taskId) throw new Error('服务没有返回有效任务编号，请查看任务记录');
  function checkScope(){
    if (KEY !== scope) {
      const error = new Error('登录信息已变更，请在任务记录查看结果，勿重复提交');
      error.monitorOnly = true;
      throw error;
    }
  }
  checkScope();
  const queueBudget = Number(task.queue_timeout), executionBudget = Number(task.generation_timeout);
  const hasBudget = task.queue_timeout != null && Number.isFinite(queueBudget) && queueBudget >= 0 && Number.isFinite(executionBudget) && executionBudget > 0;
  const deadline = hasBudget ? (queueBudget === 0 ? Infinity : t0 + (queueBudget + executionBudget + 300) * 1000) : Date.now() + 30 * 60 * 1000;
  let failures = 0;
  while (!['completed', 'succeeded'].includes(task.status)) {
    if (task.status === 'failed') throw new Error(task.error?.message || task.error || '生成失败');
    if (Date.now() >= deadline) {
      const error = new Error('监测时间已到，请在任务记录查看结果，勿重复提交');
      error.monitorOnly = true;
      throw error;
    }
    const pending = ['processing','in_progress','running'].includes(task.status);
    const english = typeof LANG !== 'undefined' && LANG === 'en';
    const statusLabel = english ? (pending ? 'Generating; waiting for media' : 'Queued') : (pending ? '正在生成，等待媒体文件' : '排队等待');
    const elapsed = Math.floor((Date.now()-t0)/1000);
    box.textContent = english ? `Task ${task.id} · ${statusLabel} · ${elapsed}s. This may take several minutes. Polling continues; do not submit again.`
      : `任务 ${task.id} · ${statusLabel} · 已等待 ${elapsed} 秒。生成可能需要数分钟，页面会继续查询，无需再次提交。`;
    await new Promise(resolve => setTimeout(resolve, 3000));
    try {
      checkScope();
      const next = await api(path + encodeURIComponent(taskId));
      checkScope();
      if (next.id !== taskId) {
        const error = new Error('服务返回了其他任务的结果，请在任务记录核对；本次监测已停止');
        error.monitorOnly = true;
        throw error;
      }
      task = next;
      failures = 0;
    } catch (e) {
      if (e.monitorOnly) throw e;
      if (KEY !== scope || ++failures >= 6) {
        const error = new Error(KEY !== scope ? e.message : '状态查询暂时失败，请在任务记录查看结果，勿重复提交');
        error.monitorOnly = true;
        throw error;
      }
    }
  }
  return task;
}
function submittedMediaInfo(task, prompt){
  const excerpt = prompt.length > 120 ? prompt.slice(0,120) + '…' : prompt;
  return `<p class="hint">本次提交：${esc(excerpt)}</p><p class="mono hint">任务 ${esc(task.id)}</p>`;
}
function bindGenerationPreview(box, task, prompt, kind, url, bytes){
  const media = {...task, prompt:task.prompt || prompt, kind, url, bytes,
    name:task.result?.filename || task.id || (kind === 'video' ? '生成的视频' : '生成的图片'), task_id:task.id};
  box.onclick = e => {
    if (e.target.closest('[data-generated-preview]')) openMediaPreview(media.name,media);
  };
}

async function runImage(){
  const btn = $('imgBtn'), box = $('imgRes');
  if (btn.disabled) return;
  const prompt = $('imgPrompt').value.trim();
  if (!prompt) return toast('请输入提示词', 'warn');
  const scope = KEY, t0 = Date.now(), size = $('imgSize').value;
  btn.disabled = true; btn.innerHTML = '<span class="spin"></span>生成中…';
  box.className = 'result show';
  box.onclick = null;
  if ($('imgEmpty')) $('imgEmpty').hidden = true;
  box.innerHTML = '<span class="spin"></span>正在提交图片任务，生成期间会持续查询状态…';
  try{
    const [options, references] = await Promise.all([mediaThreadOptions('imgThread', scope), imageReferenceOptions()]);
    if (KEY !== scope) throw new Error('登录信息已变更，请重新提交');
    let r = await api('/v1/images/tasks', {method:'POST',
      body: JSON.stringify({prompt, size, ...options, ...references})});
    r = await pollMediaTask('/v1/images/tasks/', r, box, t0, scope);
    const it = r.data?.[0];
    if (!it?.url) throw new Error('任务已结束但没有返回图片地址，请查看任务记录');
    if (typeof r.prompt === 'string' && r.prompt !== prompt) throw new Error('任务中的提示词与本次提交不一致，请在任务记录核对');
    await rememberMediaThread(r, scope);
    if (KEY !== scope) throw new Error('登录信息已变更，请在任务记录查看结果');
    box.innerHTML = `<b style="color:var(--ok)">✓ 生成成功</b>
      <span class="mono" style="color:var(--muted);margin-left:10px">${((Date.now()-t0)/1000).toFixed(1)}s · ${fmtBytes(it.bytes)}</span>
      ${submittedMediaInfo(r,prompt)}${mediaThreadLink(r)}<button type="button" class="result-media-preview" data-generated-preview title="预览图片与完整提示词"><img src="${esc(it.url)}" alt="生成的图片，点击预览与查看提示词"></button>
      <button type="button" class="ghost mini" data-generated-preview>查看完整提示词</button>
      <details class="api-preview"><summary>查看响应数据</summary><pre class="out">${esc(JSON.stringify(r, null, 2))}</pre></details>`;
    bindGenerationPreview(box,r,prompt,'image',it.url,it.bytes);
    loadMedia(); loadTasks();
  }catch(e){
    box.innerHTML = `<b style="color:var(--bad)">${e.monitorOnly ? '状态查询中断' : '✗ 生成失败'}</b><pre class="out">${esc(e.message)}</pre>`;
  }finally{ btn.disabled = false; btn.textContent = '开始生成图片'; }
}
async function runVideo(){
  const btn = $('vidBtn'), box = $('vidRes');
  if (btn.disabled) return;
  const prompt = $('vidPrompt').value.trim();
  if (!prompt) return toast('请输入提示词', 'warn');
  const scope = KEY, t0 = Date.now();
  btn.disabled = true; btn.innerHTML = '<span class="spin"></span>生成中…';
  box.className = 'result show';
  box.onclick = null;
  if ($('vidEmpty')) $('vidEmpty').hidden = true;
  box.innerHTML = '<span class="spin"></span>正在创建视频任务…';
  try{
    const seconds = Number($('vidDur').value);
    if (!Number.isInteger(seconds) || seconds < 4 || seconds > 30) throw new Error('视频时长需为 4–30 秒的整数');
    const request = videoRequestBody({prompt, seconds:String(seconds), size: $('vidSize').value});
    const options = await mediaThreadOptions('vidThread', scope);
    if (KEY !== scope) throw new Error('登录信息已变更，请重新提交');
    if (request.body instanceof FormData) {
      for (const [key,value] of Object.entries(options)) request.body.append(key,String(value));
    } else request.body = JSON.stringify({...JSON.parse(request.body),...options});
    if ($('vidRequestPreview')) {
      const preview = JSON.parse($('vidRequestPreview').textContent);
      $('vidRequestPreview').textContent = JSON.stringify({...preview,...options},null,2);
    }
    let task = await api(request.path, {method:'POST', body:request.body});
    task = await pollMediaTask('/v1/videos/', task, box, t0, scope);
    const vurl = task.result?.url || task.url || '';
    const vbytes = task.result?.bytes || 0;
    if (!vurl) throw new Error('任务已结束但没有返回视频地址，请查看任务记录');
    if (typeof task.prompt === 'string' && task.prompt !== prompt) throw new Error('任务中的提示词与本次提交不一致，请在任务记录核对');
    await rememberMediaThread(task, scope);
    if (KEY !== scope) throw new Error('登录信息已变更，请在任务记录查看结果');
    box.innerHTML = `<b style="color:var(--ok)">✓ 生成成功</b>
      <span class="mono" style="color:var(--muted);margin-left:10px">${((Date.now()-t0)/1000).toFixed(1)}s · ${fmtBytes(vbytes)}</span>
      ${submittedMediaInfo(task,prompt)}${mediaThreadLink(task)}<video src="${esc(vurl)}" controls playsinline></video>
      <button type="button" class="ghost mini" data-generated-preview>预览视频与完整提示词</button>
      <details class="api-preview"><summary>查看响应数据</summary><pre class="out">${esc(JSON.stringify(task, null, 2))}</pre></details>`;
    bindGenerationPreview(box,task,prompt,'video',vurl,vbytes);
    loadMedia(); loadTasks();
  }catch(e){
    box.innerHTML = `<b style="color:var(--bad)">${e.monitorOnly ? '状态查询中断' : '✗ 生成失败'}</b><pre class="out">${esc(e.message)}</pre>`;
  }finally{ btn.disabled = false; btn.textContent = '开始生成视频'; }
}
if ($('playVideoTab')) {
  let mode = 'video';
  try { mode = localStorage.getItem('muse2api_play_mode') || mode; } catch (e) {}
  setPlayMode(mode);
  syncVideoControls();
}
if (typeof document !== 'undefined') initReferenceDropZones();
