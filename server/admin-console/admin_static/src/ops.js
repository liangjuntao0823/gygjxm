/* ============================================================
   提醒中心 / 数据备份 / 远程配置 / 获客分享 / 初始化
   ============================================================ */

/* ---------- 经营 / 待办 ---------- */
const BOARD_STATUS={pending:'未到点',due:'待发送',sent:'已发送',failed:'发送失败'};
async function loadBoard(module){
  const prefix=module==='business'?'business':'todo';
  let d;
  try{d=await api('/admin/api/push/reminders?module='+module)}catch(e){toast('提醒读取失败：'+e.message,true);return}
  if(!d.ok){$(prefix+'-summary').innerHTML=`<div class="empty">${esc(d.error||'读取失败')}</div>`;return}
  const s=d.summary||{};
  $(prefix+'-summary').innerHTML=[
    ['待发送',s.due||0,'i-bell'],['未到点',s.upcoming||0,'i-clock'],['已发送',s.sent||0,'i-check-circle'],['合计',s.total||0,'i-list']
  ].map(([l,n,icon],idx)=>`<div class="kpi"><div class="kpi-top"><span class="kpi-label">${l}</span><span class="kpi-icon ${idx===0?'amber':idx===2?'green':''}"><svg class="ico"><use href="#${icon}"/></svg></span></div><div class="kpi-value"><b>${n}</b><small>条</small></div></div>`).join('');
  const rows=(d.items||[]).map(x=>{
    const st=x.status==='sent'?'<span class="tag g">已发送</span>':x.status==='due'?'<span class="tag a">待发送</span>':x.status==='failed'?'<span class="tag r">发送失败</span>':'<span class="tag gray">未到点</span>';
    return `<tr><td>${esc(x.username||'—')}</td><td>${esc(x.title||'')}</td><td>${esc((x.body||'').slice(0,80))}</td><td>${esc(x.dueText||'—')}</td><td>${st}</td></tr>`;
  }).join('')||`<tr><td colspan="5"><div class="empty"><svg class="ico"><use href="#i-check-circle"/></svg><div>还没有${module==='business'?'经营':'待办'}提醒</div></div></td></tr>`;
  $(prefix+'-table').querySelector('tbody').innerHTML=rows;
}
function switchBoard(module){
  STATE.remindersBoard=module;
  document.querySelectorAll('.nav-item[data-tab="reminders"]').forEach(b=>b.classList.toggle('active',b.dataset.board===module));
  const isTodo=module==='todo';
  const rt=$('reminders-title'), rs=$('reminders-sub');
  if(rt)rt.textContent=isTodo?'待办事项':'经营提醒';
  if(rs)rs.textContent=isTodo?'App 上报的到点提醒，到点后由推送中心发送':'收租、租期与包租付租，到点后由推送中心发送';
  $('board-business').classList.toggle('hidden',isTodo);
  $('board-todo').classList.toggle('hidden',!isTodo);
  if(STATE.currentTab==='reminders'){
    $('page-title').textContent=isTodo?'业务 / 待办事项':'业务 / 经营提醒';
    $('page-sub').textContent='公寓管家 · 管理后台';
  }
  loadBoard(module);
}
$('reminders-refresh').onclick=()=>loadBoard(STATE.remindersBoard);
$('business-refresh').onclick=()=>loadBoard('business');
$('todo-refresh').onclick=()=>loadBoard('todo');

