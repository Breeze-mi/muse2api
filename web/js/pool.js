/* ================= 额度显示 ================= */
function fmtCooldownLeft(sec){
  const s = Math.max(0, Number(sec) || 0);
  if (s < 60) return '<1m';
  const h = Math.floor(s / 3600);
  const m = Math.ceil((s % 3600) / 60);
  return h > 0 ? `${h}h${m}m` : `${m}m`;
}
function videoUsageLine(a){
  if (a.video_24h_count == null) return '';
  const cnt = Number(a.video_24h_count || 0);
  const cls = cnt >= 30 ? 'color:var(--bad)' : cnt >= 20 ? 'color:var(--warn)' : 'color:var(--muted)';
  const nextStr = a.video_next_slot_at ? `\n最早一条将于 ${fmtTime(a.video_next_slot_at)} 滚出24h窗口` : '';
  return `<div class="mono" style="font-size:11px;margin-top:2px;${cls}" title="近24小时滚动视频完成数${nextStr}">24h视频: ${cnt}条</div>`;
}
function quotaBadge(a){
  const q = a.quota;
  const vline = videoUsageLine(a);
  if (!q || !q.found){
    return '<span class="badge mute" title="还没查过。点「操作」里的「额度」实时查询">未查</span>' + vline;
  }
  const pct = (q.weekly_used_pct != null) ? q.weekly_used_pct : null;
  const cls = pct == null ? 'info' : pct < 50 ? 'ok' : pct < 80 ? 'warn' : 'bad';
  const plan = (q.plan || '').replace(/\s*plan\s*$/i, '') || '—';
  let title = `计划：${q.plan || '?'}`;
  if (q.weekly_reset) title += `\n周限额重置：${q.weekly_reset}`;
  if (pct != null) title += `\n周用量：已用 ${pct}%`;
  if (q.extra_left) title += `\n额外代币：剩 ${q.extra_left}（已用 ${q.extra_used_pct ?? '?'}%）`;
  if (q.checked_at) title += `\n查询时间：${fmtTime(q.checked_at)}`;
  if (q.checked_at && Date.now()/1000 - q.checked_at > 3600) title += '\n额度数据已超过 1 小时，需重新查询';
  const main = pct != null ? `${plan} · 已用 ${pct}%` : plan;
  const age = q.checked_at ? `<div class="mono" style="font-size:10px;color:var(--muted);margin-top:2px">查询 ${ago(q.checked_at)}</div>` : '';
  const sub = (q.extra_left ? `<div class="mono" style="font-size:11px;color:var(--muted);margin-top:2px">+${esc(q.extra_left)}</div>` : '') + age;
  return `<span class="badge ${cls}" title="${esc(title)}">${esc(main)}</span>${sub}${vline}`;
}

async function queryQuota(aid, btn){
  if (accountMaintenanceBlocked(aid)) return;
  if (btn){ btn.disabled = true; btn.textContent = '查询中…'; }
  try{
    const q = await api(`/admin/accounts/${aid}/quota`, {method:'POST'});
    if (q.found){
      const extra = q.extra_left ? `，额外剩 ${q.extra_left}` : '';
      toast(`额度：${q.plan || '?'}，周用量已用 ${q.weekly_used_pct ?? '?'}%${extra}`, 'ok');
    }else{
      toast('设置面板里没有读到额度数据（可能是页面结构变了）', 'warn');
    }
    await loadPool();
  }catch(e){
    toast(e.status === 409 ? e.message : '额度查询失败：' + e.message, e.status === 409 ? 'warn' : 'bad');
    if (e.status === 409) await loadPool();
  }finally{
    if (btn){ btn.disabled = !!accounts.find(a => a.id === aid)?.busy; btn.textContent = '额度'; }
  }
}

