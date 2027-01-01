/* ============================================================
   订阅管理：板块主/备通道、接收人、系统子事件、逐人可达性、投递
   ============================================================ */
const SUBS_MODULES=[
  {key:'system',name:'系统通知',desc:'机器人、磁盘、备份、管理员通知和后台安全事件'},
  {key:'meter',name:'电表值守',desc:'低电量、拉闸、恢复、轮询异常'},
  {key:'house',name:'房源动态',desc:'新增、编辑、删除、改房号；机器人主、企微备'},
  {key:'todo',name:'待办提醒',desc:'待办到点提醒'},
  {key:'business',name:'经营提醒',desc:'收租、租期到期、包租付租'},
];
const SUBS_CHANNELS=[['robot','微信机器人'],['wecom','企业微信'],['bark','BARK'],['wechat','微信公众号']];
const SUBS_SYSTEM_EVENTS=[
  ['robot_offline','机器人掉线','插件超过阈值没拉队列；默认排除机器人通道'],
  ['robot_online','机器人恢复','掉线后重新拉队列；默认排除机器人通道'],
  ['disk_low','磁盘余量不足','服务器磁盘低于阈值'],
  ['backup_failed','数据库备份失败','每日备份或手动备份失败'],
  ['backup','备份完成','每日/手动备份成功，默认沿用旧备份接收人'],
  ['admin_custom','管理员自定义通知','后台手动发给管理员的系统级通知'],
  ['admin_login_success','后台登录成功','管理员登录后台成功；可按需关闭'],
  ['admin_login_failed','后台登录失败','密码错误、尝试过多或可疑来源登录失败'],
  ['admin_password_changed','后台密码修改','后台登录密码被修改'],
  ['admin_access_code_rotated','接入码轮换','只读接入码或电表接入码被轮换'],
  ['readonly_token_changed','只读令牌变更','只读令牌创建、停用或删除'],
  ['backup_downloaded','数据库备份下载','后台下载数据库备份文件'],
  ['backup_restored','数据库备份还原','使用备份还原数据库'],
  ['backup_deleted','数据库备份删除','删除数据库备份文件'],
  ['data_exported','后台数据导出','导出电表、房源等后台数据'],
  ['admin_unauthorized','未授权访问后台接口','写操作、备份导出或令牌列表的未登录/越权访问'],
  ['ip_banned','后台手动封禁 IP','后台、微信机器人或企业微信手动封禁 IP'],
  ['ip_unbanned','后台解除 IP 封禁','后台、微信机器人或企业微信解除 IP 封禁'],
  ['ssh_bruteforce','SSH 爆破尝试','10 分钟内同一 IP 多次 SSH 认证失败'],
  ['ssh_auto_banned','SSH 爆破自动封禁','达到自动封禁规则后，系统自动封禁来源 IP'],
  ['ssh_password_login','SSH 密码或 root 登录','检测到 SSH 密码登录，或 root 用户登录成功'],
  ['sensitive_file_download','敏感文件下载','Nginx 记录到数据库、备份、压缩包等敏感文件下载成功'],
  ['web_scan_detected','网站扫描或接口爆破','大量 403/404 扫描，或后台接口连续未授权访问'],
];
function subsUserRows(){return (STATE.push&&STATE.push.users)||[]}
function subsName(k){if(k==='mahjong')return '麻将通知';const m=SUBS_MODULES.find(x=>x.key===k);return m?m.name:k}
function subsChannelName(k){const c=SUBS_CHANNELS.find(x=>x[0]===k);return c?c[1]:'未设置'}
function subsSettings(){
  const s=(STATE.pushSettings&&STATE.pushSettings.settings)||{};
  return s.subscriptions||{enabled:true,modules:{}};
}
function subsRow(k){
  const subs=subsSettings();
  return (subs.modules&&subs.modules[k])||{primary:'',backup:'',recipients:{mode:'all',tokens:[]},events:{}};
}
function subsRecipientCount(row){
  const users=subsUserRows(),mode=(row.recipients||{}).mode||'all',tokens=(row.recipients||{}).tokens||[];
  if(mode==='admins')return users.filter(u=>u.role==='admin').length;
  if(mode==='custom')return tokens.filter(t=>users.some(u=>u.userToken===t)).length;
  return users.filter(u=>u.pushEnabled!==false).length;
}
function subsChannelState(ch){
  const d=STATE.push||{},c=d.channels||{};
  if(ch==='robot'){
    const r=c.robot||{};
    if(!r.enabled)return{txt:'通道关闭',tone:'gray'};
    if(!r.tokenConfigured)return{txt:'未配置令牌',tone:'red'};
    return r.online?{txt:'在线',tone:'green'}:{txt:'掉线',tone:'red'};
  }
  const h=c[ch]||{};
  if(Number(h.unhealthy||0)>0)return{txt:`${h.unhealthy} 人异常`,tone:'red'};
  if(Number(h.healthy||0)>0)return{txt:`${h.healthy} 人通畅`,tone:'green'};
  return{txt:'未配置',tone:'gray'};
}
const SUBS_SKIPPED_STATUSES=['not_in_recipients','user_disabled','module_subscription_disabled',
  'event_subscription_disabled','channel_disabled','module_disabled','push_disabled',
  'no_device','module_access_denied','route_unavailable'];