/* ---------- 数据备份 ---------- */
async function loadBackup(){
  let d;
  try{d=await api('/admin/api/backup/list')}catch(e){toast('备份读取失败：'+e.message,true);return}
  STATE.backup=d;
  const live=d.liveStats||{};
  $('backup-summary').innerHTML=`
    <div class="kpi"><div class="kpi-top"><span class="kpi-label">备份文件</span><span class="kpi-icon"><svg class="ico"><use href="#i-database"/></svg></span></div><div class="kpi-value"><b>${(d.items||[]).length}</b><small>份</small></div></div>
    <div class="kpi"><div class="kpi-top"><span class="kpi-label">当前主库</span><span class="kpi-icon green"><svg class="ico"><use href="#i-server"/></svg></span></div><div class="kpi-value"><b>${fmtSize(d.liveSize)}</b></div></div>
    <div class="kpi"><div class="kpi-top"><span class="kpi-label">主库总行数</span><span class="kpi-icon purple"><svg class="ico"><use href="#i-list"/></svg></span></div><div class="kpi-value"><b>${live.totalRows||0}</b><small>行</small></div></div>
    <div class="kpi"><div class="kpi-top"><span class="kpi-label">主库房源数</span><span class="kpi-icon amber"><svg class="ico"><use href="#i-home"/></svg></span></div><div class="kpi-value"><b>${(live.tables&&live.tables.houses)||0}</b><small>套</small></div></div>`;
  const rows=(d.items||[]).map(it=>{
    const st=it.stats||{},tb=st.tables||{};
    const content=`房源 ${tb.houses||0} · 账本 ${tb.ledger_events||0} · 媒体引用 ${tb.media_refs||0} · 审计 ${tb.house_audit_log||0} · 总行 ${st.totalRows||0}`;
    return `<tr><td><code>${esc(it.name)}</code></td><td>${esc(it.date)}</td><td>${fmtSize(it.size)}</td><td class="muted">${content}</td>
      <td><div class="row-actions"><a class="row-btn" href="/admin/api/backup/download/${encodeURIComponent(it.name)}">下载</a><button class="row-btn" onclick="backupRestore('${esc(it.name)}')">还原</button><button class="row-btn danger" onclick="backupDelete('${esc(it.name)}')">删除</button></div></td></tr>`;
  }).join('')||'<tr><td colspan="5"><div class="empty"><svg class="ico"><use href="#i-database"/></svg><div>还没有备份，点“立即备份”生成一份</div></div></td></tr>';
  $('backup-table').querySelector('tbody').innerHTML=rows;
  $('backup-create').onclick=backupCreate;$('backup-refresh').onclick=loadBackup;
}
async function backupCreate(){
  const d=await api('/admin/api/backup/create',{method:'POST'});
  if(d.ok){toast('已生成备份：'+d.item.name);loadBackup()}else toast(d.error||'备份失败',true);
}
function backupRestore(name){
  openModal(`<h2>还原数据库</h2>
    <div class="wizard"><span class="wizard-step on"><i>1</i>选择备份</span><span class="wizard-line"></span><span class="wizard-step on"><i>2</i>确认风险</span><span class="wizard-line"></span><span class="wizard-step"><i>3</i>执行还原</span></div>
    <p>将用 <code>${esc(name)}</code> 覆盖当前主库。还原前会自动把当前库备份为 <code>manual-before-restore</code>。确定继续？</p>
    <div class="hint-box" style="margin-top:10px">还原期间后台会短暂重启相关服务；正在写入的 App 请求可能失败，稍后重试即可。</div>
    <div class="field" style="margin-top:12px"><label>输入“涛”确认管理员身份</label><input id="m-actor" value="" placeholder="请输入：涛"></div>
    <div class="row"><button class="btn danger" id="m-ok">确认还原</button><button class="btn ghost" onclick="closeModal()">取消</button></div>`,async()=>{
    const actor=($('m-actor')?.value||'').trim();
    if(actor!=='涛'){toast('请输入管理员名“涛”',true);return}
    const d=await api('/admin/api/backup/restore/'+encodeURIComponent(name),{method:'POST',body:JSON.stringify({actor})});
    if(d.ok){toast('已还原，安全备份：'+(d.safety||''));closeModal();loadBackup()}else toast(d.error||'还原失败',true);
  });
}
async function backupDelete(name){
  if(!await uiConfirm('删除备份 '+name+'？',{okText:'删除备份'}))return;
  const d=await api('/admin/api/backup/delete/'+encodeURIComponent(name),{method:'POST'});
  if(d.ok){toast('已删除');loadBackup()}else toast('删除失败',true);
}
async function loadBackupNotify(){
  const d=await api('/admin/api/push/backup-notify');
  if(!d.ok)return;
  const s=d.settings||{};
  $('backup-notify-enabled').checked=!!s.enabled;
  $('backup-title').value=s.title||'';
  $('backup-body').value=s.body||'';
  const tokens=new Set(s.userTokens||[]);
  (STATE.push?.users||[]).forEach((u,i)=>{const el=$('backup-user-'+i);if(el)el.checked=tokens.has(u.userToken)});
}
async function saveBackupNotify(){
  const tokens=[];(STATE.push?.users||[]).forEach((u,i)=>{const el=$('backup-user-'+i);if(el&&el.checked)tokens.push(u.userToken)});
  const d=await api('/admin/api/push/backup-notify',{method:'POST',body:JSON.stringify({enabled:$('backup-notify-enabled').checked,userTokens:tokens,title:$('backup-title').value.trim(),body:$('backup-body').value.trim()})});
  if(d.ok){toast('备份通知设置已保存');$('backup-notify-status').textContent='已保存';loadBackupNotify()}else toast(d.error||'保存失败',true);
}
async function testBackupNotify(){
  const d=await api('/admin/api/push/backup-notify/test',{method:'POST'});
  const txt=d.ok?`已发管理员 ${d.sent||0}/${d.total||0} 人`:(d.reason==='no_admin'?'推送中心没有管理员账号':(d.reason==='disabled'?'未启用，先保存设置':(d.reason==='no_recipient'?'未选择接收人':(d.error||d.reason||'发送失败'))));
  $('backup-notify-status').textContent=txt;toast(txt,!d.ok);
}
$('backup-notify-save').onclick=saveBackupNotify;
$('backup-notify-test').onclick=testBackupNotify;