/* ================= 有效期显示 ================= */
function expiryBadge(a){
  const ts = a && a.expires_at;
  if (!ts) return '<span class="badge mute" title="未记录有效期">未知</span>';
  const nowSec = Math.floor(Date.now() / 1000);
  const est = a.expires_estimated
    ? '（按 hatch_vml 约 2 天寿命推算，未取到精确 expires）'
    : '（VM 租约 / 登录会话实测最早到期时间）';
  let tip = `当前租约到期：${fmtTime(ts)}${est}`;
  if (a.sess_expires_at) tip += `\n登录会话 (hatch_sess)：${fmtTime(a.sess_expires_at)}`;
  if (a.onetap_expires_at) tip += `\n免密续签令牌 (One-Tap)：${fmtTime(a.onetap_expires_at)}`;
  else if (a.one_tap_ready) tip += `\n免密续签令牌 (One-Tap)：已就绪`;
  const left = ts - nowSec;
  if (left <= 0) return `<span class="badge bad" title="${esc(tip)}">已过期</span>`;
  const days = left / 86400;
  const txt = days >= 1
    ? `剩 ${days >= 10 ? Math.round(days) : days.toFixed(1)} 天`
    : `剩 ${Math.max(1, Math.floor(left / 3600))} 小时`;
  const cls = days < 1 ? 'bad' : (days < 1.5 && !a.one_tap_ready) ? 'warn' : 'ok';
  let sub = '';
  if (a.sess_expires_at){
    const sDays = Math.max(0, Math.round((a.sess_expires_at - nowSec) / 86400));
    const ot = a.one_tap_ready ? ' · 免密✓' : '';
    sub = `<div class="mono" style="font-size:10px;color:var(--muted);margin-top:2px">会话 ${sDays}d${ot}</div>`;
  }
  return `<span class="badge ${cls}" title="${esc(tip)}">${txt}</span>${sub}`;
}

/* ================= 账号池 ================= */
let accounts = [];
let poolView = 'cards';
try { if (localStorage.getItem('muse2api_pool_view') === 'table') poolView = 'table'; } catch (e) {}

function setPoolView(view){
  poolView = view === 'table' ? 'table' : 'cards';
  try { localStorage.setItem('muse2api_pool_view', poolView); } catch (e) {}
  $('poolCards').hidden = poolView !== 'cards';
  $('poolTable').hidden = poolView !== 'table';
  $('poolCardView').setAttribute('aria-pressed', String(poolView === 'cards'));
  $('poolTableView').setAttribute('aria-pressed', String(poolView === 'table'));
}
setPoolView(poolView);

