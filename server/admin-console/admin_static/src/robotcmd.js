/* ============================================================
   机器人指令：场景 / 权限 / 触发词 / 执行功能
   ============================================================ */
STATE.robotCommands = null;

const WECOM_COMMANDS = [
  {cmd:'开通', scene:'新房东接入', desc:'返回固定电表值守开通入口；已绑定账号时返回管理链接。'},
  {cmd:'管理链接 / 电表链接 / 我的管理链接', scene:'已开通房东', desc:'重新获取当前微信对应的电表 H5 管理地址；旧链接被吊销时提示联系管理员。'},
  {cmd:'我的电表', scene:'已绑定房东', desc:'返回电表管理入口和当前账号下的电表摘要。'},
  {cmd:'查电表 + 户号', scene:'直接查询', desc:'按户号查询单块电表的最新读数与状态，例如“查电表 1-1154”。'},
  {cmd:'直接查 + 户号', scene:'直接查询', desc:'“查电表”的兼容前缀，执行同一个查询动作。'},
  {cmd:'电表管理 / 管理电表 / 电表入口', scene:'管理入口', desc:'打开电表清单、阈值、轮询设置等 H5 管理功能。'},
  {cmd:'BD + 8位绑定码', scene:'网页授权', desc:'把当前企业微信身份与开通页生成的一次性激活流程绑定。'},
  {cmd:'绑定 / 绑定码', scene:'绑定引导', desc:'返回开通入口和 BD 绑定码使用说明。'}
];
function renderWecomCommands(){
  const tb=$('wecom-command-rows');if(!tb||tb.dataset.ready)return;
  tb.dataset.ready='1';
  tb.innerHTML=WECOM_COMMANDS.map(x=>`<tr>
    <td><b>${esc(x.cmd)}</b></td>
    <td><span class="tag a">${esc(x.scene)}</span></td>
    <td class="muted">${esc(x.desc)}</td>
    <td><span class="tag g">内置可用</span></td>
  </tr>`).join('');
}
function switchRobotTab(name){
  const key=name==='wecom'?'wecom':'robot';
  document.querySelectorAll('#rc-tabs [data-rc-tab]').forEach(b=>b.classList.toggle('on',b.dataset.rcTab===key));
  $('rc-pane-robot')?.classList.toggle('hidden',key!=='robot');
  $('rc-pane-wecom')?.classList.toggle('hidden',key!=='wecom');
  if(key==='wecom')renderWecomCommands();
}
document.addEventListener('click',e=>{
  const tab=e.target.closest?.('#rc-tabs [data-rc-tab]');
  if(tab)switchRobotTab(tab.dataset.rcTab);
});