/* ---------- 远程配置 ---------- */
function parseLines(text,type='string'){
  const out={};
  String(text||'').split(/\r?\n/).forEach(line=>{
    line=line.trim();if(!line)return;
    const i=line.indexOf('=');if(i<0)throw new Error('这一行缺少等号：'+line);
    const k=line.slice(0,i).trim(),v=line.slice(i+1).trim();
    if(!k)throw new Error('这一行缺少 key：'+line);
    if(type==='bool'){
      if(!/^(true|false|1|0)$/i.test(v))throw new Error(`${k} 只能是 true/false`);
      out[k]=/^(true|1)$/i.test(v);
    }else if(type==='number'){
      const n=Number(v);if(!Number.isFinite(n))throw new Error(`${k} 不是数字`);
      out[k]=n;
    }else out[k]=v;
  });
  return out;
}
function linesFrom(obj,type='string'){
  return Object.entries(obj||{}).map(([k,v])=>`${k}=${type==='bool'?(v?'true':'false'):v}`).join('\n');
}
function configToForm(c){
  c=c||{};
  $('cfg-ann-enabled').checked=!!(c.announcement&&c.announcement.enabled);
  $('cfg-ann-text').value=(c.announcement&&c.announcement.text)||'';
  $('cfg-ann-link').value=(c.announcement&&c.announcement.link)||'';
  $('cfg-min-version').value=c.minimumVersion||'';
  $('cfg-version').value=c.version??0;
  const u=c.update||{};
  $('cfg-upd-version').value=u.latestVersion||'';
  $('cfg-upd-build').value=u.latestBuild??'';
  $('cfg-upd-released').value=u.releasedAt||'';
  $('cfg-upd-size').value=u.sizeBytes??'';
  $('cfg-upd-object').value=u.objectKey||'';
  $('cfg-upd-url').value=u.downloadURL||'';
  $('cfg-upd-page').value=u.installPageURL||'';
  $('cfg-upd-sha').value=u.sha256||'';
  $('cfg-upd-notes').value=(u.notes||[]).join('\n');
  $('cfg-features').value=linesFrom(c.features,'bool');
  $('cfg-params').value=linesFrom(c.params,'number');
  $('cfg-tips').value=linesFrom(c.tips,'string');
  $('cfg-help').value=linesFrom(c.helpTexts,'string');
}
function collectConfig(){
  const c=JSON.parse(JSON.stringify(STATE.config||{}));
  c.announcement={enabled:$('cfg-ann-enabled').checked,text:$('cfg-ann-text').value.trim(),link:$('cfg-ann-link').value.trim()||null};
  c.minimumVersion=$('cfg-min-version').value.trim();
  c.version=parseInt($('cfg-version').value||'0',10)||0;
  const upd={};
  const put=(k,v)=>{if(v!==''&&v!==null&&v!==undefined)upd[k]=v};
  put('latestVersion',$('cfg-upd-version').value.trim());
  if($('cfg-upd-build').value!=='')upd.latestBuild=parseInt($('cfg-upd-build').value,10);
  put('releasedAt',$('cfg-upd-released').value.trim());
  if($('cfg-upd-size').value!=='')upd.sizeBytes=parseInt($('cfg-upd-size').value,10);
  put('objectKey',$('cfg-upd-object').value.trim());
  put('downloadURL',$('cfg-upd-url').value.trim());
  put('installPageURL',$('cfg-upd-page').value.trim());
  put('sha256',$('cfg-upd-sha').value.trim());
  const notes=$('cfg-upd-notes').value.split(/\r?\n/).map(x=>x.trim()).filter(Boolean);if(notes.length)upd.notes=notes;
  if(Object.keys(upd).length)c.update=upd;else delete c.update;
  c.features=parseLines($('cfg-features').value,'bool');
  c.params=parseLines($('cfg-params').value,'number');
  c.tips=parseLines($('cfg-tips').value,'string');
  c.helpTexts=parseLines($('cfg-help').value,'string');
  if(upd.latestBuild!==undefined&&(!Number.isInteger(upd.latestBuild)||upd.latestBuild<0))throw new Error('构建号必须是非负整数');
  if(upd.sizeBytes!==undefined&&(!Number.isInteger(upd.sizeBytes)||upd.sizeBytes<0))throw new Error('包大小必须是非负整数');
  if(upd.sha256&&!/^[a-fA-F0-9]{64}$/.test(upd.sha256))throw new Error('SHA256 必须是 64 位十六进制');
  return c;
}
function configDiff(oldC,newC){
  const keys=['announcement','minimumVersion','version','update','features','params','tips','helpTexts','changelog','aiModels'];
  return keys.filter(k=>JSON.stringify(oldC?.[k])!==JSON.stringify(newC?.[k])).map(k=>({key:k,old:oldC?.[k],new:newC?.[k]}));
}
function summarizeDiff(v){
  if(v===undefined)return '（删除）';
  if(v===null)return 'null';
  if(typeof v==='object')return JSON.stringify(v).slice(0,160)+(JSON.stringify(v).length>160?'…':'');
  return String(v).slice(0,160);
}
function renderConfigDiff(diff){
  if(!diff.length){$('cfg-diff').innerHTML='<div class="hint-box">没有变更</div>';return}
  $('cfg-diff').innerHTML=`<div class="diff-list">${diff.map(d=>`<div class="diff-item"><code>${esc(d.key)}</code><span>${esc(summarizeDiff(d.old))} → <b>${esc(summarizeDiff(d.new))}</b></span></div>`).join('')}</div>`;
}
async function saveConfigObject(obj){
  const diff=configDiff(STATE.config||{},obj);
  renderConfigDiff(diff);
  if(!diff.length){toast('配置没有变更');return}
  if(!await uiConfirm(`将修改 ${diff.length} 个配置块：${diff.map(d=>d.key).join('、')}\n\n保存后 App 启动/刷新即生效。`,{okText:'保存并生效'}))return;
  const r=await api('/admin/api/config',{method:'PUT',body:JSON.stringify(obj)});
  if(r.ok){
    try{localStorage.setItem('admin.config.previous',JSON.stringify(STATE.config||{}))}catch(e){}
    STATE.config=r.config||obj;configToForm(STATE.config);
    $('cfg-json').value=JSON.stringify(STATE.config,null,2);
    $('cfg-msg').textContent='已保存并生效 · '+new Date().toLocaleTimeString();
    toast('配置已保存并生效');
  }else{$('cfg-msg').textContent='保存失败：'+(r.error||'');toast('保存失败：'+(r.error||''),true)}
}
async function loadConfig(){
  $('cfg-msg').textContent='加载中…';
  try{
    const d=await api('/admin/api/config');
    STATE.config=d.config||{};
    configToForm(STATE.config);
    $('cfg-json').value=JSON.stringify(STATE.config,null,2);
    $('cfg-msg').textContent='已加载服务器配置';
    renderConfigDiff([]);
  }catch(e){$('cfg-msg').textContent='加载失败：'+e.message}
}
function switchConfigMode(mode){
  document.querySelectorAll('#cfg-mode button').forEach(b=>b.classList.toggle('on',b.dataset.mode===mode));
  $('cfg-form').classList.toggle('hidden',mode!=='form');
  $('cfg-json-wrap').classList.toggle('hidden',mode!=='json');
  STATE.configMode=mode;
}
document.querySelectorAll('#cfg-mode button').forEach(b=>b.onclick=()=>switchConfigMode(b.dataset.mode));
$('cfg-load').onclick=loadConfig;
$('cfg-save').onclick=async()=>{
  try{
    let obj;
    if(STATE.configMode==='json'){
      obj=JSON.parse($('cfg-json').value||'{}');
      if(!obj||typeof obj!=='object'||Array.isArray(obj))throw new Error('配置必须是 JSON 对象');
    }else obj=collectConfig();
    await saveConfigObject(obj);
  }catch(e){$('cfg-msg').textContent='校验失败：'+e.message;toast('校验失败：'+e.message,true)}
};
$('cfg-rollback').onclick=async()=>{
  let prev;
  try{prev=JSON.parse(localStorage.getItem('admin.config.previous')||'null')}catch(e){}
  if(!prev){toast('没有可回滚的上一版（本机只保留最近一次保存前配置）',true);return}
  if(!await uiConfirm('回滚到上一次保存前的配置？\n\n只会覆盖远程配置，不会动房源数据。',{okText:'回滚'}))return;
  const r=await api('/admin/api/config',{method:'PUT',body:JSON.stringify(prev)});
  if(r.ok){STATE.config=r.config||prev;configToForm(STATE.config);$('cfg-json').value=JSON.stringify(STATE.config,null,2);$('cfg-msg').textContent='已回滚';toast('已回滚上一版')}else toast('回滚失败：'+(r.error||''),true);
};