function poolState(a){
  if (a.enabled === false) return 'disabled';
  if (a.busy) return 'busy';
  if (a.ok === false || a.essential_ok === false || (a.expires_at && a.expires_at <= Date.now()/1000)) return 'error';
  if ((a.video_cooldown_until || 0) > Date.now()/1000 || a.video_cooldown_left > 0) return 'cooling';
  return a.ok === true ? 'ready' : 'unknown';
}
const poolStateLabels = {ready:'可用', busy:'占用中', cooling:'视频冷却', error:'异常', unknown:'未检测', disabled:'已禁用'};
const poolStateClasses = {ready:'ok', busy:'info', cooling:'warn', error:'bad', unknown:'info', disabled:'mute'};
function accountMaintenanceBlocked(id){
  const a = accounts.find(item => item.id === id);
  if (!a?.busy) return false;
  toast((a.busy_reason || '账号正在执行任务或检测') + '，额度暂用缓存，请结束后再操作', 'warn');
  return true;
}
function accountBusyNotice(a){
  if (!a.busy) return '';
  return `<div class="account-detail" title="额度、测试和保活需等账号空闲；当前额度为缓存"><span>${esc(a.busy_reason || '账号正在执行任务或检测')}${a.busy_since ? ' · ' + esc(ago(a.busy_since)) : ''}</span>${a.busy_task_id ? `<span class="mono">任务 ${esc(a.busy_task_id)}</span>` : ''}</div>`;
}
function filteredPoolAccounts(){
  const query = $('poolSearch').value.trim().toLowerCase();
  const filter = $('poolFilter').value;
  const order = {error:0, cooling:1, busy:2, unknown:3, ready:4, disabled:5};
  const result = accounts.filter(a => (filter === 'all' || poolState(a) === filter)
    && (!query || `${a.label || ''} ${a.id} ${a.proxy?.server || ''} ${a.note || ''}`.toLowerCase().includes(query)));
  const sort = $('poolSort').value;
  result.sort((a, b) => {
    if (sort === 'used') return (b.last_used || 0) - (a.last_used || 0);
    if (sort === 'quota') return (a.quota?.weekly_used_pct ?? 101) - (b.quota?.weekly_used_pct ?? 101);
    if (sort === 'attention' && poolState(a) !== poolState(b)) return order[poolState(a)] - order[poolState(b)];
    return (a.label || a.id).localeCompare(b.label || b.id);
  });
  return result;
}
function filterPool(state){ $('poolFilter').value = state; renderPool(); }
function renderPoolSummary(){
  const count = {};
  for (const a of accounts) count[poolState(a)] = (count[poolState(a)] || 0) + 1;
  $('poolSummary').innerHTML = `<button class="badge info" type="button" onclick="filterPool('all')">全部 ${accounts.length}</button>`
    + Object.keys(poolStateLabels).filter(k => count[k]).map(k => `<button class="badge ${poolStateClasses[k]}" type="button" onclick="filterPool('${k}')">${poolStateLabels[k]} ${count[k]}</button>`).join('');
}
function accountQuota(a){
  const q = a.quota || {};
  const value = q.found && q.weekly_used_pct != null ? Number(q.weekly_used_pct) : null;
  const pct = value != null && Number.isFinite(value) ? Math.max(0, Math.min(100, value)) : null;
  const color = pct >= 90 ? 'var(--bad)' : pct >= 75 ? 'var(--warn)' : 'var(--ok)';
  return `<div class="account-quota"><div class="quota-rail"><span style="width:${pct || 0}%;background:${color}"></span></div>
    <div class="quota-meta"><span>${esc(q.plan || (q.found ? '额度缓存' : '额度未查询'))}${pct == null ? '' : ` · 已用 ${pct}%`}</span><span>${q.checked_at ? esc(ago(q.checked_at)) : '点击额度查询'}</span></div>
    ${q.weekly_reset ? `<div class="quota-meta">重置：${esc(q.weekly_reset)}</div>` : ''}</div>`;
}
function accountCard(a){
  const state = poolState(a);
  const locked = a.busy ? 'disabled title="账号占用中，请任务结束后操作"' : '';
  // IDs are generated server-side; labels stay out of executable attributes.
  return `<article class="account-card" data-state="${state}" data-id="${esc(a.id)}">
    <div class="account-top"><div class="account-name"><b title="${esc(a.label || a.id)}">${esc(a.label || a.id)}</b><small class="mono">${esc(a.id)}</small></div>
      <span class="badge ${poolStateClasses[state]}">${poolStateLabels[state]}</span>
      <label class="switch" title="${a.enabled ? '点击禁用' : '点击启用'}"><input type="checkbox" ${a.enabled ? 'checked' : ''} aria-label="${esc(a.label || a.id)}" onchange="toggleAcc('${a.id}', this.checked)"><span class="slider"></span></label></div>
    <dl class="account-metrics" title="统计基于保留的媒体任务记录"><div><dt>成功任务</dt><dd>${Number(a.media_success_count || 0)}</dd></div><div><dt>失败任务</dt><dd>${Number(a.media_fail_count || 0)}</dd></div><div><dt>最后使用</dt><dd>${esc(ago(a.last_used))}</dd></div></dl>
    ${accountQuota(a)}
    ${accountBusyNotice(a)}
    <div class="account-detail">${expiryBadge(a)}${a.video_24h_count == null ? '' : `<span>24h 视频 ${Number(a.video_24h_count)} 条</span>`}</div>
    ${state === 'cooling' ? `<div class="account-detail"><span class="badge warn">${esc(fmtCooldownLeft(a.video_cooldown_left || Math.max(0, a.video_cooldown_until-Date.now()/1000)))}</span><span>视频冷却至 ${esc(fmtTime(a.video_cooldown_until))}，图片与对话可继续使用</span></div>` : ''}
    <div class="account-detail"><span>${esc(a.proxy?.server || '默认网络')}</span>${proxyStatus(a)}</div>
    <p class="account-note" title="${esc(a.note || '')}">${esc(a.note || '尚无检测记录')}</p>
    <div class="account-actions"><button type="button" class="ghost" ${locked} onclick="testAcc('${a.id}')">测试</button><button type="button" class="ghost" ${locked} onclick="keepaliveOne('${a.id}')">保活</button><button type="button" class="ghost" ${locked} onclick="queryQuota('${a.id}',this)">额度</button><button type="button" class="ghost account-tasks" onclick="openAccountTasks('${a.id}')">任务</button>
      <div class="more-wrap"><button type="button" class="ghost more-trigger" aria-label="更多操作" aria-expanded="false" onclick="toggleRowMenu(event,this)">···</button><div class="more-menu" role="menu">
        <button type="button" role="menuitem" onclick="closeRowMenus();openProxy('${a.id}')">代理</button><button type="button" role="menuitem" onclick="closeRowMenus();renameAcc('${a.id}')">改名</button><button type="button" role="menuitem" onclick="closeRowMenus();updateCookies('${a.id}')">更新Cookie</button>
        ${state === 'cooling' ? `<button type="button" role="menuitem" onclick="closeRowMenus();clearCooldown('${a.id}')">解除视频冷却</button>` : ''}
        <button type="button" role="menuitem" class="danger-item" ${locked} onclick="closeRowMenus();delAcc('${a.id}')">删除</button></div></div></div></article>`;
}
function openAccountTasks(id){
  $('taskSearch').value = id;
  for (const field of ['taskStatusFilter', 'taskKindFilter', 'taskDateFrom', 'taskDateTo']) $(field).value = '';
  taskPage = 1;
  goTab('tasks');
}