function subsDeliveryStatusText(s){
  const k=String(s||'');
  if(k==='sent'||k==='partial'||k==='ok'||k==='wecom'||k==='wechat')return '已送达';
  if(k==='fallback')return '已走备选';
  if(k==='failed')return '未送达';
  if(k==='pending'||k==='claimed'||k==='queued')return '待领取';
  return k||'—';
}
function subsReasonText(k){
  const m={
    '':'可达',
    push_disabled:'用户推送总权限关闭',
    excluded_by_event:'事件设置排除此通道',
    channel_cap_legacy:'旧通道开关拦截',
    bark_disabled:'BARK 总开关关闭',
    bark_module_off:'BARK 板块开关关闭',
    no_device:'没有可用设备',
    wechat_module_off:'公众号板块开关关闭',
    wechat_not_configured:'公众号未配置',
    wecom_not_ready:'企微未绑定/未开启',
    robot_disabled:'机器人通道关闭',
    robot_no_target:'机器人没有群或绑定目标',
    robot_token_not_configured:'机器人未配置令牌',
    robot_never_pulled:'机器人从未拉取',
    robot_offline:'机器人离线',
    bad_channel:'通道无效',
    subscription_missing:'订阅行不存在',
    no_available_channel:'主备都不可用',
  };
  if(String(k||'').startsWith('robot_offline_'))return '机器人离线';
  return m[k]||k||'未知';
}
function subsLastDelivery(k){
  const users=subsUserRows(),rows=[];
  users.forEach(u=>{
    const x=(u.lastDelivery||{})[k];
    if(x&&x.at&&!SUBS_SKIPPED_STATUSES.includes(String(x.status||'')))
      rows.push({...x,username:u.username||u.tokenMasked||'用户'});
  });
  rows.sort((a,b)=>String(b.at).localeCompare(String(a.at)));
  return rows[0]||null;
}
function subsReadinessFor(k){return (STATE.subsReadiness||{})[k]||[]}
function subsEventLabel(k){
  const x=SUBS_SYSTEM_EVENTS.find(e=>e[0]===k);
  return x?x[1]:k;
}
function subsEventDesc(k){
  const x=SUBS_SYSTEM_EVENTS.find(e=>e[0]===k);
  return x?x[2]:'事件级接收人与排除通道';
}
function subsEventsFor(k,row){
  const evs=row.events&&typeof row.events==='object'?row.events:{};
  if(k==='system'){
    const keys=[...SUBS_SYSTEM_EVENTS.map(e=>e[0])];
    Object.keys(evs).forEach(x=>{if(!keys.includes(x))keys.push(x)});
    return keys.map(key=>[key,evs[key]||{}]);
  }
  return Object.entries(evs).map(([key,val])=>[key,val||{}]);
}
function subsEventBlock(m,key,ev){
  const ex=ev.excludeChannels||[];
  const recipientBlock=m==='system'?'':(()=>{
    const rec=ev.recipients||{},mode=rec.mode||'admins';
    const users=subsUserRows();
    return `<div class="subs-event-grid">
      <div class="field"><label>接收人</label>
        <select class="sub-ev-mode" onchange="subsEventModeChange('${esc(m)}','${esc(key)}')">
          <option value="admins" ${mode==='admins'?'selected':''}>仅管理员</option>
          <option value="all" ${mode==='all'?'selected':''}>全部有权限用户</option>
          <option value="custom" ${mode==='custom'?'selected':''}>指定用户</option>
        </select>
      </div>
    </div>
    <div class="subs-ev-custom ${mode==='custom'?'':'hidden'}" data-ev-custom="${esc(m)}|${esc(key)}">
      ${users.map(u=>`<label class="chk"><input type="checkbox" class="sub-ev-user" value="${esc(u.userToken)}" ${((rec.tokens||[]).includes(u.userToken))?'checked':''}>${esc(u.username||u.tokenMasked||'未命名')}${u.role==='admin'?' · 管理员':''}</label>`).join('')}
    </div>`;
  })();
  return `<div class="subs-event" data-sub-mod="${esc(m)}" data-sub-event="${esc(key)}">
    <div class="subs-event-head subs-event-inline">
      <label class="chk subs-event-enable"><input type="checkbox" class="sub-ev-enabled" ${ev.enabled!==false?'checked':''}> <b>${esc(subsEventLabel(key))}</b></label>
      <div class="subs-exclude-inline"><span>排除通道：</span>${SUBS_CHANNELS.map(([k,n])=>`<label class="chk"><input type="checkbox" class="sub-ev-exclude" value="${k}" ${ex.includes(k)?'checked':''}>${n}</label>`).join('')}</div>
    </div>
    <div class="subtitle subs-event-desc">${esc(subsEventDesc(key))}</div>
    ${recipientBlock}
  </div>`;
}
function subsReadinessBlock(k){
  const rows=subsReadinessFor(k);
  if(!rows.length)return `<div class="subs-readiness"><p class="subtitle">暂无可达性数据，点“刷新”重新读取。</p></div>`;
  return `<div class="subs-readiness"><div class="subs-readiness-title"><b>逐人可达性</b><span>主通道不可用时是否真的能走备选</span></div>
    <div class="table-wrap"><table class="subs-readiness-table"><thead><tr><th>用户</th><th>主通道</th><th>备选通道</th><th>本次实际</th></tr></thead><tbody>
    ${rows.map(r=>{
      const p=r.primaryOk?`<span class="chip green">${esc(subsChannelName(r.primary))} 可达</span>`:`<span class="chip red">${esc(subsChannelName(r.primary))} · ${esc(subsReasonText(r.primaryReason))}</span>`;
      const b=r.backupOk?`<span class="chip green">${esc(subsChannelName(r.backup))} 可达</span>`:`<span class="chip gray">${esc(subsChannelName(r.backup))} · ${esc(subsReasonText(r.backupReason))}</span>`;
      const sel=r.recipientOk?(r.selected?`<span class="chip green">${esc(subsChannelName(r.selected))}</span>`:`<span class="chip red">${esc(subsReasonText(r.selectedReason))}</span>`):`<span class="chip red">${esc(subsReasonText(r.recipientReason))}</span>`;
      return `<tr><td>${esc(r.username||'未命名')}</td><td>${p}</td><td>${b}</td><td>${sel}</td></tr>`;
    }).join('')}
    </tbody></table></div></div>`;
}
let SUBS_ACTIVE_MODULE='system';
function subsSwitchTab(k){SUBS_ACTIVE_MODULE=k;renderSubscriptions()}
function renderSubscriptions(){
  const host=$('subs-list');if(!host)return;
  const subs=subsSettings();
  const master=$('subs-enabled');if(master)master.checked=subs.enabled!==false;
  if(!SUBS_MODULES.some(m=>m.key===SUBS_ACTIVE_MODULE))SUBS_ACTIVE_MODULE=SUBS_MODULES[0].key;
  const tabBar=$('subs-tabs');
  if(tabBar)tabBar.innerHTML=SUBS_MODULES.map(m=>`<button class="admin-tab ${SUBS_ACTIVE_MODULE===m.key?'on':''}" onclick="subsSwitchTab('${m.key}')">${esc(m.name)}</button>`).join('');
  host.innerHTML=SUBS_MODULES.filter(m=>m.key===SUBS_ACTIVE_MODULE).map(m=>{
    const row=subsRow(m.key),rec=row.recipients||{},mode=rec.mode||'all';
    const users=subsUserRows();
    const last=subsLastDelivery(m.key);
    const ps=subsChannelState(row.primary),bs=subsChannelState(row.backup);
    const recCount=subsRecipientCount(row);
    const evs=subsEventsFor(m.key,row);
    return `<div class="card subs-card" data-sub-mod="${m.key}">
      <div class="card-head"><div class="card-title"><b>${esc(m.name)}</b><span>${esc(m.desc)}</span></div>
      <span class="chip ${ps.tone}"><span class="dot"></span>主 ${esc(subsChannelName(row.primary))} · ${esc(ps.txt)}</span></div>
      <div class="form-grid" style="margin-top:12px">
        <div class="field"><label>主通道</label><select id="sub-primary-${m.key}">${SUBS_CHANNELS.map(([k,n])=>`<option value="${k}" ${row.primary===k?'selected':''}>${n}</option>`).join('')}</select><div class="subtitle">主通道不可用时自动走备选</div></div>
        <div class="field"><label>备选通道</label><select id="sub-backup-${m.key}"><option value="">不设备选</option>${SUBS_CHANNELS.map(([k,n])=>`<option value="${k}" ${row.backup===k?'selected':''}>${n}</option>`).join('')}</select><div class="subtitle">备选状态：${esc(bs.txt)}</div></div>
        <div class="field"><label>接收人</label><select id="sub-mode-${m.key}" onchange="subsModeChange('${m.key}')"><option value="all" ${mode==='all'?'selected':''}>全部有权限用户</option><option value="admins" ${mode==='admins'?'selected':''}>仅管理员</option><option value="custom" ${mode==='custom'?'selected':''}>指定用户</option></select><div class="subtitle">当前约 ${recCount} 人</div></div>
      </div>
      <div class="subs-custom ${mode==='custom'?'':'hidden'}" id="sub-custom-${m.key}">
        ${users.map(u=>`<label class="chk"><input type="checkbox" class="sub-user-${m.key}" value="${esc(u.userToken)}" ${((rec.tokens||[]).includes(u.userToken))?'checked':''}>${esc(u.username||u.tokenMasked||'未命名')}${u.role==='admin'?' · 管理员':''}</label>`).join('')}
      </div>
      ${evs.length?`<details class="subs-events" ${m.key==='system'?'open':''}><summary>子事件（${evs.length}）：${evs.map(([k])=>esc(subsEventLabel(k))).join('、')}</summary>${evs.map(([k,e])=>subsEventBlock(m.key,k,e)).join('')}</details>`:''}
      ${subsReadinessBlock(m.key)}
      <div class="subs-foot">
        <div class="subtitle">${last?`最近投递：${esc(last.username)} · ${esc(last.at)} · ${esc(subsDeliveryStatusText(last.status))}${last.route&&last.route.used?' · 走'+esc(subsChannelName(last.route.used)):''}`:'最近投递：暂无实际投递记录'}</div>
        <div class="row"><button class="btn ghost sm" onclick="subsTest('${m.key}')">测试此板块</button><div class="subtitle subs-test-result" id="sub-test-${m.key}"></div></div>
      </div>
    </div>`;
  }).join('');
}
function subsModeChange(k){
  const mode=$('sub-mode-'+k).value,box=$('sub-custom-'+k);
  if(box)box.classList.toggle('hidden',mode!=='custom');
}
function subsEventModeChange(m,key){
  const root=document.querySelector(`.subs-event[data-sub-mod="${m}"][data-sub-event="${key}"]`);
  if(!root)return;
  const box=root.querySelector('[data-ev-custom]');
  if(box)box.classList.toggle('hidden',root.querySelector('.sub-ev-mode').value!=='custom');
}
function collectSubscriptions(){
  const modules={};
  SUBS_MODULES.forEach(m=>{
    const row=subsRow(m.key);
    const mode=$('sub-mode-'+m.key)?.value||'all';
    const tokens=mode==='custom'?Array.from(document.querySelectorAll('.sub-user-'+m.key+':checked')).map(x=>x.value):[];
    const events={};
    document.querySelectorAll(`.subs-event[data-sub-mod="${m.key}"]`).forEach(el=>{
      const key=el.dataset.subEvent;
      if(!key)return;
      const enabled=el.querySelector('.sub-ev-enabled')?.checked!==false;
      const exclude=Array.from(el.querySelectorAll('.sub-ev-exclude:checked')).map(x=>x.value);
      const payload={enabled,excludeChannels:exclude};
      if(m!=='system'){
        const evMode=el.querySelector('.sub-ev-mode')?.value||'admins';
        const evTokens=evMode==='custom'?Array.from(el.querySelectorAll('.sub-ev-user:checked')).map(x=>x.value):[];
        payload.recipients={mode:evMode,tokens:evTokens};
      }
      // 系统子事件不展示独立接收人，统一使用板块主/备通道行接收人；
      // 不传 recipients，后端合并时保留已有字段，避免旧配置被空值覆盖。
      events[key]=payload;
    });
    modules[m.key]={enabled:row.enabled!==false,primary:$('sub-primary-'+m.key)?.value||row.primary,
      backup:$('sub-backup-'+m.key)?.value||'',recipients:{mode,tokens},events};
  });
  return{enabled:$('subs-enabled')?.checked!==false,modules};
}
async function saveSubscriptions(){
  const body={subscriptions:collectSubscriptions()};
  const r=await api('/admin/api/push/settings',{method:'POST',body:JSON.stringify(body)});
  if(r.ok){toast('订阅管理已保存');await loadSubscriptions()}
  else toast('保存失败：'+(r.message||r.error||'未知错误'),true);
}
function subsTestResultHtml(r){
  const rows=r.readiness||[];
  const head=`<b>${r.ok?'测试已发送':'测试未通'}</b> ${r.sent||0}/${r.total||0} 位管理员`;
  const admin=(r.results||[]).map(x=>`${esc(x.username)}：${x.ok?'已送达':'失败'}${x.route&&x.route.used?' · '+esc(subsChannelName(x.route.used)):''}${x.error?' · '+esc(x.error):''}`).join('<br>');
  if(!rows.length)return `<div>${head}${admin?'<br>'+admin:''}</div>`;
  return `<div>${head}${admin?'<br>'+admin:''}<div class="subs-test-matrix">${rows.map(x=>`${esc(x.username||'未命名')}：主 ${esc(subsChannelName(x.primary))} ${x.primaryOk?'可达':'不可达'} / 备 ${esc(subsChannelName(x.backup))} ${x.backupOk?'可达':'不可达'} / 实际 ${x.selected?esc(subsChannelName(x.selected)):'不可达'}`).join('<br>')}</div></div>`;
}
async function subsTest(k){
  const el=$('sub-test-'+k);if(el)el.textContent='发送中…';
  const r=await api('/admin/api/push/subscriptions/test',{method:'POST',body:JSON.stringify({module:k})});
  if(el)el.innerHTML=subsTestResultHtml(r);
  toast(r.ok?'板块测试已发送':('测试失败：'+(r.message||r.error||'未知错误')),!r.ok);
}
async function loadSubscriptions(){
  let d;
  try{d=await api('/admin/api/push/overview')}catch(e){toast('订阅读取失败：'+e.message,true);return}
  if(!d.ok)return;
  STATE.push=d;
  try{const s=await api('/admin/api/push/settings');if(s.ok)STATE.pushSettings=s}catch(e){}
  try{
    const rd=await api('/admin/api/push/subscriptions/readiness');
    if(rd.ok){STATE.subsReadiness={};(rd.rows||[]).forEach(x=>{(STATE.subsReadiness[x.module]=STATE.subsReadiness[x.module]||[]).push(x)})}
  }catch(e){}
  renderSubscriptions();
  if(typeof renderDeliveryPanel==='function')renderDeliveryPanel();
}

