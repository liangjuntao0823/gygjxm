/* ============================================================
   麻将助手：只读战绩 → 微信机器人群播报
   ============================================================ */
STATE.mahjong = null;

function mjKindText(kind) {
  return ({round: '每局', match: '整场', test: '测试'})[kind] || (kind || '—');
}
function mjStatusText(item) {
  if (item.status === 'queued') return '<span class="tag g">已入队</span>';
  const map = {
    group_not_configured: '未设群',
    disabled: '总开关关',
    duplicate: '已发过',
  };
  return `<span class="tag gray">${esc(map[item.reason] || item.reason || '跳过')}</span>`;
}
function renderMahjong(d) {
  STATE.mahjong = d;
  const s = d.settings || {}, w = d.watcher || {}, r = d.robot || {};
  $('mahjong-enabled').checked = s.enabled !== false;
  $('mahjong-round').checked = s.roundEnabled !== false;
  $('mahjong-match').checked = s.matchEnabled !== false;
  $('mahjong-group').value = s.groupId || '';
  const tpl = d.templates || {};
  ['round','match','test'].forEach(k=>{
    const t = tpl[k] || {};
    const ti = $('mj-tpl-'+k+'-title'), bd = $('mj-tpl-'+k+'-body');
    if(ti) ti.value = t.title || '';
    if(bd) bd.value = t.body || '';
    const ph = $('mj-tpl-'+k+'-ph');
    if(ph) ph.innerHTML = `<span class="muted">可用占位符：</span>${(t.placeholders||[]).map(x=>`<code>${esc(x)}</code>`).join(' ')}`;
    const pv = $('mj-tpl-'+k+'-preview');
    if(pv) pv.textContent = (t.previewTitle||'') + '\n' + (t.previewBody||'');
  });
  const sourceOk = !!(w.running && w.sourceExists);
  $('mahjong-source').innerHTML = sourceOk
    ? `<b>观察中</b> · ${esc(w.source || '')}<br><span class="muted">已扫描 ${w.scanCount || 0} 次 · 待处理 ${fmtSize(w.lagBytes || 0)} · 最近 ${esc(w.lastScanAt || '—')}</span>`
    : `<b>${w.sourceExists ? '观察器未运行' : '还没读到麻将账本'}</b><br><span class="muted">${esc(w.lastError || '等麻将服务产生第一局战绩')}</span>`;
  const groupOk = !!d.groupConfigured;
  $('mahjong-summary').innerHTML = `
    <div class="kpi"><div class="kpi-top"><span class="kpi-label">观察器</span><span class="kpi-icon ${sourceOk ? 'green' : 'amber'}"><svg class="ico"><use href="#i-eye"/></svg></span></div><div class="kpi-value"><b>${sourceOk ? '在跑' : '未跑'}</b></div><div class="kpi-sub"><span>${sourceOk ? '只读账本，不碰麻将进程' : '检查文件权限/路径'}</span></div></div>
    <div class="kpi"><div class="kpi-top"><span class="kpi-label">累计入队</span><span class="kpi-icon blue"><svg class="ico"><use href="#i-send"/></svg></span></div><div class="kpi-value"><b>${Number(w.roundCount || 0) + Number(w.matchCount || 0)}</b><small>条</small></div><div class="kpi-sub"><span>每局 ${w.roundCount || 0} · 整场 ${w.matchCount || 0}</span></div></div>
    <div class="kpi"><div class="kpi-top"><span class="kpi-label">播报群</span><span class="kpi-icon ${groupOk ? 'green' : 'amber'}"><svg class="ico"><use href="#i-users"/></svg></span></div><div class="kpi-value"><b>${groupOk ? '已设' : '未设'}</b></div><div class="kpi-sub"><span>${groupOk ? esc(String(s.groupId || '').slice(0, 16)) + '…' : '在麻将群打开插件抓群'}</span></div></div>
    <div class="kpi"><div class="kpi-top"><span class="kpi-label">微信机器人</span><span class="kpi-icon ${r.online ? 'green' : 'amber'}"><svg class="ico"><use href="#i-robot"/></svg></span></div><div class="kpi-value"><b>${r.online ? '在线' : '离线'}</b></div><div class="kpi-sub"><span>待拉 ${r.pending || 0} 条 · 累计 ${r.total || 0} 条</span></div></div>`;
  $('nav-mahjong-count').textContent = Number(w.eventCount || 0);
  const rows = d.recent || [];
  $('mahjong-recent').querySelector('tbody').innerHTML = rows.length ? rows.map(it => `<tr>
    <td class="muted">${esc(fmtTime(it.at))}</td>
    <td class="mono">${esc(it.code || '—')}</td>
    <td>${esc(it.round || '—')}</td>
    <td>${esc(mjKindText(it.kind))}</td>
    <td>${mjStatusText(it)}</td>
    <td title="${esc(it.body || '')}" style="max-width:520px">${esc((it.title || '') + (it.body ? ' · ' + it.body.split('\n')[0] : ''))}</td>
  </tr>`).join('') : '<tr><td colspan="6" class="muted">还没有播报记录。打一局后这里会出现「已入队」。</td></tr>';
}
async function loadMahjong() {
  let d;
  try { d = await api('/admin/api/mahjong/overview'); }
  catch (e) { toast('麻将助手读取失败：' + e.message, true); return; }
  if (!d.ok) { toast('麻将助手读取失败', true); return; }
  renderMahjong(d);
}
async function saveMahjong() {
  const body = {
    enabled: $('mahjong-enabled').checked,
    roundEnabled: $('mahjong-round').checked,
    matchEnabled: $('mahjong-match').checked,
    groupId: $('mahjong-group').value.trim(),
    templates: {
      round: { title: $('mj-tpl-round-title').value, body: $('mj-tpl-round-body').value },
      match: { title: $('mj-tpl-match-title').value, body: $('mj-tpl-match-body').value },
      test: { title: $('mj-tpl-test-title').value, body: $('mj-tpl-test-body').value },
    },
  };
  $('mahjong-result').textContent = '保存中…';
  try {
    const d = await api('/admin/api/mahjong/settings', { method: 'POST', body: JSON.stringify(body) });
    if (!d.ok) { $('mahjong-result').textContent = d.message || d.error || '保存失败'; return; }
    renderMahjong(d.overview || d);
    $('mahjong-result').textContent = '已保存';
    toast('麻将助手设置已保存');
  } catch (e) { $('mahjong-result').textContent = '保存失败：' + e.message; }
}
async function testMahjong() {
  $('mahjong-result').textContent = '正在入队…';
  try {
    const d = await api('/admin/api/mahjong/test', { method: 'POST', body: '{}' });
    if (!d.ok) { $('mahjong-result').textContent = d.message || d.error || '测试失败'; return; }
    $('mahjong-result').textContent = d.message || '已入队';
    await loadMahjong();
  } catch (e) { $('mahjong-result').textContent = '测试失败：' + e.message; }
}
document.addEventListener('DOMContentLoaded', () => {
  const r = $('mahjong-refresh'); if (r) r.onclick = loadMahjong;
  const s = $('mahjong-save'); if (s) s.onclick = saveMahjong;
  const t = $('mahjong-test'); if (t) t.onclick = testMahjong;
});