function proxyStatus(account){
  if (!account.proxy) return '';
  const status = account.proxy_status;
  const label = !status?.checked_at ? '代理未测试'
    : status.proxy_reachable === true ? '代理已连通'
    : status.proxy_reachable === false ? '代理未通过' : '代理未确认';
  const title = status?.checked_at ? fmtTime(status.checked_at) : '';
  return '<div class="proxy-summary" title="' + esc(title) + '">' + esc(t(label)) + '</div>';
}

async function loadPool(){
  try{
    const d = await api('/admin/accounts');
    accounts = d.accounts || [];
    const st = d.stats || {};
    $('sTotal').textContent = st.total ?? accounts.length;
    $('sOk').textContent    = st.available ?? st.healthy ?? 0;
    $('sBad').textContent   = st.error ?? 0;
    $('sDis').textContent   = st.disabled ?? 0;
    $('poolCount').textContent = accounts.length;
    $('pAcc').className = 'pill ' + (accounts.length ? 'on' : 'off');
    $('pAcc').innerHTML = `<span class="led"></span>账号 <b>${accounts.length}</b>`;

    // 快过期 / 已过期提醒。hatch_vml 只有约 2 天寿命，且不会因为使用而延长，
    // 所以这里是刚需提醒，不是锦上添花。
    const now = Math.floor(Date.now() / 1000);
    const soon = accounts.filter(a => a.enabled && a.expires_at &&
                                      a.expires_at - now < 12 * 3600);
    const bar = $('expWarn');
    if (soon.length){
      const dead = soon.filter(a => a.expires_at <= now).length;
      const names = soon.slice(0, 4).map(a => esc(a.label)).join('、') +
                    (soon.length > 4 ? ` 等 ${soon.length} 个` : '');
      $('expWarnText').innerHTML = dead
        ? `⚠️ <b>${dead} 个账号已过期</b>，${soon.length - dead ? `另有 ${soon.length - dead} 个即将过期（${names}）` : names}。` +
          `过期的账号无法生成，请重新登录一次（约 30 秒）。`
        : `⏳ <b>${names}</b> 的有效期不足 12 小时。muse.ai 的会话约 2 天到期且不会因使用而延长，` +
          `建议现在重新登录一次，避免生成时突然失败。`;
      bar.style.display = '';
    }else{
      bar.style.display = 'none';
    }

    renderPool();
  }catch(e){
    $('poolCards').innerHTML = `<div class="empty">加载失败：${esc(e.message)}</div>`;
    $('poolBody').innerHTML = authOK === false
      ? '<tr><td colspan="10" class="empty">🔑 请先在右上角填入 API Key 并点「保存」</td></tr>'
      : `<tr><td colspan="10" class="empty">加载失败：${esc(e.message)}</td></tr>`;
  }
}