/* ---------- 独立投递记录 ---------- */
const DELIVERY_PAGE_SIZE=100;
let SUBS_DELIVERY_FILTER='all',SUBS_DELIVERY_MODULE='',SUBS_DELIVERY_PAGE=1;
let DELIVERY_TAB='records',DELIVERY_REQ_SEQ=0;
function subsDeliveryTime(s){return String(s||'').replace('T',' ').slice(0,16)}
function subsStatusChip(s){
  if(s==='sent'||s==='partial'||s==='ok'||s==='wecom'||s==='wechat')return '<span class="chip green"><span class="dot"></span>已送达</span>';
  if(s==='fallback')return '<span class="chip amber"><span class="dot"></span>已走备选</span>';
  if(s==='failed')return '<span class="chip red"><span class="dot"></span>未送达</span>';
  if(s==='pending'||s==='claimed')return '<span class="chip blue"><span class="dot"></span>待领取</span>';
  if(s==='skipped')return '<span class="chip gray"><span class="dot"></span>已跳过</span>';
  return `<span class="chip">${esc(s||'—')}</span>`;
}
function deliveryPagerHtml(page,pages,goFn){
  page=Number(page)||1;pages=Number(pages)||1;
  if(pages<=1)return '';
  return `<button type="button" class="btn ghost sm" ${page<=1?'disabled':''} onclick="${goFn}(${page-1})">上一页</button>
    <span class="pager-summary" style="font-size:11px">第 ${page} / ${pages} 页</span>
    <button type="button" class="btn ghost sm" ${page>=pages?'disabled':''} onclick="${goFn}(${page+1})">下一页</button>`;
}
function switchDeliveryTab(tab){
  DELIVERY_TAB=tab==='queue'?'queue':'records';
  document.querySelectorAll('#delivery-tabs [data-dtab]').forEach(b=>b.classList.toggle('on',b.dataset.dtab===DELIVERY_TAB));
  const records=$('dtab-records'),queue=$('dtab-queue');
  if(records)records.hidden=DELIVERY_TAB!=='records';
  if(queue)queue.hidden=DELIVERY_TAB!=='queue';
  if(DELIVERY_TAB==='queue'&&typeof loadRobotQueue==='function')loadRobotQueue();
}
async function loadDeliveries(){
  const seq=++DELIVERY_REQ_SEQ;
  let d;
  const q=new URLSearchParams({
    page:String(SUBS_DELIVERY_PAGE),
    pageSize:String(DELIVERY_PAGE_SIZE),
    days:'0',
  });
  if(SUBS_DELIVERY_MODULE)q.set('module',SUBS_DELIVERY_MODULE);
  if(SUBS_DELIVERY_FILTER==='bad')q.set('undelivered','1');
  if(SUBS_DELIVERY_FILTER==='delivered')q.set('result','delivered');
  if(SUBS_DELIVERY_FILTER==='skipped')q.set('result','skipped');
  try{d=await api('/admin/api/push/deliveries?'+q.toString())}catch(e){
    if(seq!==DELIVERY_REQ_SEQ)return;
    const tb=$('subs-deliveries');
    if(tb)tb.querySelector('tbody').innerHTML=`<tr><td colspan="6" class="empty">读取失败：${esc(e.message||'网络错误')}</td></tr>`;
    return;
  }
  if(seq!==DELIVERY_REQ_SEQ||!d.ok)return;
  SUBS_DELIVERY_PAGE=Number(d.page)||1;
  STATE.deliveries=d;
  const badge=$('nav-delivery-bad');
  if(badge){const bad=Number(d.bad||0);badge.textContent=bad>99?'99+':String(bad);badge.classList.toggle('hidden',bad===0)}
  renderDeliveryPanel();
  if(typeof refreshQueueBadge==='function')refreshQueueBadge();
}
function reloadDeliveries(){return loadDeliveries()}
function deliveryGoPage(p){
  const d=STATE.deliveries||{};
  const pages=Number(d.pages)||1;
  SUBS_DELIVERY_PAGE=Math.max(1,Math.min(pages,Number(p)||1));
  loadDeliveries();
}
function deliveryMembersHtml(members){
  if(!members||!members.length)return '<span class="muted">—</span>';
  return `<div class="delivery-users">${members.map(u=>{
    const ok=u.result==='sent'||u.result==='fallback';
    const cls=ok?'is-ok':'is-fail';
    const reason=u.reason||(ok?'投递成功':'投递未成功');
    return `<span class="delivery-user ${cls}" tabindex="0" data-reason="${esc(reason)}" aria-label="${esc(u.name)}：${esc(reason)}">${esc(u.name)}<span class="delivery-tip">${esc(reason)}</span></span>`;
  }).join('')}</div>`;
}
function resendBadgeHtml(r){
  const rs=r&&r.resend;
  if(!rs||!rs.state)return '';
  const t=rs.lastAt?subsDeliveryTime(rs.lastAt):'';
  if(rs.state==='ok'){
    const tip='补发成功'+(rs.sent?(' '+rs.sent+'/'+rs.total):'')+(t?(' · '+t):'')+(rs.reason?('：'+rs.reason):'');
    return ' <span class="chip green" title="'+esc(tip)+'"><span class="dot"></span>已补发成功</span>';
  }
  if(rs.state==='failed'){
    const tip='补发仍失败'+(t?(' · '+t):'')+(rs.reason?('：'+rs.reason):'');
    return ' <span class="chip red" title="'+esc(tip)+'"><span class="dot"></span>补发仍失败</span>';
  }
  if(rs.state==='skipped'){
    return ' <span class="chip gray" title="补发被跳过'+(rs.reason?('：'+esc(rs.reason)):'')+'"><span class="dot"></span>补发被跳过</span>';
  }
  return ' <span class="chip blue" title="已提交补发，等待手机插件发送/回执'+(t?(' · '+t):'')+'"><span class="dot"></span>补发中…</span>';
}
function renderDeliveryPanel(){
  const d=STATE.deliveries||{groups:[],total:0,groupTotal:0,bad:0,page:1,pages:1};
  const tb=$('subs-deliveries');if(!tb)return;
  const groups=d.groups||[];
  tb.innerHTML=groups.length?groups.map(r=>{
    const failed=(r.members||[]).some(x=>x.result!=='sent'&&x.result!=='fallback');
    const refs=(r.refs||[]).filter(Boolean);
    const ops=refs.length?`<button class="btn ghost sm" onclick="resendDeliveryRefs(${JSON.stringify(refs).replace(/"/g,'&quot;')})">补发</button> <button class="btn ghost sm danger" onclick="deleteDeliveryRefs(${JSON.stringify(refs).replace(/"/g,'&quot;')})">删除</button>`:'—';
    const content=(r.body||r.title||'—').trim();
    return `<tr>
      <td class="delivery-time">${esc(subsDeliveryTime(r.at))}<div class="delivery-module">${esc(subsName(r.module))}</div></td>
      <td class="delivery-content"><div class="delivery-title">${esc(r.title||r.type||'通知')}</div><pre class="delivery-body">${esc(content)}</pre>${r.reason&&failed?`<div class="delivery-row-reason">${esc(r.reason)}</div>`:''}</td>
      <td>${deliveryMembersHtml(r.members)}</td>
      <td>${subsStatusChip(r.result||'')}${r.robotFinal==='fallback'?' <span class="chip amber">超时</span>':''}${resendBadgeHtml(r)}</td>
      <td class="muted">${esc(subsChannelName(r.used))}${r.backupUsed?' → '+esc(subsChannelName(r.backupUsed)):''}</td>
      <td><div class="row" style="gap:6px;flex-wrap:wrap">${ops}</div></td>
    </tr>`
  }).join(''):'<tr><td colspan="6" class="empty">没有记录</td></tr>';
  const sum=$('subs-delivery-summary');
  if(sum){
    const page=Number(d.page)||1,pages=Number(d.pages)||1;
    sum.textContent=`共 ${d.groupTotal||groups.length||0} 个事件、${d.total||0} 条用户投递；异常 ${d.bad||0} 条；第 ${page}/${pages} 页，每页 ${d.pageSize||DELIVERY_PAGE_SIZE} 条。`;
  }
  const pager=$('subs-delivery-pager');
  if(pager)pager.innerHTML=deliveryPagerHtml(d.page,d.pages,'deliveryGoPage');
  const mod=$('subs-delivery-module');if(mod&&mod.value!==SUBS_DELIVERY_MODULE)mod.value=SUBS_DELIVERY_MODULE;
  const bar=$('subs-delivery-filter');
  if(bar)bar.querySelectorAll('button').forEach(b=>b.classList.toggle('on',b.dataset.df===SUBS_DELIVERY_FILTER));
}
async function deleteDelivery(ref){
  if(!ref||!confirm('只删除这条投递记录，不影响订阅配置。确定删除？'))return;
  try{
    const d=await api('/admin/api/push/deliveries/delete',{method:'POST',body:JSON.stringify({ref})});
    toast(d.ok?'已删除这条投递记录':(d.message||d.error||'删除失败'),!d.ok);
    if(d.ok)loadDeliveries();
  }catch(e){toast('删除失败：'+(e.message||'网络错误'),true)}
}
async function callResend(ref){
  return await api('/admin/api/push/deliveries/resend',{method:'POST',body:JSON.stringify({ref})});
}
function resendResultToast(results){
  let ok=0,queued=0,failed=0,firstReason='';
  (results||[]).forEach(function(d){
    if(!d)return;
    if(d.ok){ok++;if(d.resend&&d.resend.robotOk)queued++;}
    else{failed++;if(!firstReason)firstReason=d.message||d.error||'补发失败';}
  });
  if(failed&&ok===0)toast('补发失败：'+firstReason,true);
  else if(failed)toast('已补发 '+ok+' 条，'+failed+' 条失败'+(firstReason?('：'+firstReason):''),true);
  else if(queued)toast('已提交 '+ok+' 条，其中 '+queued+' 条等待手机发送，稍后自动刷新');
  else toast('已补发 '+ok+' 条，结果已更新');
}
async function resendDelivery(ref){
  if(!ref||!confirm('按原内容补发一次，可能再次产生一条投递记录。继续？'))return;
  try{
    const d=await callResend(ref);
    resendResultToast([d]);
    loadDeliveries();
    if(d&&d.ok&&d.resend&&d.resend.robotOk)setTimeout(loadDeliveries,3000);
  }catch(e){toast('补发失败：'+(e.message||'网络错误'),true)}
}
async function deleteDeliveryRefs(refs){
  const list=(refs||[]).filter(Boolean);
  if(!list.length||!confirm('删除这个事件在各接收人名下的投递记录，订阅配置不受影响。确定删除？'))return;
  let ok=0;
  for(const ref of list){
    try{const d=await api('/admin/api/push/deliveries/delete',{method:'POST',body:JSON.stringify({ref})});if(d.ok)ok++}catch(e){}
  }
  toast(ok?`已删除 ${ok} 条投递记录`:'删除失败',ok===0);
  loadDeliveries();
}
async function resendDeliveryRefs(refs){
  const list=(refs||[]).filter(Boolean);
  if(!list.length||!confirm('按原内容向该事件的接收人补发一次，可能再次产生投递记录。继续？'))return;
  const results=[];
  for(const ref of list){
    try{results.push(await callResend(ref));}
    catch(e){results.push({ok:false,message:e.message||'网络错误'});}
  }
  resendResultToast(results);
  loadDeliveries();
  if(results.some(d=>d&&d.ok&&d.resend&&d.resend.robotOk))setTimeout(loadDeliveries,3000);
}
function subsDeliveryFilter(mode){
  SUBS_DELIVERY_FILTER=['all','bad','delivered','skipped'].includes(mode)?mode:'all';
  SUBS_DELIVERY_PAGE=1;
  const bar=$('subs-delivery-filter');
  if(bar)bar.querySelectorAll('button').forEach(b=>b.classList.toggle('on',b.dataset.df===SUBS_DELIVERY_FILTER));
  loadDeliveries();
}
function subsDeliveryModule(v){
  SUBS_DELIVERY_MODULE=v||'';
  SUBS_DELIVERY_PAGE=1;
  loadDeliveries();
}
document.addEventListener('click',e=>{
  const user=e.target.closest?.('.delivery-user');
  if(!user)return;
  document.querySelectorAll('.delivery-user.show-tip').forEach(x=>{if(x!==user)x.classList.remove('show-tip')});
  user.classList.toggle('show-tip');
});
