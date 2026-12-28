/* ================= 媒体库 ================= */
let _allMedia = [];
let _selectedMedia = new Set();
let _mediaKind = '';
let _mediaPage = 1;
let _mediaPageSize = 24;
let _previewMediaName = '';
let _previewStandalone = false;
const _mediaZoom = {image:null, scale:1, x:0, y:0, width:0, height:0, drag:null};

function applyMediaZoom(){
  const z = _mediaZoom, stage = $('mediaPlayer');
  if (!z.image || !z.width) return;
  const width = z.width*z.scale, height = z.height*z.scale;
  z.x = width <= stage.clientWidth ? (stage.clientWidth-width)/2 : Math.min(0,Math.max(stage.clientWidth-width,z.x));
  z.y = height <= stage.clientHeight ? (stage.clientHeight-height)/2 : Math.min(0,Math.max(stage.clientHeight-height,z.y));
  z.image.style.transform = `translate(${z.x}px,${z.y}px) scale(${z.scale})`;
  $('mediaZoomLevel').textContent = `${Math.round(z.scale*100)}%`;
}

function fitMediaPreview(){
  const z = _mediaZoom, stage = $('mediaPlayer');
  if (!z.image?.naturalWidth || !stage.clientWidth || !stage.clientHeight) return;
  const fit = Math.min(stage.clientWidth/z.image.naturalWidth,stage.clientHeight/z.image.naturalHeight);
  z.width = z.image.naturalWidth*fit; z.height = z.image.naturalHeight*fit;
  z.image.style.width = `${z.width}px`; z.image.style.height = `${z.height}px`;
  z.scale = 1; z.x = 0; z.y = 0;
  applyMediaZoom();
}

function zoomMediaAt(scale, x, y){
  const z = _mediaZoom;
  if (!z.image?.naturalWidth || !z.width || !Number.isFinite(scale)) return;
  const next = Math.max(.25,Math.min(8,scale)), factor = next/z.scale;
  z.x = x-(x-z.x)*factor; z.y = y-(y-z.y)*factor; z.scale = next;
  applyMediaZoom();
}

function zoomMediaBy(factor){
  const stage = $('mediaPlayer');
  zoomMediaAt(_mediaZoom.scale*factor,stage.clientWidth/2,stage.clientHeight/2);
}

$('mediaPlayer').addEventListener('wheel', e => {
  if (!_mediaZoom.image?.naturalWidth) return;
  e.preventDefault();
  const stage = $('mediaPlayer'), rect = stage.getBoundingClientRect();
  const unit = e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? stage.clientHeight : 1;
  const delta = Math.max(-200,Math.min(200,e.deltaY*unit));
  zoomMediaAt(_mediaZoom.scale*Math.exp(-delta*.002),e.clientX-rect.left,e.clientY-rect.top);
}, {passive:false});
$('mediaPlayer').addEventListener('dblclick', fitMediaPreview);
$('mediaPlayer').addEventListener('pointerdown', e => {
  if (!_mediaZoom.image?.naturalWidth || !e.isPrimary || e.button !== 0) return;
  e.preventDefault();
  _mediaZoom.drag = {id:e.pointerId,x:e.clientX,y:e.clientY};
  $('mediaPlayer').setPointerCapture(e.pointerId);
  $('mediaPlayer').classList.add('is-dragging');
});
$('mediaPlayer').addEventListener('pointermove', e => {
  const z = _mediaZoom, drag = z.drag;
  if (!drag || drag.id !== e.pointerId) return;
  z.x += e.clientX-drag.x; z.y += e.clientY-drag.y;
  drag.x = e.clientX; drag.y = e.clientY;
  applyMediaZoom();
});
function endMediaDrag(){
  const stage = $('mediaPlayer'), drag = _mediaZoom.drag;
  _mediaZoom.drag = null;
  stage.classList.remove('is-dragging');
  if (drag && stage.hasPointerCapture(drag.id)) stage.releasePointerCapture(drag.id);
}
for (const type of ['pointerup','pointercancel','lostpointercapture']) $('mediaPlayer').addEventListener(type,endMediaDrag);
new ResizeObserver(fitMediaPreview).observe($('mediaPlayer'));

function showMediaPrompt(media){
  const prompt = typeof media.prompt === 'string' ? media.prompt : '';
  const actual = typeof media.api_prompt === 'string' ? media.api_prompt : '';
  $('mediaPreviewPrompt').textContent = prompt;
  $('mediaPreviewPrompt').hidden = !prompt;
  $('mediaCopyPrompt').disabled = !prompt;
  $('mediaPromptMissing').hidden = !!prompt;
  $('mediaPreviewApiPrompt').textContent = actual;
  $('mediaApiPromptDetails').hidden = !actual || actual === prompt;
  $('mediaApiPromptDetails').open = false;
  $('mediaPreviewParams').textContent = [media.model,media.size,
    media.seconds ? `${media.seconds}s` : '',media.created_at ? fmtTime(media.created_at) : '',media.task_id].filter(Boolean).join(' · ');
}