function renderPool(){
  const visible = filteredPoolAccounts();
  renderPoolSummary();
  $('poolCards').innerHTML = visible.map(accountCard).join('') || '<div class="empty">没有匹配的账号；可调整筛选或添加账号</div>';
    if (!visible.length){
      $('poolBody').innerHTML = '<tr><td colspan="10" class="empty">没有匹配的账号；可调整筛选或添加账号</td></tr>';
      return;
    }
    $('poolBody').innerHTML = visible.map(a => {
      const ok = a.ok;
      const badge = !a.enabled ? '<span class="badge mute">已禁用</span>'
                  : ok === true  ? '<span class="badge ok">● 可用</span>'
                  : ok === false ? '<span class="badge bad">● 异常</span>'
                  : '<span class="badge warn">○ 未检测</span>';
      const cool = (a.enabled && a.video_cooldown_left > 0)
                  ? ` <span class="badge warn" title="视频自动冷却至 ${fmtTime(a.video_cooldown_until)}（期间自动跳过该号发视频，图片/对话不受影响）\n原因：${esc(a.video_cooldown_reason || '')}">⏳ 冷却 ${fmtCooldownLeft(a.video_cooldown_left)}</span>`
                  : '';
      const miss = a.essential_ok ? '' : ' <span class="badge bad" title="缺少核心 cookie，无法生成">缺核心</span>';
      return `<tr>
        <td><b>${esc(a.label)}</b><div class="mono ellip proxy-summary" title="${esc(a.proxy?.server || '默认网络')}">${esc(a.proxy?.server || '默认网络')}</div>${proxyStatus(a)}</td>
        <td class="mono">${esc(a.id)}</td>
        <td>${badge}${cool}${miss}</td>
        <td>${expiryBadge(a)}</td>
        <td>${quotaBadge(a)}</td>
        <td><label class="switch" title="${a.enabled ? '点击禁用' : '点击启用'}"><input type="checkbox" ${a.enabled ? 'checked' : ''} onchange="toggleAcc('${a.id}', this.checked)"><span class="slider"></span></label></td>
        <td class="mono">${a.cookie_count}</td>
        <td class="mono" title="${a.last_used ? fmtTime(a.last_used) : ''}">${ago(a.last_used)}</td>
        <td class="mono ellip" title="${esc(a.note||'')}"><div class="note-ellip" title="${esc(a.note||'')}">${esc(a.note || '—')}</div></td>
        <td><div class="acts">
          <button class="ghost mini act-btn" onclick="testAcc('${a.id}')"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="6 4 20 12 6 20 6 4"/></svg><span>测试</span></button>
          <button class="ghost mini act-btn" onclick="keepaliveOne('${a.id}')" title="静默刷新会话令牌与有效期"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg><span>保活</span></button>
          <button class="ghost mini act-btn" onclick="queryQuota('${a.id}', this)"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="18" y1="20" x2="18" y2="10"/><line x1="12" y1="20" x2="12" y2="4"/><line x1="6" y1="20" x2="6" y2="14"/></svg><span>额度</span></button>
          <div class="more-wrap">
            <button class="ghost mini more-trigger" type="button" aria-label="更多操作" aria-expanded="false" onclick="toggleRowMenu(event, this)">···</button>
            <div class="more-menu" role="menu">
              <button type="button" role="menuitem" onclick="closeRowMenus();openProxy('${a.id}')">代理</button>
              <button type="button" role="menuitem" onclick="closeRowMenus();renameAcc('${a.id}')">改名</button>
              <button type="button" role="menuitem" onclick="closeRowMenus();updateCookies('${a.id}')">更新Cookie</button>${a.video_cooldown_left > 0 ? `
              <button type="button" role="menuitem" onclick="closeRowMenus();clearCooldown('${a.id}')">解除视频冷却</button>` : ''}
              <div class="menu-sep"></div>
              <button type="button" role="menuitem" class="danger-item" onclick="closeRowMenus();delAcc('${a.id}')">删除</button>
            </div>
          </div>
        </div></td>
      </tr>`;
    }).join('');
    for (const row of $('poolBody').querySelectorAll('tr')) {
      const id = row.querySelector('td:nth-child(2)')?.textContent;
      const account = visible.find(a => a.id === id);
      if (!account?.busy) continue;
      row.children[2].innerHTML = `<span class="badge info">占用中</span>${accountBusyNotice(account)}`;
      row.querySelectorAll('.act-btn').forEach(button => { button.disabled = true; button.title = '账号占用中，请任务结束后操作'; });
      const remove = row.querySelector('.danger-item');
      if (remove){ remove.disabled = true; remove.title = '账号占用中，请任务结束后再删除'; }
    }
}