/* ---------- 获客 / 分享 ---------- */
const INSIGHT_KIND_LABELS={single:'单房分享',collection:'合集分享',list:'公开选房页'};
const INSIGHT_MODE_LABELS={
  masked:'脱敏展示',full:'完整展示',single:'单房页（旧埋点）',
  collection:'合集页（旧埋点）',list:'选房页（旧埋点）',rooms:'选房页（旧埋点）',
  unknown:'未识别'
};
function insightOwnerQuery(){
  const owner=STATE.insightOwner||'';
  return owner?('&owner='+encodeURIComponent(owner)):'';
}
async function loadInsightOwners(){
  if(STATE.insightOwnersLoaded)return;
  try{
    const d=await api('/admin/api/house/users');
    STATE.insightOwners=(d.owners||[]).filter(o=>o.houseAccess!==false);
  }catch(e){
    STATE.insightOwners=[];
  }
  STATE.insightOwnersLoaded=true;
  if(STATE.insightOwner && !(STATE.insightOwners||[]).some(o=>o.ownerKey===STATE.insightOwner)){
    STATE.insightOwner='';
  }
  renderInsightOwnerTabs();
}
function renderInsightOwnerTabs(){
  const box=$('insight-user-tabs');
  if(!box)return;
  const owners=[{ownerKey:'',ownerName:'全部用户'},...(STATE.insightOwners||[])];
  box.innerHTML=owners.map(o=>{
    const active=(STATE.insightOwner||'')===(o.ownerKey||'');
    const name=o.ownerName||o.name||'未命名用户';
    return `<button type="button" class="admin-tab${active?' on':''}" data-owner="${esc(o.ownerKey||'')}">${esc(name)}</button>`;
  }).join('');
  box.querySelectorAll('button[data-owner]').forEach(btn=>{
    btn.onclick=()=>{
      STATE.insightOwner=btn.dataset.owner||'';
      renderInsightOwnerTabs();
      loadInsight();
    };
  });
}
function insightExpiry(r){
  if(r.revoked)return '<span class="tag r">已停用</span>';
  if(!r.expiresAt)return '长期有效';
  const d=new Date(Number(r.expiresAt)*1000);
  if(Number.isNaN(d.getTime()))return '—';
  const expired=d.getTime()<Date.now();
  const text=`${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,'0')}-${String(d.getDate()).padStart(2,'0')} ${String(d.getHours()).padStart(2,'0')}:${String(d.getMinutes()).padStart(2,'0')}`;
  return expired?`<span class="tag gray">已过期</span><div class="muted tiny">${text}</div>`:text;
}
function insightRoomText(r){
  const keys=r.roomKeys||[];
  if(keys.length>1)return `${keys.length} 套：${keys.slice(0,3).map(esc).join('、')}${keys.length>3?' 等':''}`;
  return esc(r.roomKey||keys[0]||'—');
}
async function loadInsight(){
  await loadInsightOwners();
  const days=$('insight-days').value||30;
  $('insight-range-label').textContent='近 '+days+' 天';
  const q=insightOwnerQuery();
  let st,sh,ips;
  try{
    [st,sh,ips]=await Promise.all([
      api('/admin/api/share-stats?days='+days+q),
      api('/admin/api/share-records?limit=200'+q),
      api('/admin/api/share-ips?days='+days+q)
    ]);
  }catch(e){toast('分享数据读取失败：'+e.message,true);return}
  if(!st.ok)return;
  const ownerName=STATE.insightOwner?((STATE.insightOwners||[]).find(o=>o.ownerKey===STATE.insightOwner)||{}).ownerName:'全部用户';
  $('insight-stats').innerHTML=`
    <div class="kpi"><div class="kpi-top"><span class="kpi-label">当前范围</span><span class="kpi-icon"><svg class="ico"><use href="#i-users"/></svg></span></div><div class="kpi-value"><b style="font-size:22px">${esc(ownerName||'全部用户')}</b></div></div>
    <div class="kpi"><div class="kpi-top"><span class="kpi-label">页面打开</span><span class="kpi-icon"><svg class="ico"><use href="#i-eye"/></svg></span></div><div class="kpi-value"><b>${st.visits||0}</b><small>次</small></div></div>
    <div class="kpi"><div class="kpi-top"><span class="kpi-label">房源点击</span><span class="kpi-icon green"><svg class="ico"><use href="#i-share"/></svg></span></div><div class="kpi-value"><b>${st.clicks||0}</b><small>次</small></div></div>
    <div class="kpi"><div class="kpi-top"><span class="kpi-label">估算访客</span><span class="kpi-icon purple"><svg class="ico"><use href="#i-users"/></svg></span></div><div class="kpi-value"><b>${st.visitors||0}</b><small>人</small></div></div>
    <div class="kpi"><div class="kpi-top"><span class="kpi-label">新建分享</span><span class="kpi-icon amber"><svg class="ico"><use href="#i-list"/></svg></span></div><div class="kpi-value"><b>${st.shares||0}</b><small>条</small></div></div>`;
  const daily=st.daily||[];
  const max=Math.max(1,...daily.map(x=>Number(x.visits||0)));
  $('insight-chart').innerHTML=daily.length?daily.map((x,i)=>`<div class="bar-col" title="${esc(x.date)}：${x.visits} 次"><i style="height:${Math.max(2,Math.round(Number(x.visits||0)/max*100))}%"></i><span>${i%5===0?esc(String(x.date||'').slice(5)):''}</span></div>`).join(''):'<div class="empty" style="width:100%">暂无访问数据</div>';
  $('insight-daily').querySelector('tbody').innerHTML=daily.map(x=>`<tr><td>${esc(x.date)}</td><td>${x.visits}</td></tr>`).join('')||'<tr><td colspan="2"><div class="empty">暂无数据</div></td></tr>';
  $('insight-modes').querySelector('tbody').innerHTML=(st.modes||[]).map(x=>`<tr><td>${esc(INSIGHT_MODE_LABELS[x.mode]||x.mode)}</td><td>${x.visits}</td></tr>`).join('')||'<tr><td colspan="2"><div class="empty">暂无数据</div></td></tr>';
  $('insight-refs').querySelector('tbody').innerHTML=(st.refs||[]).map(x=>`<tr><td>${esc(x.ref)}</td><td>${x.visits}</td></tr>`).join('')||'<tr><td colspan="2"><div class="empty">暂无数据</div></td></tr>';
  const ranking=st.roomRanking||[];
  const pageViews=st.pageViews||[];
  $('insight-room-note').innerHTML=pageViews.length
    ? `另有聚合页整组打开：${pageViews.map(x=>`${esc(x.label||x.roomKey||'页面')} <b>${x.views||0}</b> 次`).join('；')}。旧版整页打开无法还原到具体房源；新版访客点击具体房源卡片后，会进入下方排名。`
    : '新版访客点击具体房源卡片后，会进入下方排名。';
  $('insight-rooms').querySelector('tbody').innerHTML=ranking.map((x,i)=>`<tr><td><b>${i+1}</b></td><td>${esc(x.label||x.roomKey||'—')}${x.layout?`<div class="muted tiny">${esc(x.layout)}${x.price?(' · ¥'+x.price):''}</div>`:''}</td><td>${x.views||0}</td><td>${x.clicks||0}</td><td><b>${x.total||0}</b></td></tr>`).join('')||'<tr><td colspan="5"><div class="empty">暂无具体房源访问/点击；合集页和选房页的聚合打开显示在上方说明中</div></td></tr>';
  const ipItems=(ips&&ips.items)||[];
  $('insight-ips').querySelector('tbody').innerHTML=ipItems.map(x=>{
    const device=[x.device,x.os,x.browser].filter(Boolean).map(esc).join(' · ')||'未知设备';
    const roomText=(x.rooms||[]).map(r=>`${esc(r.label||r.roomKey||'未识别')} 打开${r.views||0}/点击${r.clicks||0}`).join('；')||'仅打开页面';
    const wx=x.isWechat?'<span class="tag g">微信</span>':'<span class="tag gray">非微信</span>';
    return `<tr><td class="nowrap">${fmtTime(x.lastAt)}<div class="muted tiny">首次 ${fmtTime(x.firstAt)}</div></td><td><b>${esc(x.ipLabel||'—')}</b></td><td>${device}</td><td>${wx}</td><td>${x.visits||0} / ${x.clicks||0}</td><td class="ip-room-cell">${roomText}</td></tr>`;
  }).join('')||'<tr><td colspan="6"><div class="empty">当前时间范围内暂无访问 IP</div></td></tr>';
  $('insight-shares').querySelector('tbody').innerHTML=(sh.records||[]).map(r=>{
    const kind=INSIGHT_KIND_LABELS[r.kind]||r.kind||'分享';
    const mode=r.mode==='full'?'完整展示':'脱敏展示';
    const expired=!!r.expiresAt&&Number(r.expiresAt)*1000<Date.now();
    const status=r.revoked?'<span class="tag r">已停用</span>':(expired?'<span class="tag gray">已过期</span>':'<span class="tag g">有效</span>');
    let action;
    if(r.revoked&&!expired){
      action=`<button class="row-btn" onclick="enableInsightShare(${Number(r.id)})">重新启用</button>`;
    }else if(!r.revoked&&!expired){
      action=`<button class="row-btn danger" onclick="revokeInsightShare(${Number(r.id)})">停用</button>`;
    }else if(r.revoked){
      action='<button class="row-btn" disabled>已停用/过期</button>';
    }else{
      action='<button class="row-btn" disabled>已过期</button>';
    }
    return `<tr><td class="nowrap">${fmtTime(r.ts)}</td><td>${esc(kind)}</td><td>${esc(mode)}</td><td>${insightRoomText(r)}</td><td><b>${r.visitCount||0}</b></td><td>${r.clickCount||0}</td><td>${esc(r.operator||'—')}</td><td>${insightExpiry(r)}</td><td>${status}</td><td><div class="row-actions">${action}</div></td></tr>`;
  }).join('')||'<tr><td colspan="10"><div class="empty">暂无分享记录</div></td></tr>';
}
async function revokeInsightShare(id){
  if(!id)return;
  if(!await uiConfirm('确定停用这条分享链接？停用后，已发出的旧链接会立即无法打开。',{okText:'确认停用'}))return;
  try{
    const d=await api('/admin/api/share-records/'+encodeURIComponent(id)+'/revoke',{
      method:'POST',body:JSON.stringify({owner:STATE.insightOwner||''})
    });
    if(d.ok){toast('分享链接已停用');loadInsight()}else toast(d.error||'停用失败',true);
  }catch(e){toast('停用失败：'+e.message,true)}
}
async function enableInsightShare(id){
  if(!id)return;
  if(!await uiConfirm('确定重新启用这条分享链接？\n原链接仍在有效期内时可继续打开；如果已经过期，需要重新生成分享链接。',{okText:'重新启用'}))return;
  try{
    const d=await api('/admin/api/share-records/'+encodeURIComponent(id)+'/enable',{
      method:'POST',body:JSON.stringify({owner:STATE.insightOwner||''})
    });
    if(d.ok){toast('分享链接已重新启用');loadInsight()}else toast(d.error||'启用失败',true);
  }catch(e){toast('启用失败：'+e.message,true)}
}
$('insight-refresh').onclick=loadInsight;
$('insight-days').onchange=loadInsight;

/* ---------- 启动 ---------- */
boot();