function rcModeText(mode) {
  return ({exact:'整句匹配', contains:'包含即触发', prefix:'前缀+参数', regex_prefix:'前缀+参数'})[mode] || '整句匹配';
}
function rcRender(d) {
  STATE.robotCommands = d;
  const groups = d.groups || [];
  let editable = 0, customized = 0, disabled = 0;
  groups.forEach(g => (g.commands || []).forEach(c => {
    if (c.editable) editable++;
    if (c.editable && (c.aliases || []).join('|') !== (c.defaultAliases || []).join('|')) customized++;
    if (!c.enabled) disabled++;
  }));
  $('rc-summary').innerHTML = `
    <div class="kpi"><div class="kpi-top"><span class="kpi-label">可编辑指令</span><span class="kpi-icon blue"><svg class="ico"><use href="#i-robot"/></svg></span></div><div class="kpi-value"><b>${editable}</b><small>条</small></div><div class="kpi-sub"><span>共 ${groups.length} 个使用场景</span></div></div>
    <div class="kpi"><div class="kpi-top"><span class="kpi-label">已改触发词</span><span class="kpi-icon green"><svg class="ico"><use href="#i-edit"/></svg></span></div><div class="kpi-value"><b>${customized}</b><small>条</small></div><div class="kpi-sub"><span>保存后立即用于下一条指令</span></div></div>
    <div class="kpi"><div class="kpi-top"><span class="kpi-label">已停用</span><span class="kpi-icon ${disabled ? 'amber' : 'green'}"><svg class="ico"><use href="#i-power"/></svg></span></div><div class="kpi-value"><b>${disabled}</b><small>条</small></div><div class="kpi-sub"><span>停用后发这个词不再执行功能</span></div></div>
    <div class="kpi"><div class="kpi-top"><span class="kpi-label">配置更新时间</span><span class="kpi-icon blue"><svg class="ico"><use href="#i-clock"/></svg></span></div><div class="kpi-value"><b style="font-size:15px">${esc(d.updatedAt ? fmtTime(d.updatedAt) : '默认')}</b></div><div class="kpi-sub"><span>无需重启服务</span></div></div>`;
  $('rc-updated').textContent = d.updatedAt ? '最后保存 ' + fmtTime(d.updatedAt) : '当前全部是默认触发词';
  $('nav-rc-count').textContent = editable;
  $('rc-groups').innerHTML = groups.map(g => `
    <div class="rc-group">
      <div class="rc-group-head"><b>${esc(g.name)}</b><span>${esc(g.description || '')}</span></div>
      ${(g.commands || []).map(c => rcRow(g, c)).join('')}
    </div>`).join('');
  renderRobotMenus(d.menus || {});
}
function rcRow(group, c) {
  const aliases = (c.aliases || []).join('，');
  const scene = {private_admin:'管理员本人', private_user:'绑定用户本人', group:'群内 @机器人', plugin:'手机插件'}[group.key] || '';
  const readonly = !c.editable;
  return `<div class="rc-row" data-rc-id="${esc(c.id)}" data-editable="${c.editable ? 1 : 0}">
    <div>
      <div class="rc-cmd-title"><b>${esc(c.title)}</b>${c.numeric ? `<span class="rc-num">${esc(c.numeric)}</span>` : ''}<span class="rc-scene">${esc(scene)}</span>${readonly ? '<span class="rc-tag">插件固定</span>' : ''}</div>
      <div class="rc-cmd-desc">${esc(c.description || '')}${c.argsHint ? ' · 示例：' + esc(c.argsHint) : ''}<br>${esc(rcModeText(c.mode))}${c.scope === 'plugin' ? '' : ' · 回车/逗号分隔多个触发词'}</div>
    </div>
    ${readonly
      ? `<div class="rc-alias" style="display:flex;align-items:center;color:var(--muted)">${esc(aliases)}</div>`
      : `<input class="rc-alias" value="${esc(aliases)}" placeholder="至少一个触发词" maxlength="180">`}
    <label class="rc-toggle"><input type="checkbox" class="rc-enabled" ${c.enabled ? 'checked' : ''} ${readonly ? 'disabled' : ''}> 启用</label>
    ${readonly
      ? '<div class="rc-row-actions"><span class="subtitle">只读</span></div>'
      : `<div class="rc-row-actions"><button data-rc-reset="${esc(c.id)}">恢复默认</button></div>`}
  </div>`;
}
function rcCollect() {
  const commands = {};
  document.querySelectorAll('#rc-groups .rc-row[data-editable="1"]').forEach(row => {
    const id = row.dataset.rcId;
    const input = row.querySelector('.rc-alias');
    const enabled = row.querySelector('.rc-enabled');
    commands[id] = {
      aliases: String(input ? input.value : '').split(/[，,]/).map(x => x.trim()).filter(Boolean),
      enabled: !!(enabled && enabled.checked),
    };
  });
  return { commands };
}
function renderRobotMenus(menus) {
  const a = $('rc-menu-admin'), u = $('rc-menu-user');
  if (a) a.textContent = menus.admin || '—';
  if (u) u.textContent = menus.user || '—';
}
async function loadRobotCommands() {
  try { rcRender(await api('/admin/api/robot/commands')); }
  catch (e) { toast('机器人指令读取失败：' + e.message, true); }
}
async function rcSave() {
  const body = rcCollect();
  const res = $('rc-result');
  if (res) res.textContent = '保存中…';
  try {
    const d = await api('/admin/api/robot/commands', {method:'POST', body: JSON.stringify(body)});
    rcRender(d);
    toast(d.message || '已保存');
    if (res) res.textContent = '已保存，机器人下一条指令生效';
  } catch (e) {
    if (res) res.textContent = '';
    toast('保存失败：' + e.message, true);
  }
}
async function rcReset(id) {
  if (!confirm(id ? '恢复这条指令的默认触发词？' : '全部指令恢复默认触发词？')) return;
  try {
    const d = await api('/admin/api/robot/commands/reset', {method:'POST', body: JSON.stringify(id ? {id} : {})});
    rcRender(d);
    toast(d.message || '已恢复默认');
  } catch (e) { toast('恢复失败：' + e.message, true); }
}
function bindRobotCommands(){
  const refresh = $('rc-refresh'), save = $('rc-save'), save2 = $('rc-save-2'), resetAll = $('rc-reset-all');
  if (refresh) refresh.onclick = loadRobotCommands;
  if (save) save.onclick = rcSave;
  if (save2) save2.onclick = rcSave;
  if (resetAll) resetAll.onclick = () => rcReset('');
  const groups = $('rc-groups');
  if (groups) groups.onclick = (e) => {
    const btn = e.target.closest('[data-rc-reset]');
    if (btn) rcReset(btn.dataset.rcReset);
  };
}