function releaseMediaPlayer(){
  endMediaDrag();
  Object.assign(_mediaZoom,{image:null,scale:1,x:0,y:0,width:0,height:0});
  $('mediaPlayer').classList.remove('is-image');
  $('mediaZoomControls').hidden = true;
  const image = $('mediaPlayer').querySelector('img');
  if (image) { image.onload = image.onerror = null; image.removeAttribute('src'); }
  const video = $('mediaPlayer').querySelector('video');
  if (video){
    video.pause();
    video.removeAttribute('src');
    video.load();
  }
  $('mediaPlayer').replaceChildren();
}

function closeMediaPreview(){
  releaseMediaPlayer();
  _previewMediaName = '';
  _previewStandalone = false;
  if ($('mediaDialog').open) $('mediaDialog').close();
}

$('mediaDialog').addEventListener('close', () => {
  // A queued close event can arrive after another preview has already opened.
  if (!$('mediaDialog').open) { releaseMediaPlayer(); _previewMediaName = ''; }
});
$('mediaDialog').addEventListener('click', e => {
  if (e.target === $('mediaDialog')) closeMediaPreview();
});
$('mediaDialog').addEventListener('keydown', e => {
  if (e.target.closest('video,input,textarea,select,[contenteditable="true"],.media-prompt-panel')) return;
  if (e.key === '+' || e.key === '=' || e.key === '-') {
    if (_mediaZoom.image) { e.preventDefault(); zoomMediaBy(e.key === '-' ? 1/1.25 : 1.25); }
    return;
  }
  if (e.key === '0') { e.preventDefault(); fitMediaPreview(); return; }
  if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
    e.preventDefault(); stepMediaPreview(e.key === 'ArrowLeft' ? -1 : 1);
  }
});

function stepMediaPreview(step){
  if (_previewStandalone) return;
  const list = getFilteredMedia();
  const index = list.findIndex(m => m.name === _previewMediaName);
  if (list[index + step]) openMediaPreview(list[index + step].name);
}

function openMediaPreview(name, standalone=null){
  const media = standalone || _allMedia.find(m => m.name === name);
  if (!media) return;
  releaseMediaPlayer();
  _previewMediaName = name;
  _previewStandalone = !!standalone;
  showMediaPrompt(media);
  $('mediaPreviewTitle').textContent = name;
  const list = standalone ? [media] : getFilteredMedia(), index = standalone ? 0 : list.findIndex(m => m.name === name);
  $('mediaPreviewPrev').disabled = index <= 0;
  $('mediaPreviewNext').disabled = index < 0 || index >= list.length - 1;
  $('mediaPreviewDownload').hidden = !media.url;
  if (media.url) $('mediaPreviewDownload').href = media.url;
  else $('mediaPreviewDownload').removeAttribute('href');
  $('mediaPreviewDownload').download = name;
  $('mediaPreviewInfo').textContent = fmtBytes(media.bytes);
  if (!$('mediaDialog').open) $('mediaDialog').showModal();
  if (!media.url) {
    $('mediaPlayer').textContent = LANG === 'en' ? 'This task has no generated media yet.' : '该任务暂时没有生成媒体';
    return;
  }
  if (media.kind !== 'video') {
    const image = document.createElement('img');
    image.className = 'preview-image'; image.alt = name;
    image.draggable = false;
    _mediaZoom.image = image;
    $('mediaPlayer').classList.add('is-image');
    $('mediaZoomControls').hidden = false;
    $('mediaZoomLevel').textContent = '100%';
    image.onload = () => { fitMediaPreview(); $('mediaPreviewInfo').textContent = `${image.naturalWidth} × ${image.naturalHeight} · ${fmtBytes(media.bytes)}`; };
    image.onerror = () => { $('mediaPreviewInfo').textContent = LANG === 'en' ? 'Image unavailable. Try downloading the original.' : '图片加载失败，请尝试下载原图'; };
    image.src = media.url;
    $('mediaPlayer').appendChild(image);
    return;
  }
  const video = document.createElement('video');
  video.controls = true;
  video.playsInline = true;
  video.preload = 'none';
  // The original video URL is assigned only after an explicit click.
  video.src = media.url;
  $('mediaPlayer').appendChild(video);
  video.play().catch(() => {}); // Controls remain available if autoplay is blocked.
}