async function clearCooldown(aid){
  try{
    await api(`/admin/accounts/${aid}/clear-cooldown`, {method:'POST'});
    toast('已解除该账号的视频冷却', 'ok');
    loadPool();
  }catch(e){
    toast('解除冷却失败：' + e.message, 'bad');
  }
}
function closeRowMenus(){
  document.querySelectorAll('.more-menu.open').forEach(m => m.classList.remove('open'));
  document.querySelectorAll('.more-trigger[aria-expanded="true"]').forEach(b => b.setAttribute('aria-expanded', 'false'));
}
function toggleRowMenu(ev, btn){
  ev.stopPropagation();
  const menu = btn.nextElementSibling;
  const wasOpen = menu.classList.contains('open');
  closeRowMenus();
  if (wasOpen) return;
  menu.classList.add('open');
  btn.setAttribute('aria-expanded', 'true');
  const r = btn.getBoundingClientRect();
  const mw = menu.offsetWidth || 142;
  const mh = menu.offsetHeight || 160;
  let left = r.right - mw;
  if (left < 8) left = 8;
  let top = r.bottom + 6;
  if (top + mh > window.innerHeight - 8) top = Math.max(8, r.top - mh - 6);
  menu.style.left = left + 'px';
  menu.style.top = top + 'px';
}
document.addEventListener('click', closeRowMenus);
document.addEventListener('keydown', e => { if (e.key === 'Escape') closeRowMenus(); });
window.addEventListener('scroll', closeRowMenus, true);

