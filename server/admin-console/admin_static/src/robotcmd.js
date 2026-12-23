/* ============================================================
   机器人指令：场景 / 权限 / 触发词 / 执行功能
   ============================================================ */
STATE.robotCommands = null;
STATE.robotTab = 'robot';

STATE.wecomCommands = null;
function wcRow(c){
  const readonly = !c.editable;
  const aliases = (c.aliases || []).join('，');
  const modeText = c.mode === 'prefix' ? '前缀+电表户号' : (c.mode === 'code' ? '固定绑定码格式' : '整句匹配');
  return `<div class="rc-row" data-wc-id="${esc(c.id)}" data-editable="${c.editable ? 1 : 0}">
    <div>
      <div class="rc-cmd-title"><b>${esc(c.title)}</b><span class="rc-scene">${esc(c.scene || '')}</span>${readonly ? '<span class="rc-tag">格式固定</span>' : ''}</div>
      <div class="rc-cmd-desc">${esc(c.description || '')}${c.argsHint ? ' · 示例：' + esc(c.argsHint) : ''}<br>${modeText}${readonly ? '' : ' · 逗号分隔多个触发词'}</div>
    </div>
    ${readonly
      ? `<div class="rc-alias" style="display:flex;align-items:center;color:var(--muted)">${esc(aliases)}</div>`
      : `<input class="rc-alias wc-alias" value="${esc(aliases)}" placeholder="至少一个触发词" maxlength="240">`}
    <label class="rc-toggle"><input type="checkbox" class="wc-enabled" ${c.enabled ? 'checked' : ''}> 启用</label>
    <div class="rc-row-actions">${readonly ? '<span class="subtitle">不可改词</span>' : `<button data-wc-reset="${esc(c.id)}">恢复默认</button>`}</div>
  </div>`;
}
function renderWecomCommands(d){
  STATE.wecomCommands = d || STATE.wecomCommands;
  const box=$('wc-groups');
  if(!box || !STATE.wecomCommands) return;
  const commands = STATE.wecomCommands.commands || [];
  box.innerHTML = `<div class="rc-group"><div class="rc-group-head"><b>企业微信会话指令</b><span>开通、管理链接、电表直查和 BD 绑定</span></div>${commands.map(wcRow).join('')}</div>`;
}
function wcCollect(){
  const commands={};
  document.querySelectorAll('#wc-groups .rc-row').forEach(row=>{
    const id=row.dataset.wcId;
    const input=row.querySelector('.wc-alias');
    const enabled=row.querySelector('.wc-enabled');
    commands[id]={enabled:!!(enabled&&enabled.checked)};
    if(input) commands[id].aliases=input.value.split(/[，,]/).map(x=>x.trim()).filter(Boolean);
  });
  return {commands};
}
async function loadWecomCommands(){
  try{
    renderWecomCommands(await api('/admin/api/meter-invites/wecom-commands'));
  }catch(e){ toast('企业微信指令读取失败：'+e.message,true); }
}
async function wcSave(){
  const result=$('wc-result');
  if(result) result.textContent='保存中…';
  try{
    const d=await api('/admin/api/meter-invites/wecom-commands/save',{method:'POST',body:JSON.stringify(wcCollect())});
    renderWecomCommands(d);
    toast('企业微信指令已保存');
    if(result) result.textContent='已保存，下一条消息立即生效';
  }catch(e){
    if(result) result.textContent='';
    toast('保存失败：'+e.message,true);
  }
}
async function wcReset(id){
  if(!confirm(id?'恢复这条企业微信指令的默认触发词？':'全部企业微信指令恢复默认触发词？')) return;
  try{
    const d=await api('/admin/api/meter-invites/wecom-commands/reset',{method:'POST',body:JSON.stringify(id?{id}:{})});
    renderWecomCommands(d);
    toast('已恢复默认');
  }catch(e){ toast('恢复失败：'+e.message,true); }
}
function bindWecomCommands(){
  $('wc-save')?.addEventListener('click',wcSave);
  $('wc-refresh')?.addEventListener('click',loadWecomCommands);
  $('wc-reset-all')?.addEventListener('click',()=>wcReset(''));
  $('wc-groups')?.addEventListener('click',e=>{
    const btn=e.target.closest('[data-wc-reset]');
    if(btn) wcReset(btn.dataset.wcReset);
  });
}
function switchRobotTab(name){
  const key=name==='wecom'?'wecom':'robot';
  STATE.robotTab=key;
  document.querySelectorAll('#rc-tabs [data-rc-tab]').forEach(b=>b.classList.toggle('on',b.dataset.rcTab===key));
  $('rc-pane-robot')?.classList.toggle('hidden',key!=='robot');
  $('rc-pane-wecom')?.classList.toggle('hidden',key!=='wecom');
  if(key==='wecom' && !STATE.wecomCommands) loadWecomCommands();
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
  bindWecomCommands();
  const refresh = $('rc-refresh'), save = $('rc-save'), save2 = $('rc-save-2'), resetAll = $('rc-reset-all');
  if (refresh) refresh.onclick = () => STATE.robotTab === 'wecom' ? loadWecomCommands() : loadRobotCommands();
  if (save) save.onclick = () => STATE.robotTab === 'wecom' ? wcSave() : rcSave();
  if (save2) save2.onclick = rcSave;
  if (resetAll) resetAll.onclick = () => STATE.robotTab === 'wecom' ? wcReset('') : rcReset('');
  const groups = $('rc-groups');
  if (groups) groups.onclick = (e) => {
    const btn = e.target.closest('[data-rc-reset]');
    if (btn) rcReset(btn.dataset.rcReset);
  };
}