$('mediaGrid').addEventListener('click', e => {
  const remove = e.target.closest('[data-delete-media]');
  if (remove) { delSingleMedia(remove.closest('.tile').dataset.name); return; }
  const trigger = e.target.closest('[data-preview-media],[data-play-video]');
  if (!trigger || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
  e.preventDefault();
  openMediaPreview(trigger.closest('.tile').dataset.name);
});

$('mediaGrid').addEventListener('change', e => {
  if (e.target.matches('[data-select-media]')) toggleMediaSelect(e.target.closest('.tile').dataset.name);
});

function getFilteredMedia(){
  if (!_mediaKind) return _allMedia;
  return _allMedia.filter(m => m.kind === _mediaKind);
}

function updateMediaSelectionUI(){
  const count = _selectedMedia.size;
  const list = getFilteredMedia();
  const allSelected = list.length > 0 && list.every(m => _selectedMedia.has(m.name));
  const btnSelAll = $('btnSelectAllMedia');
  const btnDel = $('btnDelSelectedMedia');
  const countEl = $('selMediaCount');

  if (countEl) countEl.textContent = count;
  if (btnDel) {
    btnDel.style.display = count > 0 ? 'inline-flex' : 'none';
    const delTip = LANG === 'en' ? `Delete selected (${count})` : `删除选中 (${count})`;
    btnDel.title = delTip;
    btnDel.setAttribute('aria-label', delTip);
  }
  if (btnSelAll) {
    btnSelAll.classList.toggle('is-active', allSelected);
    const tip = allSelected
      ? (LANG === 'en' ? 'Deselect all' : '取消全选')
      : (LANG === 'en' ? 'Select all' : '全选');
    btnSelAll.title = tip;
    btnSelAll.setAttribute('aria-label', tip);
  }

  document.querySelectorAll('.tile[data-name]').forEach(el => {
    const name = el.getAttribute('data-name');
    const chk = el.querySelector('.tile-check');
    const isSel = _selectedMedia.has(name);
    if (chk) chk.checked = isSel;
    if (isSel) el.classList.add('selected');
    else el.classList.remove('selected');
  });
}

function toggleMediaSelect(name){
  if (_selectedMedia.has(name)) {
    _selectedMedia.delete(name);
  } else {
    _selectedMedia.add(name);
  }
  updateMediaSelectionUI();
}

function toggleSelectAllMedia(){
  const list = getFilteredMedia();
  if (!list.length) return;
  const allSelected = list.every(m => _selectedMedia.has(m.name));
  if (allSelected) {
    list.forEach(m => _selectedMedia.delete(m.name));
  } else {
    list.forEach(m => _selectedMedia.add(m.name));
  }
  updateMediaSelectionUI();
}

function setMediaKind(kind){
  _mediaKind = kind;
  _mediaPage = 1;
  document.querySelectorAll('.media-seg .seg-btn').forEach(b => {
    b.classList.toggle('active', b.dataset.mkind === kind);
  });
  renderMedia();
}

function goMediaPage(p){ _mediaPage = Math.max(1, p); renderMedia(); }
function onMediaPageSizeChange(){
  _mediaPageSize = Number($('mediaPageSize')?.value) || 24;
  _mediaPage = 1;
  renderMedia();
}

function renderMedia(){
  const list = getFilteredMedia();
  const total = list.length;
  const pages = Math.max(1, Math.ceil(total / _mediaPageSize));
  if (_mediaPage > pages) _mediaPage = pages;
  const start = (_mediaPage - 1) * _mediaPageSize;
  const slice = list.slice(start, start + _mediaPageSize);

  if ($('mediaPagerInfo')){
    $('mediaPagerInfo').textContent = _mediaKind
      ? (LANG === 'en' ? `Showing ${total} of ${_allMedia.length} files` : `筛选出 ${total} / ${_allMedia.length} 个文件`)
      : (LANG === 'en' ? `${total} files total` : `共 ${total} 个文件`);
  }

  if ($('mediaPagerBtns')){
    const btns = [];
    btns.push(`<button type="button" class="pg-btn" ${_mediaPage <= 1 ? 'disabled' : ''} onclick="goMediaPage(${_mediaPage - 1})" aria-label="上一页">‹</button>`);
    const winStart = Math.max(1, Math.min(_mediaPage - 2, pages - 4));
    const winEnd = Math.min(pages, winStart + 4);
    if (winStart > 1) btns.push(`<button type="button" class="pg-btn" onclick="goMediaPage(1)">1</button>${winStart > 2 ? '<span class="pg-dots">…</span>' : ''}`);
    for (let p = winStart; p <= winEnd; p++){
      btns.push(`<button type="button" class="pg-btn ${p === _mediaPage ? 'active' : ''}" onclick="goMediaPage(${p})">${p}</button>`);
    }
    if (winEnd < pages) btns.push(`${winEnd < pages - 1 ? '<span class="pg-dots">…</span>' : ''}<button type="button" class="pg-btn" onclick="goMediaPage(${pages})">${pages}</button>`);
    btns.push(`<button type="button" class="pg-btn" ${_mediaPage >= pages ? 'disabled' : ''} onclick="goMediaPage(${_mediaPage + 1})" aria-label="下一页">›</button>`);
    $('mediaPagerBtns').innerHTML = btns.join('');
  }

  if (!_allMedia.length){
    $('mediaGrid').innerHTML = '<div class="empty">还没有生成任何媒体文件</div>';
    updateMediaSelectionUI();
    return;
  }
  if (!slice.length){
    $('mediaGrid').innerHTML = '<div class="empty">该分类下暂无媒体文件</div>';
    updateMediaSelectionUI();
    return;
  }

  $('mediaGrid').innerHTML = slice.map(m => {
    const isSel = _selectedMedia.has(m.name);
    const kindLabel = m.kind === 'video' ? '视频' : '图片';
    const openTip = m.kind === 'video' ? '播放视频' : '预览图片';
    return `
    <div class="tile ${isSel ? 'selected' : ''}" data-name="${esc(m.name)}">
      <label class="check-tag" title="勾选以批量操作" onclick="event.stopPropagation()">
        <input type="checkbox" class="tile-check" ${isSel ? 'checked' : ''} data-select-media>
      </label>
      <span class="tile-kind ${m.kind === 'video' ? 'is-vid' : 'is-img'}">${kindLabel}</span>
      ${m.kind === 'video'
        ? `<button type="button" class="thumb" data-play-video aria-label="播放视频" title="播放视频">
            ${m.thumbnail_url ? `<img src="${esc(m.thumbnail_url)}" loading="lazy" decoding="async" alt="" onerror="this.hidden=true">` : ''}
            <span class="play-icon" aria-hidden="true">▶</span>
          </button>`
        : `<button type="button" class="thumb" data-preview-media aria-label="预览图片" title="预览图片"><img src="${esc(m.url)}" loading="lazy" decoding="async" alt="${esc(m.name)}"></button>`}
      <div class="meta">
        <div class="nm" title="${esc(m.name)}">${esc(m.name)}</div>
        <div style="margin-top:3px">${fmtBytes(m.bytes)} · ${fmtTime(m.mtime)}</div>
        <div class="ac">
          <a class="tile-ic-btn info" href="${esc(m.url)}" target="_blank" rel="noopener noreferrer" ${m.kind === 'video' ? 'data-play-video' : 'data-preview-media'} title="${openTip}" aria-label="${openTip}">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/></svg>
          </a>
          <a class="tile-ic-btn" href="${esc(m.url)}" download title="下载" aria-label="下载">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
          </a>
          <button type="button" class="tile-ic-btn danger" data-delete-media title="删除" aria-label="删除">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/><path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/></svg>
          </button>
        </div>
      </div>
    </div>`;
  }).join('');
  updateMediaSelectionUI();
}

async function delSingleMedia(name){
  if (!confirm(`确定要删除媒体文件「${name}」？此操作无法撤销。`)) return;
  try{
    const r = await api('/admin/media/delete', {
      method: 'POST',
      body: JSON.stringify({ names: [name] })
    });
    if (r.removed > 0) {
      toast('删除成功', 'ok');
      _selectedMedia.delete(name);
      loadMedia();
    } else {
      toast('文件不存在或已被删除', 'warn');
      loadMedia();
    }
  }catch(e){
    toast('删除失败：' + e.message, 'bad');
  }
}

async function delSelectedMedia(){
  const count = _selectedMedia.size;
  if (!count) return toast('请先选择要删除的媒体文件', 'warn');
  if (!confirm(`确定要永久删除选中的 ${count} 个媒体文件？此操作无法撤销。`)) return;

  const names = Array.from(_selectedMedia);
  const btn = $('btnDelSelectedMedia');
  if (btn) btn.disabled = true;

  try{
    const r = await api('/admin/media/delete', {
      method: 'POST',
      body: JSON.stringify({ names })
    });
    toast(`已成功删除 ${r.removed || 0} 个文件`, 'ok');
    _selectedMedia.clear();
    loadMedia();
  }catch(e){
    toast('批量删除失败：' + e.message, 'bad');
  }finally{
    if (btn) btn.disabled = false;
  }
}

async function loadMedia(){
  closeMediaPreview();
  try{
    const d = await api('/admin/media');
    const ms = d.media || [];
    _allMedia = ms;
    const validNames = new Set(ms.map(m => m.name));
    for (const name of Array.from(_selectedMedia)) {
      if (!validNames.has(name)) _selectedMedia.delete(name);
    }
    $('mediaCount').textContent = ms.length;
    $('sMedia').textContent = ms.length;
    renderMedia();
  }catch(e){ $('mediaGrid').innerHTML = `<div class="empty">加载失败：${esc(e.message)}</div>`; }
}