function accountImportBody(raw, label){
  if (/^[\[{]/.test(raw)) {
    let parsed;
    try { parsed = JSON.parse(raw); } catch (e) { throw new Error('Cookie JSON 格式无效'); }
    if (Array.isArray(parsed)) {
      if (!parsed.every(item => item && typeof item.name === 'string' && typeof item.value === 'string')) throw new Error('Cookie JSON 数组需要 name/value 字段');
      const cookies = {}, expires = {};
      for (const item of parsed) {
        cookies[item.name] = item.value;
        const expiry = Number(item.expirationDate ?? item.expires);
        if (Number.isFinite(expiry) && expiry > 0) expires[item.name] = Math.floor(expiry);
      }
      return {label, cookies, expires};
    }
    if (!parsed || typeof parsed !== 'object') throw new Error('Cookie JSON 需要对象或数组');
    if (parsed.cookies && typeof parsed.cookies === 'object' && !Array.isArray(parsed.cookies)) return {label:label || parsed.label || '', cookies:parsed.cookies, expires:parsed.cookies_exp || parsed.expires || {}};
    return {label, cookie_header:raw};
  }
  return raw.split(/\r?\n/).filter(line => line.trim()).length > 1 ? {batch:raw} : {label, cookie_header:raw};
}
async function readCookieImport(input){
  const file = input.files?.[0];
  input.value = '';
  if (!file) return;
  if (file.size > 2 * 1024 * 1024) return toast('Cookie 文件不能超过 2 MiB', 'warn');
  try { $('newCookie').value = await file.text(); }
  catch (e) { toast('读取 Cookie 文件失败', 'bad'); }
}
async function addAccount(fromManual){
  const labelEl = $(fromManual ? 'mLabel' : 'newLabel');
  const ckEl    = $(fromManual ? 'mCookie' : 'newCookie');
  const label = labelEl.value.trim();
  const raw = ckEl.value.trim();
  if (!raw) return toast('请先粘贴 Cookie', 'warn');
  try{
    const body = accountImportBody(raw, label);
    const r = await api('/admin/accounts', {method:'POST', body: JSON.stringify(body)});
    if (r.warning) toast(r.warning, 'warn');
    else toast(`成功导入 ${r.count} 个账号`, 'ok');
    ckEl.value = ''; labelEl.value = '';
    loadPool();
  }catch(e){
    // 请求失败后立即重新读取后端，避免页面继续显示旧的账号数量。
    await loadPool();
    toast('导入失败：' + e.message, 'bad');
  }
}

async function testAcc(id){
  if (accountMaintenanceBlocked(id)) return;
  toast('正在真实打开 muse.ai 校验会话…');
  try{
    const r = await api(`/admin/accounts/${id}/test`, {method:'POST'});
    const quotaStatus = r.quota_error ? `；额度读取失败：${r.quota_error}` : r.quota ? `；额度已刷新：${r.quota.weekly_used_pct ?? '?'}%` : '';
    toast((r.ok ? '✓ ' : '✗ ') + r.message + quotaStatus, r.ok && !r.quota_error ? 'ok' : 'warn');
    loadPool();
  }catch(e){ toast(e.status === 409 ? e.message : '测试失败：' + e.message, e.status === 409 ? 'warn' : 'bad'); if (e.status === 409) await loadPool(); }
}

let proxyAccountId = null;
let proxyBusy = false;
function updateProxyMode(){
  const enabled = $('proxyMode').value === 'proxy';
  $('proxyFields').hidden = !enabled;
  for (const id of ['proxyServer', 'proxyUsername', 'proxyPassword']) $(id).disabled = !enabled || proxyBusy;
  $('proxyServer').required = enabled;
  $('proxyMode').disabled = proxyBusy;
  $('proxySave').disabled = proxyBusy;
  const saved = accounts.find(a => a.id === proxyAccountId)?.proxy;
  $('proxyRemove').disabled = proxyBusy || !saved;
  $('proxyTest').disabled = proxyBusy || !enabled || !$('proxyServer').value.trim();
}
function proxyHasChanges(){
  const saved = accounts.find(a => a.id === proxyAccountId)?.proxy;
  if ($('proxyMode').value !== (saved ? 'proxy' : 'default')) return true;
  return !!saved && ($('proxyServer').value.trim() !== saved.server
    || $('proxyUsername').value !== (saved.username || '') || !!$('proxyPassword').value);
}
function openProxy(id){
  const account = accounts.find(a => a.id === id);
  if (!account) return;
  proxyAccountId = id;
  proxyBusy = false;
  $('proxyForm').reset();
  $('proxyMode').value = account.proxy ? 'proxy' : 'default';
  $('proxyServer').value = account.proxy?.server || '';
  $('proxyUsername').value = account.proxy?.username || '';
  $('proxyError').textContent = '';
  $('proxyResult').textContent = '';
  updateProxyMode();
  $('proxyDialog').showModal();
  $(account.proxy ? 'proxyServer' : 'proxyMode').focus();
}
$('proxyDialog').addEventListener('close', () => {
  $('proxyForm').reset();
  proxyAccountId = null;
  proxyBusy = false;
});
$('proxyMode').addEventListener('change', updateProxyMode);
$('proxyForm').addEventListener('input', () => {
  $('proxyResult').textContent = '';
  $('proxyError').textContent = '';
  updateProxyMode();
});
async function saveProxy(remove){
  const id = proxyAccountId;
  if (!id || proxyBusy) return;
  let proxy = null;
  if (!remove && $('proxyMode').value === 'proxy'){
    proxy = {server: $('proxyServer').value.trim(), username: $('proxyUsername').value};
    if ($('proxyPassword').value) proxy.password = $('proxyPassword').value;
  }
  proxyBusy = true;
  updateProxyMode();
  $('proxyError').textContent = '';
  $('proxyResult').textContent = '';
  try{
    await api('/admin/accounts/' + encodeURIComponent(id), {method:'PATCH', body:JSON.stringify({proxy})});
    if (proxyAccountId === id) $('proxyDialog').close();
    toast(proxy ? '代理已保存，下次请求生效' : '代理已移除，恢复默认网络', 'ok');
    await loadPool();
  }catch(e){
    if (proxyAccountId === id) $('proxyError').textContent = e.message;
  }finally{
    if (proxyAccountId === id) { proxyBusy = false; updateProxyMode(); }
  }
}
async function testProxy(){
  const id = proxyAccountId;
  if (!id || proxyBusy) return;
  $('proxyError').textContent = '';
  if (!$('proxyServer').value.trim()) {
    $('proxyError').textContent = '请输入代理链接';
    return;
  }
  const proxy = {server: $('proxyServer').value.trim(), username: $('proxyUsername').value};
  if ($('proxyPassword').value) proxy.password = $('proxyPassword').value;
  proxyBusy = true;
  updateProxyMode();
  $('proxyResult').textContent = '正在通过当前输入的代理检测出口与 Muse 会话…';
  try{
    const r = await api('/admin/accounts/' + encodeURIComponent(id) + '/proxy/test', {method:'POST', body:JSON.stringify({proxy})});
    const label = value => value === true ? '已确认' : value === false ? '未通过' : '未确认';
    const lines = ['代理连通：' + label(r.proxy_reachable)];
    if (r.exit_ip) lines.push('出口 IP：' + r.exit_ip);
    if ('session_ok' in r) lines.push('Muse 会话：' + label(r.session_ok));
    if (r.workspace_status) lines.push('工作区状态：' + r.workspace_status);
    if (r.message) lines.push(r.message);
    if (proxyAccountId === id) {
      $('proxyResult').textContent = lines.join('\n');
      $('proxyResult').style.color = r.ok ? 'var(--ok)' : 'var(--warn)';
    }
    await loadPool();
  }catch(e){
    if (proxyAccountId === id) {
      $('proxyResult').textContent = '';
      $('proxyError').textContent = e.message;
    }
  }finally{
    if (proxyAccountId === id) { proxyBusy = false; updateProxyMode(); }
  }
}
$('proxyForm').addEventListener('submit', event => { event.preventDefault(); saveProxy(false); });
$('proxyRemove').addEventListener('click', () => saveProxy(true));
$('proxyTest').addEventListener('click', testProxy);

async function keepaliveOne(id){
  if (accountMaintenanceBlocked(id)) return;
  toast('正在为该账号执行会话静默续期…');
  try{
    const r = await api(`/admin/accounts/${id}/keepalive`, {method:'POST'});
    if (r.busy){ toast('账号正在执行任务或检测，请结束后再保活', 'warn'); await loadPool(); return; }
    toast(r.ok ? `✓ 账号保活成功，新到期时间已更新` : `✗ 保活失败: ${r.error||'未知错误'}`, r.ok ? 'ok' : 'bad');
    loadPool();
  }catch(e){ toast(e.status === 409 ? e.message : '保活失败：' + e.message, e.status === 409 ? 'warn' : 'bad'); if (e.status === 409) await loadPool(); }
}

async function keepaliveAll(){
  const btn = $('btnKeepaliveAll');
  if (btn) { btn.disabled = true; btn.innerText = '保活执行中…'; }
  toast('正在唤醒无头浏览器，为账号池执行静默续期与保活…', 'warn');
  try{
    const r = await api('/admin/accounts/keepalive?force=true', {method:'POST'});
    if (r.status === 'busy') {
      toast('保活任务正在后台运行中，请稍候查看', 'warn');
    } else {
      toast(`✓ 成功保活 ${r.refreshed_count || 0} 个账号，跳过 ${r.skipped_count || 0} 个`, 'ok');
    }
    loadPool();
  }catch(e){ toast('保活执行失败：' + e.message, 'bad'); }
  finally{
    if (btn) { btn.disabled = false; btn.innerText = '⚡ 一键保活所有账号'; }
  }
}

async function toggleAcc(id, enabled){
  try{
    await api(`/admin/accounts/${id}`, {method:'PATCH', body: JSON.stringify({enabled})});
    toast(enabled ? '已启用' : '已禁用', 'ok'); loadPool();
  }catch(e){ toast('操作失败：' + e.message, 'bad'); }
}

async function renameAcc(id, old){
  old = old ?? accounts.find(a => a.id === id)?.label ?? id;
  const label = prompt('新的账号标签：', old);
  if (label === null || !label.trim()) return;
  try{
    await api(`/admin/accounts/${id}`, {method:'PATCH', body: JSON.stringify({label: label.trim()})});
    toast('标签已更新', 'ok'); loadPool();
  }catch(e){ toast('改名失败：' + e.message, 'bad'); }
}

async function updateCookies(id){
  const v = prompt('粘贴该账号最新的 Cookie 字符串：');
  if (!v || !v.trim()) return;
  try{
    const r = await api(`/admin/accounts/${id}/cookies`, {method:'POST', body: JSON.stringify({cookie_header: v.trim()})});
    toast(`Cookie 已更新（${r.cookie_count} 条）`, 'ok'); loadPool();
  }catch(e){ toast('更新失败：' + e.message, 'bad'); }
}

async function delAcc(id, label){
  label = label ?? accounts.find(a => a.id === id)?.label ?? id;
  if (!confirm(`确定删除账号「${label}」？此操作不可撤销。`)) return;
  try{
    await api(`/admin/accounts/${id}`, {method:'DELETE'});
    toast('已删除', 'ok'); loadPool();
  }catch(e){ toast('删除失败：' + e.message, 'bad'); }
}

