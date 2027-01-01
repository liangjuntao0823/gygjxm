/* ============================================================
   推送通道 / 企业微信 / 发送通知 / 通知模板
   ============================================================ */
function modCatalog(){return (STATE.push&&STATE.push.modules)||[]}
function modName(k){const m=modCatalog().find(x=>x.key===k);return m?m.name:k}
function formatRobotSec(sec){
  const n=Math.max(0,Number(sec)||0);
  if(n<60)return `${n} 秒`;
  const m=Math.floor(n/60),s=n%60;
  if(n<3600)return s?`${m} 分 ${s} 秒`:`${m} 分钟`;
  const h=Math.floor(n/3600),rm=n%3600,mm=Math.floor(rm/60),ss=rm%60;
  return `${h} 小时 ${mm} 分 ${ss} 秒`;
}
function chkBoxes(prefix,values,disabledKeys=[]){
  return modCatalog().map(m=>{
    const off=disabledKeys.includes(m.key);
    return `<label class="chk" title="${esc(m.desc||'')}"><input type="checkbox" id="${prefix}-${m.key}" ${values&&values[m.key]?'checked':''} ${off?'disabled':''}>${esc(m.name)}${off?'（板块已关闭）':''}</label>`;
  }).join('');
}
function readChecks(prefix){
  const out={};modCatalog().forEach(m=>{const el=$(prefix+'-'+m.key);if(el&&!el.disabled)out[m.key]=el.checked});return out;
}
function readChannelChecks(prefix){
  return ['bark','wechat','wecom','robot'].filter(k=>{const el=$(prefix+'-'+k);return el&&el.checked});
}
async function loadPush(){
  let d;
  try{d=await api('/admin/api/push/overview')}catch(e){toast('推送读取失败：'+e.message,true);return}
  if(!d.ok)return;
  STATE.push=d;
  const s=d.summary||{},ch=d.channels||{};
  const cdef=[['bark','BARK','i-bell'],['wechat','微信公众号','i-message'],['wecom','企业微信','i-building'],['robot','微信机器人','i-robot']];
  $('push-channel-overview').innerHTML=cdef.map(([key,name,icon])=>{
    const x=ch[key]||{};
    if(key==='robot'){
      const on=!!x.enabled,token=!!x.tokenConfigured,pending=Number(x.pending||0),total=Number(x.total||0),last=x.lastPullAt||'',online=!!x.online;
      const state=!on||!token?'gray':(!online?'red':(pending?'blue':'green'));
      const txt=!on?'已关闭':(!token?'未配置':(!online?(last?'掉线':'未连接'):(pending?'待拉取':'在线')));
      return `<button class="channel-card ${state==='gray'?'':'on'}" data-ch="robot" onclick="switchPushChannel('robot')">
        <div class="ch-top"><span class="q-ico"><svg class="ico"><use href="#i-robot"/></svg></span><b>微信机器人</b><span class="chip ${state}" style="margin-left:auto"><span class="dot"></span>${txt}</span></div>
        <div class="ch-num">${pending}<small style="font-size:10px;color:var(--muted);font-weight:500"> 条待拉</small></div>
        <div class="ch-sub">累计 ${total} 条 · ${last?'最近拉取 '+esc(last):'还没有插件拉取'}</div></button>`;
    }
    const healthy=Number(x.healthy||0),bad=Number(x.unhealthy||0),none=Number(x.unconfigured||0);
    const state=bad?'red':(healthy?'green':'gray');
    return `<button class="channel-card" data-ch="${key}" onclick="switchPushChannel('${key}')">
      <div class="ch-top"><span class="q-ico"><svg class="ico"><use href="#${icon}"/></svg></span><b>${name}</b><span class="chip ${state}" style="margin-left:auto"><span class="dot"></span>${bad?'异常':(healthy?'通畅':'未配置')}</span></div>
      <div class="ch-num">${x.users||0}<small style="font-size:10px;color:var(--muted);font-weight:500"> 个接入用户</small></div>
      <div class="ch-sub">通畅 ${healthy} · 不通 ${bad} · 未配置/关闭 ${none}</div></button>`;
  }).join('');
  const navCount=$('nav-push-count');if(navCount)navCount.textContent=s.users||0;
  const bark=ch.bark||{},wx=ch.wechat||{},wc=ch.wecom||{};
  const mixed=x=>Number(x.healthy||0)>0&&Number(x.unhealthy||0)>0;
  $('bark-status').innerHTML=`<div class="row" style="gap:8px"><span class="tag ${bark.unhealthy?'r':(bark.healthy?'g':'gray')}">● ${mixed(bark)?'部分不通':(bark.healthy?'通畅':(bark.unhealthy?'不通':'未配置/关闭'))}</span><span class="muted">接入 ${bark.users||0} 人；通畅 ${bark.healthy||0}，不通 ${bark.unhealthy||0}，未配置/关闭 ${bark.unconfigured||0}</span></div>`;
  $('wechat-status').innerHTML=`<div class="row" style="gap:8px"><span class="tag ${wx.unhealthy?'r':(wx.healthy?'g':'gray')}">● ${mixed(wx)?'部分不通':(wx.healthy?'通畅':(wx.unhealthy?'不通':'未配置/关闭'))}</span><span class="muted">配置 ${wx.users||0} 人；通畅 ${wx.healthy||0}，不通 ${wx.unhealthy||0}，未配置/关闭 ${wx.unconfigured||0}</span></div>`;
  renderBarkUsers(d.users||[]);
  renderWechatUsers(d.users||[]);
  fillSendUsers();
}
function switchPushChannel(key){
  document.querySelectorAll('#push-tabs button').forEach(b=>b.classList.toggle('on',b.dataset.ch===key));
  const pane=key==='wechat'?'wechat-card':(key==='wecom'?'wecom-card':(key==='robot'?'robot-card':'bark-card'));
  document.querySelectorAll('.channel-pane').forEach(p=>p.classList.toggle('on',p.id===pane));
  if(key==='wecom')loadWeCom();
  if(key==='robot')loadRobot();
}
document.querySelectorAll('#push-tabs button').forEach(b=>b.onclick=()=>switchPushChannel(b.dataset.ch));
function renderBarkUsers(users){
  // 只列真正有 Bark 设备的用户。纯 App 租户（如 PC 端）没有 notify 档案，
  // 以前会显示一行“未绑定 Bark 设备 + 移除用户”，点了必然报 unauthorized。
  const rows=users.filter(u=>(u.devices||[]).length>0).flatMap((u,ui)=>{
    const token=esc(u.userToken||'');const devs=u.devices||[];const pushOn=(u.pushEnabled??u.enabled)!==false;const barkOn=u.barkEnabled!==false;
    const userCell=`<td rowspan="${Math.max(1,devs.length)}"><div class="room-cell"><span class="landlord-avatar" style="width:28px;height:28px">${esc((u.username||'?').slice(-1))}</span><span class="room-txt"><b>${esc(u.username||'未命名')}</b><span>${esc(u.tokenMasked||'')}</span></span></div><div style="margin-top:5px"><span class="tag ${pushOn?'g':'r'}">${pushOn?'推送权限开':'推送权限关'}</span> <span class="tag ${barkOn?'gray':'r'}">Bark ${barkOn?'开':'关'}</span> <span class="tag a">${roleName(u.role)}</span></div></td>`;
    if(!devs.length)return [`<tr>${userCell}<td colspan="3" class="muted">未绑定 Bark 设备</td><td><button class="row-btn danger" onclick="removeBarkUser('${token}')">移除用户</button></td></tr>`];
    return devs.map((dv,di)=>{
      const last=dv.lastOkAt?new Date(dv.lastOkAt*1000).toLocaleString():'—';
      const err=dv.lastError?`<div class="subtitle" style="color:var(--red)">${esc(dv.lastError)}</div>`:'';
      return `<tr>${di===0?userCell:''}<td><div class="device-name">${esc(dv.name||'未命名设备')}</div><div class="subtitle">${esc(dv.platform||'—')} · ${esc(dv.deviceId||'')}</div></td>
        <td><label class="chk" style="padding:3px 7px;margin:0;font-weight:600" title="${pushOn?'关闭后这台设备的全部推送停止':'用户推送权限已关闭，本设备暂不投递'}"><input type="checkbox" ${dv.enabled?'checked':''} onchange="toggleBarkDevice(${ui},${di},this.checked)">${pushOn?(dv.enabled?'设备开':'设备关'):'权限关'}</label>${dv.keyMasked?`<div class="subtitle">${esc(dv.keyMasked)}</div>`:''}</td>
        <td>${esc(last)}${err}</td>
        <td><div class="row-actions"><button class="row-btn" onclick="pushDeviceSettings(${ui},${di})">设备设置</button><button class="row-btn danger" onclick="removeBarkDevice('${token}','${esc(dv.deviceId||'')}')">移除</button>${di===0?`<button class="row-btn danger" onclick="removeBarkUser('${token}')">全部</button>`:''}</div></td></tr>`;
    });
  }).join('');
  $('bark-users').querySelector('tbody').innerHTML=rows||'<tr><td colspan="5"><div class="empty"><svg class="ico"><use href="#i-bell"/></svg><div>暂无 Bark 接入用户</div></div></td></tr>';
}
function renderWechatUsers(users){
  const rows=users.filter(u=>u.wechat&&(u.wechat.configured||u.wechat.enabled)).map(u=>{
    const w=u.wechat||{},token=esc(u.userToken||'');
    const providers=(w.providers||[]).filter(p=>p.enabled).map(p=>p.name).join('、')||'—';
    const st=w.lastError?`<span class="tag r">失败</span><div class="subtitle" style="color:var(--red)">${esc(w.lastError)}</div>`:(w.lastOkAt?`<span class="tag g">已测试</span><div class="subtitle">${esc(w.lastOkAt)}</div>`:(w.configured?'<span class="tag a">待测试</span>':'<span class="tag gray">未配置</span>'));
    return `<tr><td><div class="room-cell"><span class="landlord-avatar" style="width:28px;height:28px">${esc((u.username||'?').slice(-1))}</span><span class="room-txt"><b>${esc(u.username||'未命名')}</b><span>${esc(u.tokenMasked||'')}</span></span></div></td><td><span class="tag ${w.enabled?'g':'gray'}">${w.enabled?'开':'关'}</span></td><td>${esc(providers)}</td><td>${st}</td><td><button class="row-btn danger" onclick="removeWechatUser('${token}')">移除接入</button></td></tr>`;
  }).join('');
  $('wechat-users').querySelector('tbody').innerHTML=rows||'<tr><td colspan="5"><div class="empty"><svg class="ico"><use href="#i-message"/></svg><div>暂无微信公众号接入用户（用户在 App 配置后显示）</div></div></td></tr>';
}
async function testBarkAdmin(){
  const d=await api('/admin/api/push/bark/test',{method:'POST',body:JSON.stringify({})});
  const who=(d.recipients||[]).map(x=>x.username||x.tokenMasked).join('、');
  toast(d.ok?`BARK 测试已发管理员：${who||'—'}（${d.sent||0}/${d.total||0}）`:(d.message||d.error||d.reason||'发送失败'),!d.ok);loadPush();
}
async function testWechatAdmin(){
  const d=await api('/admin/api/push/wechat/test',{method:'POST',body:JSON.stringify({})});
  const who=(d.recipients||[]).map(x=>x.username||x.tokenMasked).join('、');
  toast(d.ok?`微信公众号测试已发管理员：${who||'—'}`:(d.message||d.error||'发送失败'),!d.ok);loadPush();
}
async function removeBarkDevice(token,deviceId){
  if(!await uiConfirm('移除这台 Bark 设备？',{okText:'移除'}))return;
  const d=await api('/admin/api/push/bark/devices/remove',{method:'POST',body:JSON.stringify({userToken:token,deviceId})});
  if(d.ok){toast('已移除设备');loadPush()}else toast(d.error||'移除失败',true);
}
async function removeBarkUser(token){
  if(!await uiConfirm('移除该用户的全部 Bark 设备？\n\n微信/企微不受影响。',{okText:'移除全部'}))return;
  const d=await api('/admin/api/push/bark/users/remove',{method:'POST',body:JSON.stringify({userToken:token})});
  if(d.ok){toast('已移除全部 Bark 设备');loadPush()}else toast(d.error||'移除失败',true);
}
async function removeWechatUser(token){
  if(!await uiConfirm('移除该用户的微信公众号接入？\n\nBark/企微不受影响。',{okText:'移除接入'}))return;
  const d=await api('/admin/api/push/wechat/users/'+encodeURIComponent(token)+'/remove',{method:'POST'});
  if(d.ok){toast('已移除微信公众号接入');loadPush()}else toast(d.error||'移除失败',true);
}

/* ---------- 微信机器人 ---------- */
// 群 ID 形如 45349751208@chatroom，后台不展示整串，只取 @ 前最后 6 位方便核对。
function maskChatroom(id){
  const s=String(id||'');
  const head=s.split('@')[0]||'';
  if(!head)return '----';
  return head.length>6?head.slice(-6):head;
}
async function loadRobot(){
  let d;try{d=await api('/admin/api/push/robot')}catch(e){$('robot-status').innerHTML='<span class="muted">读取失败：'+esc(e.message||e)+'</span>';return}
  if(!d.ok){$('robot-status').innerHTML='<span class="muted">读取失败：'+esc(d.error||'未知错误')+'</span>';return}
  STATE.robot=d;
  const q=d.queue||{};
  $('robot-enabled').checked=d.enabled!==false;
  // 非法 ID 时 houseGroupId 为空、原始内容在 houseGroupRawId，输入框要保留错误内容让涛能改。
  const houseRaw=d.houseGroupRawId||d.houseGroupId||'';
  $('robot-house-group').value=houseRaw;
  $('robot-house-group').classList.toggle('invalid',!!d.houseGroupInvalid);
  const houseMeta=$('robot-house-meta');
  if(houseMeta){
    if(d.houseGroupInvalid){
      houseMeta.innerHTML='<span style="color:var(--red)">当前内容不是合法群 ID（应以 @chatroom 结尾），房源推送发不出去；可在手机房源群点「重新抓取当前群」，或核对后手工修正。</span>';
    }else if(d.houseConfigured){
      const tail=maskChatroom(d.houseGroupId);
      houseMeta.textContent=(d.houseGroupName?`群名：${d.houseGroupName} · `:'')
        +`群号尾 ${tail}`
        +(d.houseGroupUpdatedAt?` · 更新于 ${d.houseGroupUpdatedAt}`:'')
        +(d.houseGroupSource==='plugin'?'（插件抓取）':d.houseGroupSource==='admin'?'（后台修改）':'');
      // 群 ID 合法但最近发不出去：同样标红，并给出失败原因与时间。
      const failAt=d.houseGroupLastFailAt||'';
      const failTs=failAt?Date.parse(failAt.replace(' ','T')):NaN;
      const recentFail=!isNaN(failTs)&&(Date.now()-failTs)<86400000;
      if(recentFail){
        $('robot-house-group').classList.add('invalid');
        const why=d.houseGroupLastFailReason?`（${esc(d.houseGroupLastFailReason)}）`:'';
        houseMeta.innerHTML=`<span style="color:var(--red)">群 ID 没问题是群名对不上：最近一次发送失败`
          +`${d.houseGroupLastFailCount?`，连败 ${esc(String(d.houseGroupLastFailCount))} 次`:''}${why}`
          +` · ${esc(failAt)}。先确认机器人还在群里、群没解散或被踢，再点「测试房源群」。</span>`;
      }
    }else{
      houseMeta.textContent='所有房源动态都发到这个群；插件抓群后自动同步，也可在这里手工填。';
    }
  }
  if($('robot-wxid'))$('robot-wxid').value=d.robotWxId||'';
  if($('robot-name'))$('robot-name').value=d.robotName||'';
  // 插件自己上报的“我是谁”：只读一行，和上面的可编辑展示字段分开，避免把上报值当配置保存。
  if($('robot-self')){
    const rs=d.robotSelf||{};
    if(rs.name||rs.wxidMasked){
      $('robot-self').style.display='';
      $('robot-self').innerHTML='<b>插件实际上报的机器人：</b>'+esc(rs.name||'（没取到昵称）')
        +(rs.wxidMasked?`（${esc(rs.wxidMasked)}）`:'')
        +(rs.at?`<span class="subtitle"> · 最后上报 ${esc(rs.at)}</span>`:'')
        +'<div class="subtitle" style="margin-top:4px">这条由手机插件自己上报，不用手填；昵称取的是机器人微信当前昵称。</div>';
    }else{
      $('robot-self').style.display='none';$('robot-self').innerHTML='';
    }
  }
  renderRobotUsers(d.users||[]);
  const online=!!q.online;
  const age=Number(q.pullAgeSec??-1);
  const ageText=age>=0?(age<60?`${age} 秒前`:`${Math.floor(age/60)} 分钟前`):'从未拉取';
  const houseTail=maskChatroom(d.houseGroupId||houseRaw);
  let houseTags;
  if(d.houseGroupInvalid){
    houseTags='<span class="tag r">房源群 ID 格式错误</span>'
      +`<span class="tag gray" title="${esc(houseRaw)}">${esc(String(houseRaw).slice(-18))}</span>`;
  }else if(d.houseConfigured){
    const houseLabel=d.houseGroupName
      ? `${d.houseGroupName} · 尾号 ${houseTail}`
      : `尾号 ${houseTail}`;
    houseTags='<span class="tag g">房源群已设置</span>'
      +`<span class="tag gray" title="${esc(d.houseGroupId||'')}">${esc(houseLabel)}</span>`;
  }else{
    houseTags='<span class="tag a">房源群未设置</span>';
  }
  $('robot-status').innerHTML=`<div class="row" style="gap:8px">
    <span class="tag ${d.enabled!==false?'g':'r'}">通道${d.enabled!==false?'开启':'关闭'}</span>
    <span class="tag ${online?'g':'r'}">${online?'在线':'掉线'}</span>
    ${houseTags}
    <span class="tag ${Number(d.boundUsers||0)>0?'g':'a'}">绑定微信 ${Number(d.boundUsers||0)} 人</span>
    <span class="tag ${q.tokenConfigured?'g':'r'}">令牌${q.tokenConfigured?'已配置':'未配置'}</span>
    <span class="tag ${q.pending?'a':'g'}">待拉 ${q.pending||0} 条</span>
    <span class="tag gray">累计 ${q.total||0} · 已送达 ${q.delivered||0}</span>
    <span class="muted">${q.lastPullAt?'最近拉取：'+esc(q.lastPullAt)+'（'+ageText+'）'+(q.lastPullIp?' · '+esc(q.lastPullIp):''):'还没有插件拉取过'}</span></div>
    <div class="subtitle" style="margin-top:6px">房源动态只进上方播报群；电表、经营、待办、系统通知直接私聊给用户绑定的微信。超过 ${formatRobotSec(q.offlineAfterSec||60)}没有握手判掉线。</div>`;

}
function renderRobotUsers(users){
  const host=$('robot-users')&&$('robot-users').querySelector('tbody');if(!host)return;
  host.innerHTML=(users||[]).map((u)=>{
    const bound=!!u.bound;
    const st=bound?'<span class="tag g">已绑定</span>':'<span class="tag a">未绑定</span>';
    const wx=bound?`<b>${esc(u.wxName||'微信好友')}</b><span>${esc(u.wxidMasked||'')}</span>`:'<span class="muted">让用户私聊机器人发送「绑定」</span>';
    return `<tr><td><div class="room-cell"><span class="landlord-avatar" style="width:28px;height:28px">${esc((u.username||'?').slice(-1))}</span><span class="room-txt"><b>${esc(u.username||'未命名')}</b><span>${esc(u.tokenMasked||'')}</span></span></div></td>
      <td><div class="room-txt">${wx}</div></td>
      <td><label class="chk"><input type="checkbox" class="robot-user-enabled" data-token="${esc(u.userToken||'')}" ${u.enabled!==false?'checked':''}>${u.enabled!==false?'开':'关'}</label></td>
      <td>${st}${bound&&u.boundAt?`<div class="subtitle">${esc(u.boundAt)}</div>`:''}</td>
      <td><div class="row-actions">${bound?`<button class="row-btn" onclick="testRobotUser('${esc(u.userToken||'')}')">测试私聊</button>`:'<span class="muted">等待绑定</span>'}<button class="row-btn danger" onclick="removeRobotUser('${esc(u.userToken||'')}',${bound?'true':'false'})">${bound?'解绑并移除':'移除'}</button></div></td></tr>`;
  }).join('')||'<tr><td colspan="5"><div class="empty">暂无接入用户</div></td></tr>';
}
function collectRobotUsers(){
  return Array.from(document.querySelectorAll('.robot-user-enabled')).map(el=>({
    userToken:el.getAttribute('data-token')||'',enabled:!!el.checked
  }));
}
async function saveRobot(){
  const body={enabled:$('robot-enabled').checked,houseGroupId:$('robot-house-group').value.trim(),
    robotWxId:($('robot-wxid')?.value||'').trim(),robotName:($('robot-name')?.value||'').trim(),
    users:collectRobotUsers()};
  const r=await api('/admin/api/push/robot',{method:'POST',body:JSON.stringify(body)});
  if(r.ok){toast($('robot-enabled').checked?'机器人设置已保存':'机器人通道已关闭');loadRobot();loadPush()}
  else toast('保存失败：'+(r.message||r.error||'未知错误'),true);
  return r;
}
async function saveRobotUser(token){
  const r=await saveRobot();
  if(r.ok)toast('用户机器人设置已保存');
}
async function testRobotUser(token){
  const r=await saveRobot();
  if(!r.ok)return;
  $('robot-test-result').textContent='写入队列中…';
  const t=await api('/admin/api/push/robot/test',{method:'POST',body:JSON.stringify({userToken:token,title:$('robot-test-title').value.trim(),body:$('robot-test-body').value.trim()})});
  $('robot-test-result').textContent=t.ok?`已入队 #${t.id}，私聊发给：${t.target||'已绑定微信'}`:(t.message||t.error||'入队失败');
  if(t.ok){toast('测试消息已入队，等插件拉取后私聊发到该用户微信');loadRobot();loadPush()}
  else toast(t.message||t.error||'入队失败',true);
}
async function unbindRobotUser(token){
  if(!confirm('确定解绑这个微信？解绑后该用户的非房源通知不再私聊发送。'))return;
  const r=await api('/admin/api/push/robot/unbind',{method:'POST',body:JSON.stringify({userToken:token})});
  if(r.ok){toast('已解绑');loadRobot()}else toast(r.message||r.error||'解绑失败',true);
}
async function removeRobotUser(token,bound){
  const message=bound
    ? '移除该用户的机器人接入？\n\n会解绑当前微信并清空本通道设置，列表中也不再显示；账号本身和其他推送通道不会删除。用户以后重新发送「绑定」后会再次出现。'
    : '从机器人列表移除该用户？\n\n不会删除账号，也不影响 Bark、企微和微信公众号；用户以后重新发送「绑定」后会再次出现。';
  if(!await uiConfirm(message,{title:'移除机器人接入',okText:'确认移除'}))return;
  const r=await api('/admin/api/push/robot/remove',{method:'POST',body:JSON.stringify({userToken:token})});
  if(r.ok){toast('已移除机器人接入');loadRobot();loadPush()}
  else toast(r.message||r.error||'移除失败',true);
}
async function testRobotAdmin(){
  $('robot-test-result').textContent='写入队列中…';
  const r=await api('/admin/api/push/robot/test',{method:'POST',body:JSON.stringify({title:$('robot-test-title').value.trim(),body:$('robot-test-body').value.trim()})});
  $('robot-test-result').textContent=r.ok?`已入队 #${r.id}，发到房源群：${r.target||'未设置'}`:(r.message||r.error||'入队失败');
  if(r.ok){toast('机器人测试消息已入队，等插件拉取后发到房源播报群');loadRobot();loadPush()}
  else toast(r.message||r.error||'入队失败',true);
}
$('robot-refresh').onclick=loadRobot;

/* ===== 机器人云端配置 + 设备日志 ===== */
let rcLoaded=false;
function rcSet(id,v){const el=$(id);if(!el)return;if(el.type==='checkbox'){el.checked=!!v;}else{el.value=(v===undefined||v===null)?'':v;}}
async function loadCloudConfig(){
  const msg=$('rc-msg');if(msg)msg.textContent='加载中…';
  try{
    const d=await api('/admin/api/robot/cloud-config');
    if(!d||!d.ok)throw new Error((d&&d.error)||'读取失败');
    rcSet('rc-poll',d.pollIntervalSec);
    rcSet('rc-offline-sec',Number(d.offlineAfterSec||60));
    rcSet('rc-fallback-sec',d.unclaimedFallbackSec);
    const net=d.network||{};
    rcSet('rc-net-timeout',net.timeoutSec);
    rcSet('rc-net-resource',net.resourceTimeoutSec);
    rcSet('rc-net-force',net.forceCancelSec);
    rcSet('rc-net-fg',net.foregroundCancelSec);
    rcSet('rc-net-backoff',(net.pullBackoffSec||[1,2,5,10]).join(','));
    rcSet('rc-net-outage-count',net.outageFailCount);
    rcSet('rc-net-outage-alert',net.outageAlertSec);
    $('rc-net-kick').checked=net.networkChangeKick!==false;
    rcSet('rc-level',(d.log||{}).level);
    rcSet('rc-retain',(d.log||{}).retainDays);
    rcSet('rc-batch',(d.log||{}).batchMax);
    rcSet('rc-flush',(d.log||{}).flushSec);
    $('rc-log-upload').checked=(d.log||{}).upload!==false;
    $('rc-wd-upload').checked=(d.watchdog||{}).uploadLogs!==false;
    $('rc-wd-alert').checked=(d.watchdog||{}).alertPush===true;
    $('rc-wd-screen').checked=(d.watchdog||{}).screenOffRelaunch===true;
    $('rc-feat-card').checked=(d.features||{}).groupCard!==false;
    $('rc-feat-nick').checked=(d.features||{}).nickReport!==false;
    $('rc-feat-serial').checked=(d.features||{}).serialSend!==false;
    $('rc-backoff').value=((d.backoffSec||[]).join(' / '))+' 秒';
    const dbg=(d.debug||{});
    rcSet('rc-debug-devices',(dbg.devices||[]).join(', '));
    rcSet('rc-debug-until',dbg.until||'');
    if(msg)msg.textContent='';
    rcLoaded=true;
  }catch(e){if(msg)msg.textContent='读取失败：'+(e.message||e);}
}
async function saveCloudConfig(){
  const msg=$('rc-msg');if(msg)msg.textContent='保存中…';
  const offlineSec=Number($('rc-offline-sec').value);
  if(!Number.isFinite(offlineSec)||offlineSec<60||offlineSec>3600){
    if(msg)msg.textContent='保存失败：掉线阈值必须是 60-3600 秒';
    toast('掉线阈值必须是 60-3600 秒',true);
    return;
  }
  const saveBtn=$('rc-cloud-save');
  if(saveBtn)saveBtn.disabled=true;
  const body={config:{
    pollIntervalSec:Number($('rc-poll').value),
    offlineAfterSec:Math.round(offlineSec),
    unclaimedFallbackSec:Number($('rc-fallback-sec').value||20),
    network:{
      timeoutSec:Number($('rc-net-timeout').value),
      resourceTimeoutSec:Number($('rc-net-resource').value),
      forceCancelSec:Number($('rc-net-force').value),
      foregroundCancelSec:Number($('rc-net-fg').value),
      pullBackoffSec:String($('rc-net-backoff').value||'')
        .split(/[,\s]+/).filter(Boolean).map(Number),
      outageFailCount:Number($('rc-net-outage-count').value),
      outageAlertSec:Number($('rc-net-outage-alert').value),
      networkChangeKick:$('rc-net-kick').checked
    },
    log:{level:$('rc-level').value,upload:$('rc-log-upload').checked,
         batchMax:Number($('rc-batch').value),flushSec:Number($('rc-flush').value),
         retainDays:Number($('rc-retain').value)},
    watchdog:{uploadLogs:$('rc-wd-upload').checked,alertPush:$('rc-wd-alert').checked,
              screenOffRelaunch:$('rc-wd-screen').checked},
    features:{groupCard:$('rc-feat-card').checked,nickReport:$('rc-feat-nick').checked,
              serialSend:$('rc-feat-serial').checked},
    debug:{devices:String($('rc-debug-devices').value||'').split(/[,\s]+/).filter(Boolean),
           until:String($('rc-debug-until').value||'').trim()}
  }};
  try{
    const d=await api('/admin/api/robot/cloud-config',{method:'POST',body:JSON.stringify(body)});
    if(d&&d.ok){
      if(msg)msg.textContent='已保存 v'+d.configVersion+((d.ignored&&d.ignored.length)?('；忽略非法项：'+d.ignored.join(',')):'');
      toast('机器人云端配置已保存');loadCloudConfig();
    }else if(msg){msg.textContent='保存失败：'+((d&&d.error)||'未知错误');}
  }catch(e){if(msg)msg.textContent='保存失败：'+(e.message||e);}
  finally{if(saveBtn)saveBtn.disabled=false;}
}
function rlLevelTag(lv){const m={error:'r',warn:'a',info:'g',debug:'gray'};return '<span class="tag '+(m[lv]||'gray')+'">'+esc(lv||'info')+'</span>';}
const RL_EVENT_NAMES={
  watchdog_action:'看门狗动作（旧格式）',
  watchdog_alive_ok:'看门狗：在岗检查',
  watchdog_alive_skip:'看门狗：心跳暂停',
  watchdog_relaunch:'看门狗：拉起微信',
  plugin_log:'插件日志',
  plugin_debug:'插件调试',
  ka_session_fail:'静音保活会话失败',
  bg_expire:'后台运行时间即将到期',
  ka_state:'静音保活状态',
  ka_play_fail:'静音保活播放失败',
  sys_lock:'收到系统锁屏信号',
  app_resign:'微信失去焦点',
  protected_lock:'系统数据已锁定（锁屏）',
  protected_unlock:'系统数据已解锁（亮屏解锁）',
  lock_monitor_on:'锁屏监听已启动',
  app_bg:'微信进入后台',
  app_fg:'微信回到前台',
  net_change:'网络类型变化',
  poll_watchdog_kick:'轮询看门狗触发补拉',
  hb:'轮询心跳状态',
  poll_net_metrics:'网络请求耗时',
  poll_net_metrics_warn:'网络请求过慢',
  poll_net_kick:'网络恢复后立即补拉',
  poll_network_cancel:'网络切换，作废旧请求',
  poll_force_cancel:'请求超时，强制取消',
  poll_dispatch_force_cancel:'超时兜底，强制取消',
  poll_foreground_cancel:'回到前台，作废旧请求',
  poll_outage:'连续拉取失败（疑似断网）',
  poll_abandon:'作废旧拉取请求',
  poll_start:'开始拉取消息',
  poll_stale_callback:'收到过期请求回调',
  poll_fail:'拉取消息失败',
  poll_ok:'拉取消息成功'
};
const RL_CTX_LABELS={
  kaPlaying:'静音保活播放中',playing:'播放中',protected:'系统数据可访问',
  net:'网络',state:'App状态',polling:'轮询中',pollAge:'距上次轮询',
  lastOkAge:'距上次成功',retry:'重试时间',bgRemain:'iOS后台剩余时间',
  costMs:'耗时',httpcode:'HTTP状态码',errcode:'系统错误码',domain:'错误来源',
  code:'状态码',from:'原网络',to:'当前网络',reason:'原因',expensive:'计费网络',
  failCount:'连续失败次数',backoffMs:'退避等待',via:'取消来源',gen:'请求代号',
  since:'消息游标',items:'本次消息数',timeout:'是否超时',canceled:'是否取消',
  main:'主线程回调',darwin:'系统通知',intervalSec:'间隔',attempt:'尝试次数',
  ageSec:'持续秒数',screen:'屏幕状态',pid:'进程号',action:'动作',level:'级别'
};
const RL_NET_NAMES={wifi:'WiFi',cell:'蜂窝网络',cellular:'蜂窝网络',vpn:'VPN',other:'其他网络',unknown:'未知'};
const RL_APP_STATES={fg:'前台',bg:'后台',inactive:'非活动'};
const RL_REASON_NAMES={
  path_recover:'网络恢复',path_switch:'网络切换',foreground:'回到前台',
  dispatch_after:'超时兜底',timeout:'请求超时',network_change:'网络变化'
};
const RL_BOOL_KEYS={
  kaPlaying:1,playing:1,protected:1,polling:1,expensive:1,
  timeout:1,canceled:1,main:1
};
function rlEventName(r){
  const ev=String(r.event||'');
  return RL_EVENT_NAMES[ev]||ev;
}
function rlCtxValue(k,v){
  if(v===null||v===undefined||v==='')return '';
  const key=String(k||'');
  if(typeof v==='boolean')return v?'是':'否';
  if(RL_BOOL_KEYS[key]&&(v===1||v===0||v==='1'||v==='0'))return Number(v)?'是':'否';
  if(key==='net'||key==='from'||key==='to')return RL_NET_NAMES[String(v)]||String(v);
  if(key==='state')return RL_APP_STATES[String(v)]||String(v);
  if(key==='reason')return RL_REASON_NAMES[String(v)]||String(v);
  if(key==='via')return RL_REASON_NAMES[String(v)]||String(v);
  if(typeof v==='number'||/^-?\d+(\.\d+)?$/.test(String(v))){
    if(/Ms$/.test(key))return v+' 毫秒';
    if(/(Sec|Age|Remain)$/.test(key))return v+' 秒';
  }
  if(typeof v==='object')return JSON.stringify(v);
  return String(v);
}
function rlCtxPairs(r){
  if(!r||!r.ctx)return [];
  let o=null;
  try{o=(typeof r.ctx==='string')?JSON.parse(r.ctx):r.ctx;}catch(e){return [String(r.ctx)];}
  if(!o||typeof o!=='object')return [String(r.ctx)];
  const skip=['ts','time','level','event','action','type','msg','message','text',
              'source','device','deviceId','appVersion','version','osVersion','wxName','model'];
  const out=[];
  Object.keys(o).forEach(function(k){
    if(skip.indexOf(k)>=0)return;
    const text=rlCtxValue(k,o[k]);
    if(text==='')return;
    out.push((RL_CTX_LABELS[k]||k)+'：'+text);
  });
  return out;
}
function rlCtxText(r){return rlCtxPairs(r).join(' · ');}
// 看门狗旧包把整条 JSON 当内容传上来，人看不懂；这里翻成一句大白话。
function rlDetail(r){
  const ev=String(r.event||''),msg=String(r.msg||''),src=String(r.source||'');
  if(ev==='watchdog_action'||(src==='watchdog'&&msg.trim().charAt(0)==='{')){
    let o=null;try{o=JSON.parse(msg);}catch(e){o=null;}
    if(o&&typeof o==='object'){
      const act=String(o.action||''),res=String(o.result||'ok');
      const age=Number(o.age||0),pid=Number(o.pid||0),reason=String(o.reason||'');
      let txt='';
      if(act==='alive_ok')txt='微信运行正常，心跳 '+age+' 秒，没动手';
      else if(act==='alive_skip')txt='微信进程还在'+(pid?'（pid '+pid+'）':'')+'，心跳暂停 '+age+' 秒；没杀、也没抢前台';
      else if(act==='relaunch')txt='微信不在运行，'+(res==='ok'?'亮屏已自动拉起成功':'拉起失败（launcher 没起来）')+'，当时心跳中断 '+age+' 秒';
      else txt='看门狗动作：'+(act||'未知')+'（结果 '+res+(reason?'，原因 '+reason:'')+'）';
      return esc(txt)+'<div class="subtitle">'+esc(String(o.ts||''))+' · 构建 '+esc(String(o.build||'-'))+'</div>';
    }
    return esc(msg);
  }
  return esc(msg)+rlCtxExtra(r);
}
function rlCtxExtra(r){
  const text=rlCtxText(r);
  return text ? '<div class="subtitle">'+esc(text)+'</div>' : '';
}
async function loadRobotLogs(){
  const cnt=$('rl-count');if(cnt)cnt.textContent='查询中…';
  const p=new URLSearchParams();
  const src=$('rl-source').value,lv=$('rl-level').value,q=$('rl-q').value.trim(),dt=$('rl-date').value;
  if(src)p.set('source',src);if(lv)p.set('level',lv);if(q)p.set('q',q);if(dt)p.set('date',dt);
  p.set('limit','300');
  try{
    const d=await api('/admin/api/robot/logs?'+p.toString());
    if(!d||!d.ok)throw new Error((d&&d.error)||'查询失败');
    if(cnt)cnt.textContent='共 '+d.count+' 条（上限300，默认近7天）';
    STATE.robotLogs=d.items||[];
    const tb=$('robot-logs').querySelector('tbody');
    if(!d.items||!d.items.length){tb.innerHTML='<tr><td colspan="5" class="muted">没有匹配日志</td></tr>';return;}
    tb.innerHTML=d.items.map(function(r){
      const who=esc((r.source||'')+' / '+(r.device||'')+(r.appVersion?(' v'+r.appVersion):''));
      const detail=rlDetail(r);
      return '<tr><td style="white-space:nowrap">'+esc(r.recvAt||r.ts||'')+'</td>'+
        '<td style="white-space:nowrap">'+who+'</td><td>'+rlLevelTag(r.level)+'</td>'+
        '<td style="white-space:nowrap">'+esc(rlEventName(r))+'</td><td style="min-width:260px">'+detail+'</td></tr>';
    }).join('');
  }catch(e){if(cnt)cnt.textContent='查询失败：'+(e.message||e);}
}
/* ---------- 机器人队列记录 + 日志导出 ---------- */
const RQ_PAGE_SIZE=100;
let RQ_ITEMS=[],RQ_PAGE=1,RQ_DATA={},RQ_REQ_SEQ=0,RQ_FILTER='all',RQ_BADGE_TS=0;
function rqChip(s,reason,finish){
  const st=String(s||''),fr=String(finish||'');
  if(st==='delivered')return '<span class="chip green"><span class="dot"></span>已送达</span>';
  if(st==='claimed')return '<span class="chip blue"><span class="dot"></span>已领取中，待发送</span>';
  if(st==='pending'||st==='queued')return '<span class="chip amber"><span class="dot"></span>待领取</span>';
  if(st==='cancelled'){
    if(fr==='admin_cancel')
      return '<span class="chip gray"><span class="dot"></span>已作废</span>';
    if(fr.indexOf('no_target')===0||fr.indexOf('invalid_target')===0)
      return '<span class="chip red"><span class="dot"></span>永久失败</span>';
    return '<span class="chip amber"><span class="dot"></span>已转备选（超时未送达）</span>';
  }
  return '<span class="chip">'+esc(st||'—')+'</span>';
}
function rqGoPage(p){
  const pages=Number(RQ_DATA.pages)||1;
  RQ_PAGE=Math.max(1,Math.min(pages,Number(p)||1));
  loadRobotQueue();
}
function rqActionHtml(r){
  const st=String(r.status||'');
  const id=Number(r.id||0);
  if(st==='pending'||st==='queued')
    return '<button type="button" class="btn ghost sm danger" onclick="rqCancel('+id+',false)">作废</button>';
  if(st==='claimed')
    return '<button type="button" class="btn ghost sm danger" onclick="rqCancel('+id+',true)">强制作废</button>';
  return '<button type="button" class="btn ghost sm danger" onclick="rqDelete('+id+')">删除</button>';
}
function rqFilterQuery(){
  if(RQ_FILTER==='active')return {active:'1'};
  if(RQ_FILTER==='claimed')return {status:'claimed'};
  if(RQ_FILTER==='pending')return {status:'pending,queued'};
  if(RQ_FILTER==='terminal')return {status:'delivered,cancelled,expired,dead,fallback,failed'};
  return {};
}
function rqSetFilter(f){
  RQ_FILTER=['all','active','claimed','pending','terminal'].includes(f)?f:'all';
  RQ_PAGE=1;
  document.querySelectorAll('#rq-filter [data-rqf]').forEach(b=>b.classList.toggle('on',b.dataset.rqf===RQ_FILTER));
  loadRobotQueue();
}
async function loadRobotQueue(){
  const seq=++RQ_REQ_SEQ;
  const tb=$('robot-queue');if(!tb)return;
  const sm=$('rq-summary');
  try{
    const q=new URLSearchParams(Object.assign(
      {page:String(RQ_PAGE),pageSize:String(RQ_PAGE_SIZE)},rqFilterQuery()));
    const d=await api('/admin/api/robot/queue?'+q.toString());
    if(seq!==RQ_REQ_SEQ)return;
    if(!d||!d.ok)throw new Error((d&&d.error)||'读取失败');
    RQ_DATA=d;
    RQ_PAGE=Number(d.page)||1;
    RQ_ITEMS=d.items||[];
    const body=tb.querySelector('tbody');
    if(!RQ_ITEMS.length){body.innerHTML='<tr><td colspan="7" class="muted">当前筛选下没有记录</td></tr>';}
    else body.innerHTML=RQ_ITEMS.map(function(r){
      const why=[r.lastError,r.finishReason].filter(Boolean).join(' / ')||'—';
      return '<tr><td style="white-space:nowrap">'+esc(subsDeliveryTime(r.at||r.claimedAt||r.deliveredAt||r.finishedAt))+'</td>'+
        '<td>'+esc(r.title||'—')+'</td>'+
        '<td>'+rqChip(r.status,r.lastError,r.finishReason)+'</td>'+
        '<td>'+esc(String(r.claimCount||0))+'</td>'+
        '<td class="muted">'+esc(why)+'</td>'+
        '<td class="muted">'+esc(r.target||'—')+'</td>'+
        '<td style="white-space:nowrap"><div class="row" style="gap:6px;flex-wrap:wrap">'+rqActionHtml(r)+'</div></td></tr>';
    }).join('');
    if(sm){
      sm.textContent='当前筛选 '+(d.total||0)+' 条；全量在途 '+(d.active||0)+
        '（待领取 '+(d.pending||0)+'、领取中 '+(d.claimed||0)+'）、已终结 '+(d.terminal||0)+
        '；第 '+(d.page||1)+'/'+(d.pages||1)+' 页；最近手机拉取 '+(d.lastPullAt||'—')+'。';
    }
    const pager=$('rq-pager');
    if(pager){
      pager.innerHTML=(typeof deliveryPagerHtml==='function')
        ?deliveryPagerHtml(d.page,d.pages,'rqGoPage'):'';
    }
    renderQueueBadges(d);
  }catch(e){
    if(seq!==RQ_REQ_SEQ)return;
    const body=tb.querySelector('tbody');
    if(body)body.innerHTML='<tr><td colspan="7" class="muted">读取失败：'+esc(e.message||'')+'</td></tr>';
  }
}
function renderQueueBadges(d){
  const active=Number((d&&d.active!=null)?d.active:(((d&&d.pending)||0)+((d&&d.claimed)||0)))||0;
  const badge=$('rq-tab-badge');
  if(badge){
    badge.textContent=active>99?'99+':String(active);
    badge.classList.toggle('hidden',active===0);
  }
  const entry=$('rc-queue-entry'),cnt=$('rc-queue-count');
  if(entry&&cnt){
    cnt.textContent=String(active);
    entry.classList.toggle('hidden',active===0);
  }
  RQ_BADGE_TS=Date.now();
}
async function refreshQueueBadge(force){
  const now=Date.now();
  if(!force&&now-RQ_BADGE_TS<15000)return;
  try{
    const d=await api('/admin/api/robot/queue?page=1&pageSize=1');
    if(d&&d.ok)renderQueueBadges(d);
  }catch(e){/* 角标静默失败，不打扰主流程 */}
}
function gotoRobotQueue(){
  if(typeof activateTab==='function')activateTab('deliveries');
  if(typeof switchDeliveryTab==='function')switchDeliveryTab('queue');
}
async function rqCancel(id,claimed){
  if(!id)return;
  const msg=claimed
    ? '这条消息已被手机领取但一直没回执（可能反复发送失败）。\n强制作废后插件不再重试，也不会再走备选补发；确定作废 #'+id+' ？'
    : '作废 #'+id+' 后插件不再领取/发送。确定？';
  if(!confirm(msg))return;
  try{
    const d=await api('/admin/api/robot/queue/cancel',{method:'POST',body:JSON.stringify({id:id})});
    if(!d||!d.ok)throw new Error((d&&(d.message||d.error))||'作废失败');
    toast('已作废 #'+id);
    await loadRobotQueue();
    refreshQueueBadge(true);
  }catch(e){toast('作废失败：'+(e.message||'网络错误'),true)}
}
async function rqDelete(id){
  if(!id)return;
  if(!confirm('彻底删除队列记录 #'+id+' ？删除后不可恢复（不影响已经发出的消息）。'))return;
  try{
    const d=await api('/admin/api/robot/queue/delete',{method:'POST',body:JSON.stringify({id:id})});
    if(!d||!d.ok)throw new Error((d&&(d.message||d.error))||'删除失败');
    toast('已删除 #'+id);
    await loadRobotQueue();
    refreshQueueBadge(true);
  }catch(e){toast('删除失败：'+(e.message||'网络错误'),true)}
}
async function rqClearTerminal(){
  const n=Number(RQ_DATA.terminal||0);
  if(!n){toast('没有已终结记录可清理');return;}
  if(!confirm('清理全部 '+n+' 条已终结记录（已送达/已取消/备选/失败）？在途消息会保留。'))return;
  try{
    const d=await api('/admin/api/robot/queue/clear-terminal',{method:'POST',body:JSON.stringify({})});
    if(!d||!d.ok)throw new Error((d&&(d.message||d.error))||'清理失败');
    toast('已清理 '+(d.removed||0)+' 条');
    RQ_PAGE=1;
    await loadRobotQueue();
    refreshQueueBadge(true);
  }catch(e){toast('清理失败：'+(e.message||'网络错误'),true)}
}
function exportRobotLogs(){
  const rows=STATE.robotLogs||[];
  if(!rows.length){toast('先点“查询日志”，有结果再导出',true);return;}
  const head=['时间','来源','设备','版本','级别','事件','内容'];
  const q=function(v){const t=String(v==null?'':v).replace(/"/g,'""');return '"'+t+'"';};
  const lines=[head.map(q).join(',')].concat(rows.map(function(r){
    return [r.recvAt||r.ts||'',r.source||'',r.device||'',r.appVersion||'',r.level||'',
            rlEventName(r),[String(r.msg||''),rlCtxText(r)].filter(Boolean).join('；')].map(q).join(',');
  }));
  const blob=new Blob(['\ufeff'+lines.join('\r\n')],{type:'text/csv;charset=utf-8'});
  const a=document.createElement('a');
  a.href=URL.createObjectURL(blob);
  a.download='机器人日志_'+(new Date().toISOString().slice(0,10))+'.csv';
  document.body.appendChild(a);a.click();
  setTimeout(function(){URL.revokeObjectURL(a.href);a.remove();},1200);
  toast('已导出 '+rows.length+' 条');
}

(function(){
  const box=$('robot-cloud-box');
  if(box)box.addEventListener('toggle',function(){if(box.open&&!rcLoaded)loadCloudConfig();});
  const sv=$('rc-cloud-save');if(sv)sv.onclick=saveCloudConfig;
  const se=$('rl-search');if(se)se.onclick=loadRobotLogs;
  const ex=$('rl-export');if(ex)ex.onclick=exportRobotLogs;
  const rq=$('rq-refresh');if(rq)rq.onclick=loadRobotQueue;
  const rqc=$('rq-clear-terminal');if(rqc)rqc.onclick=rqClearTerminal;
})();
$('robot-save').onclick=saveRobot;
$('robot-test').onclick=testRobotAdmin;

/* ---------- 企业微信 ---------- */
const WECOM_MODULES=[['meter','电表告警'],['house','房源动态'],['todo','待办提醒'],['business','经营提醒']];
function wecomModuleName(k){const x=WECOM_MODULES.find(y=>y[0]===k);return x?x[1]:k}
function wecomChkBoxes(prefix,values){return WECOM_MODULES.map(([k,name])=>`<label class="chk"><input type="checkbox" id="${prefix}-${k}" ${(!values||values[k]!==false)?'checked':''}>${name}</label>`).join('')}
function readWeComChecks(prefix){const out={};WECOM_MODULES.forEach(([k])=>{const el=$(prefix+'-'+k);if(el)out[k]=el.checked});return out}
async function loadWeCom(){
  let d;try{d=await api('/admin/api/push/wecom')}catch(e){$('wecom-status').innerHTML='<span class="muted">读取失败：'+esc(e.message||e)+'</span>';return}
  STATE.wecom=d;
  if(!d.ok){$('wecom-status').innerHTML='<span class="muted">读取失败：'+esc(d.error||'未知错误')+'</span>';return}
  const s=d.settings||{},r=d.relay||{};
  $('wecom-enabled').checked=!!s.enabled;$('wecom-relay-url').value=s.relayUrl||'';
  $('wecom-robot-alert').checked=!!s.offlineAlert;$('wecom-alert-touser').value=s.alertTouser||r.touser||'';
  $('wecom-corpid').value='';$('wecom-corpid').placeholder=r.corpid_set?('已保存：'+(r.corpid||'****')):'企业ID';
  $('wecom-agentid').value=r.agentid||'';$('wecom-touser').value=r.touser||'';$('wecom-secret').value='';
  const relayTag=r.ok?`<span class="tag ${r.configured?'g':'a'}">${r.configured?'中继已配置':'中继未配置'}</span>`:`<span class="tag r">中继读取失败</span><span class="muted">${esc(r.message||r.error||'')}</span>`;
  const robotTag=s.robotEnabled?`<span class="tag ${s.robotOnline?'g':'r'}">机器人${s.robotOnline?'在线':'掉线'}</span>`:'<span class="tag gray">机器人关闭</span>';
  const alertTag=`<span class="tag ${s.offlineAlert?'a':'gray'}">掉线通知${s.offlineAlert?'已开':'未开'}</span>`;
  $('wecom-status').innerHTML=`<div class="row" style="gap:8px"><span class="tag ${s.enabled?'g':'r'}">通道${s.enabled?'开启':'关闭'}</span>${relayTag}${robotTag}${alertTag}<span class="tag gray">AgentId ${esc(r.agentid||'—')}</span><span class="tag ${s.followQrAvailable?'g':'gray'}">关注码${s.followQrAvailable?'已上传':'未上传'}</span><span class="muted">默认接收人：${esc(r.touser||'未设置')}</span></div><div class="subtitle" style="margin-top:6px">中继地址：${esc(s.relayUrl||'—')}${r.public_url?' · 公网入口：'+esc(r.public_url):''}${s.robotLastPullAt?' · 机器人最近拉取：'+esc(s.robotLastPullAt):' · 机器人还没有拉取过'}</div>`;
  renderWeComUsers(d.users||[]);loadWeComQR();
}
async function loadWeComQR(){
  const host=$('wecom-qr-preview');if(!host)return;
  const q=await api('/admin/api/push/wecom/qr');
  if(!q.ok){host.innerHTML='<span class="muted">还没有上传关注码；上传后 App 接入成功会自动弹出。</span>';$('wecom-qr-info').textContent='';return}
  const src=q.data||q.url||'';
  host.innerHTML=src?`<img src="${esc(src)}" alt="微信关注码"><span class="subtitle">${esc(q.updatedAt||'')}</span>`:'<span class="muted">关注码为空</span>';
  $('wecom-qr-info').textContent=q.updatedAt?('更新于 '+q.updatedAt):'';
}
function renderWeComUsers(users){
  $('wecom-users').querySelector('tbody').innerHTML=users.map((u,i)=>{
    const mods=WECOM_MODULES.map(([k,name])=>`<span class="tag ${u.modules&&u.modules[k]!==false?'g':'gray'}">${name}${u.modules&&u.modules[k]!==false?'✓':'✕'}</span>`).join(' ');
    const pushOn=u.pushEnabled!==false;
    const st=u.lastError?`<span class="tag r">失败</span><div class="subtitle">${esc(u.lastError)}</div>`:(u.lastOkAt?`<span class="tag g">已联通</span><div class="subtitle">${esc(u.lastOkAt)}</div>`:(u.userId?'<span class="tag a">待测试</span>':'<span class="tag gray">未接入</span>'));
    return `<tr><td><div class="room-cell"><span class="landlord-avatar" style="width:28px;height:28px">${esc((u.username||'?').slice(-1))}</span><span class="room-txt"><b>${esc(u.username||'未命名')}</b><span>${esc(u.tokenMasked||'')}</span></span></div></td><td>${u.userId?`<code>${esc(u.userId)}</code>`:'<span class="muted">未填写</span>'}</td><td><label class="chk" style="padding:3px 7px;margin:0;font-weight:600" title="${pushOn?'关闭后该用户的企业微信推送停止':'用户推送权限已关闭，本通道暂不投递'}"><input type="checkbox" ${u.enabled?'checked':''} onchange="toggleWeComUser('${esc(u.userToken)}',this.checked)">${pushOn?(u.enabled?'开':'关'):'权限关'}</label></td><td>${mods}</td><td>${st}</td><td><div class="row-actions"><button class="row-btn" onclick="wecomUserSettings(${i})">设置</button><button class="row-btn danger" onclick="removeWeComUser('${esc(u.userToken)}')">移除</button></div></td></tr>`;
  }).join('')||'<tr><td colspan="6"><div class="empty"><svg class="ico"><use href="#i-building"/></svg><div>暂无接入用户</div></div></td></tr>';
}
async function toggleWeComUser(token,checked){
  const list=(STATE.wecom&&STATE.wecom.users)||[];
  const u=list.find(x=>String(x.userToken)===String(token));
  if(!u){loadWeCom();return}
  const r=await api('/admin/api/push/wecom/users/'+encodeURIComponent(token),{method:'POST',body:JSON.stringify({userId:u.userId||'',enabled:!!checked,modules:u.modules||{}})});
  if(r.ok){toast(checked?'企业微信推送已开启':'企业微信推送已关闭');loadWeCom();loadPush()}
  else{toast('失败：'+(r.message||r.error||'未知错误'),true);loadWeCom()}
}
function wecomUserSettings(i){
  const u=(STATE.wecom&&STATE.wecom.users||[])[i];if(!u)return;
  openModal(`<h3>${esc(u.username||'未命名')} · 企业微信接入</h3>
    <div class="field"><label>企业微信 UserID</label><input id="wu-userid" value="${esc(u.userId||'')}" placeholder="企业微信通讯录里的成员账号"></div>
    <div class="field"><label>通道开关</label><label class="chk"><input type="checkbox" id="wu-enabled" ${u.enabled?'checked':''}> 开启企业微信推送</label></div>
    <div class="field"><label>接收板块</label>${wecomChkBoxes('wu-mod',u.modules)}</div>
    ${u.pushEnabled===false?'<p class="subtitle" style="color:var(--red)">该用户的推送权限已关闭：企业微信通道即使开启也不会投递，请先到「用户与权限」开启推送权限。</p>':''}
    <p class="subtitle">保存后请在通道顶部点「测试（仅管理员）」；后台测试不会发给普通用户。</p>
    <div class="row"><button class="btn primary" id="m-ok">保存</button><button class="btn ghost" onclick="closeModal()">取消</button></div>`,
    async()=>{
      const r=await api('/admin/api/push/wecom/users/'+encodeURIComponent(u.userToken),{method:'POST',body:JSON.stringify({userId:$('wu-userid').value.trim(),enabled:$('wu-enabled').checked,modules:readWeComChecks('wu-mod')})});
      closeModal();if(r.ok){toast('企业微信接入已保存');loadWeCom();loadPush()}else toast('失败：'+(r.message||r.error||'未知错误'),true);
    });
}
async function saveWeCom(){
  const relay={corpid:$('wecom-corpid').value.trim(),agentid:$('wecom-agentid').value.trim(),secret:$('wecom-secret').value.trim(),touser:$('wecom-touser').value.trim()};
  const body={enabled:$('wecom-enabled').checked,relayUrl:$('wecom-relay-url').value.trim(),
    offlineAlert:$('wecom-robot-alert').checked,alertTouser:$('wecom-alert-touser').value.trim()};
  if(Object.values(relay).some(v=>v))body.relay=relay;
  const r=await api('/admin/api/push/wecom',{method:'POST',body:JSON.stringify(body)});
  if(r.ok){toast('企业微信配置已保存');loadWeCom()}else toast('保存失败：'+(r.message||r.error||'未知错误'),true);
}
async function testWeCom(){
  $('wecom-test-result').textContent='发送中…';
  const r=await api('/admin/api/push/wecom/test',{method:'POST',body:JSON.stringify({})});
  const who=(r.recipients||[]).map(x=>x.username||x.tokenMasked).join('、');
  $('wecom-test-result').textContent=r.ok?`已发管理员：${who||'—'}`:(r.message||r.error||'发送失败');
  loadWeCom();
}
async function testWeComRobotAlert(){
  $('wecom-test-result').textContent='发送掉线告警测试…';
  const target=($('wecom-alert-touser').value||'').trim();
  if(target) await saveWeCom();
  const r=await api('/admin/api/push/wecom/robot-alert/test',{method:'POST',body:JSON.stringify({})});
  $('wecom-test-result').textContent=r.ok?`掉线告警测试已发：${r.target||'—'}`:(r.message||r.error||'发送失败');
  loadWeCom();
}
async function removeWeComUser(token){
  if(!await uiConfirm('移除该用户的企业微信接入？\n\n将清空 UserID、昵称和接入状态，列表中也不再显示；如果只是暂时停止推送，请取消并用列表里的开关关闭。\nBark/微信不受影响。',{okText:'确认移除'}))return;
  const r=await api('/admin/api/push/wecom/users/'+encodeURIComponent(token)+'/remove',{method:'POST'});
  if(r.ok){toast('已移除企业微信接入');loadWeCom();loadPush()}else toast(r.error||'移除失败',true);
}
function readImageAsDataURL(file,maxSide,cb){
  const img=new Image(),reader=new FileReader();
  reader.onload=()=>{img.onload=()=>{
    let w=img.width,h=img.height;const scale=Math.min(1,maxSide/Math.max(w,h));w=Math.round(w*scale);h=Math.round(h*scale);
    const c=document.createElement('canvas');c.width=w;c.height=h;c.getContext('2d').drawImage(img,0,0,w,h);cb(c.toDataURL('image/png'));
  };img.src=reader.result};reader.readAsDataURL(file);
}
async function uploadWeComQR(){
  const f=$('wecom-qr-file').files[0];
  if(!f){toast('先选择二维码图片');return}
  if(!f.type.startsWith('image/')){toast('请选择图片文件',true);return}
  readImageAsDataURL(f,800,async data=>{
    const r=await api('/admin/api/push/wecom',{method:'POST',body:JSON.stringify({followQrData:data})});
    if(r.ok){toast('关注码已上传');loadWeCom()}else toast('上传失败：'+(r.message||r.error||'未知错误'),true);
  });
}
async function clearWeComQR(){
  if(!await uiConfirm('清除已上传的微信关注码？',{okText:'清除'}))return;
  const r=await api('/admin/api/push/wecom',{method:'POST',body:JSON.stringify({followQrData:''})});
  if(r.ok){toast('已清除');loadWeCom()}else toast('清除失败：'+(r.message||r.error||'未知错误'),true);
}
$('wecom-refresh').onclick=loadWeCom;
$('wecom-save').onclick=saveWeCom;
$('wecom-test').onclick=testWeCom;
$('wecom-robot-alert-test').onclick=testWeComRobotAlert;
$('wecom-qr-upload').onclick=uploadWeComQR;
$('wecom-qr-clear').onclick=clearWeComQR;
$('push-refresh').onclick=loadPush;
$('push-settings-save').onclick=savePushSettings;
$('push-send').onclick=sendAdminNotice;
$('push-send-user').onchange=fillSendDevices;

/* ---------- 用户推送设置 ---------- */
function pushUserSettings(ui){
  const u=STATE.push.users[ui];if(!u)return;
  const pushEnabled=u.pushEnabled??u.enabled;
  const wechatState=u.wechat?.configured?`已配置${u.wechat?.enabled?' · 开':' · 关'}`:'未配置';
  const wecomState=u.wecom?.userId?`已绑定${u.wecom?.enabled?' · 开':' · 关'}`:'未绑定';
  openModal(`<h3>${esc(u.username||'未命名用户')} · 推送权限</h3>
    <div class="field"><label>允许服务器向该用户推送（总权限）</label><select id="pu-enabled"><option value="1" ${pushEnabled?'selected':''}>开启</option><option value="0" ${!pushEnabled?'selected':''}>关闭</option></select></div>
    <p class="subtitle">这是管理员硬闸：关闭后四个通道全部停止，任何板块、主通道和备选通道都不再生效；App 会显示“管理员已关闭”，用户自己打不开。重新开启后按订阅管理恢复。</p>
    <div class="hint-box">当前通道：Bark ${u.bark?.enabled===false?'已关闭':(u.bark?.configured?'已配置':'未配置')} · 微信 ${esc(wechatState)} · 企微 ${esc(wecomState)}。<br>板块由「订阅管理」统一决定，这里不再单独设置 Bark 板块开关。设备级例外在设备弹窗的“高级”里。</div>
    <div class="row"><button class="btn primary" id="m-ok">保存</button><button class="btn ghost" onclick="closeModal()">取消</button></div>`,
    async()=>{
      const r=await api(`/admin/api/push/users/${encodeURIComponent(u.userToken)}/prefs`,{method:'POST',body:JSON.stringify({enabled:$('pu-enabled').value==='1'})});
      closeModal();if(r.ok){toast('推送权限已保存');loadPush()}else toast('失败：'+(r.detail||r.error),true);
    });
}
function pushUserSettingsById(i){pushUserSettings(i)}
async function toggleBarkDevice(ui,di,checked){
  const u=STATE.push.users[ui],dv=u.devices[di];
  if(!checked&&!await uiConfirm(`关闭设备「${dv.name||dv.deviceId}」的全部推送？`,{okText:'关闭设备'})){loadPush();return}
  const r=await api(`/admin/api/push/users/${encodeURIComponent(u.userToken)}/devices/${encodeURIComponent(dv.deviceId)}`,{method:'POST',body:JSON.stringify({enabled:checked})});
  if(r.ok){toast(checked?'设备推送已开启':'设备推送已关闭');loadPush()}else{toast('失败：'+(r.detail||r.error||'未知错误'),true);loadPush()}
}
function pushDeviceSettings(ui,di){
  const u=STATE.push.users[ui],dv=u.devices[di];if(!dv)return;
  openModal(`<h3>${esc(dv.name||'接收设备')} · 订阅板块</h3>
    <div class="field"><label>设备名称</label><input id="pd-name" value="${esc(dv.name||'')}"></div>
    <div class="field"><label>设备总开关</label><select id="pd-enabled"><option value="1" ${dv.enabled?'selected':''}>开启</option><option value="0" ${!dv.enabled?'selected':''}>关闭</option></select></div>
    <details class="guide"><summary>高级：这台设备的板块例外</summary><p class="subtitle" style="margin-top:8px">默认继承用户板块；只有某台设备需要单独关掉某个板块时才改这里。房源板块接入关闭时，房源选项不可用。</p><div class="row" style="gap:8px;flex-wrap:wrap">${chkBoxes('pd-mod',dv.modules,u.houseAccess?[]:['house'])}</div></details>
    <div class="row"><button class="btn primary" id="m-ok">保存</button><button class="btn danger ghost" onclick="pushRemoveDevice(${ui},${di})">移除设备</button><button class="btn ghost" onclick="closeModal()">取消</button></div>`,
    async()=>{
      const r=await api(`/admin/api/push/users/${encodeURIComponent(u.userToken)}/devices/${encodeURIComponent(dv.deviceId)}`,{method:'POST',body:JSON.stringify({enabled:$('pd-enabled').value==='1',name:$('pd-name').value,modules:readChecks('pd-mod')})});
      closeModal();if(r.ok){toast('设备设置已保存');loadPush()}else toast('失败：'+(r.detail||r.error),true);
    });
}
async function pushRemoveDevice(ui,di){
  const u=STATE.push.users[ui],dv=u.devices[di];
  if(!await uiConfirm(`确认移除设备 ${dv.name||dv.deviceId}？`,{okText:'移除设备'}))return;
  const r=await api(`/admin/api/push/users/${encodeURIComponent(u.userToken)}/devices/${encodeURIComponent(dv.deviceId)}/remove`,{method:'POST'});
  closeModal();if(r.ok){toast('设备已移除');loadPush()}else toast('失败：'+(r.detail||r.error),true);
}

/* ---------- 发送通知 ---------- */
function openSendDrawer(mode='single'){
  $('send-modal').classList.add('on');
  switchSendMode(mode);
  if(!STATE.push)loadPush();else fillSendUsers();
  loadTarget();
}
function closeSendDrawer(){$('send-modal').classList.remove('on')}
function switchSendMode(mode){
  document.querySelectorAll('#push-send-mode button').forEach(b=>b.classList.toggle('on',b.dataset.mode===mode));
  $('send-single').classList.toggle('hidden',mode!=='single');
  $('send-batch').classList.toggle('hidden',mode!=='batch');
}
document.querySelectorAll('#push-send-mode button').forEach(b=>b.onclick=()=>switchSendMode(b.dataset.mode));
const pushSendOpenBtn=$('push-send-open');if(pushSendOpenBtn)pushSendOpenBtn.onclick=()=>openSendDrawer('single');
$('send-modal')?.addEventListener('click',e=>{if(e.target.id==='send-modal')closeSendDrawer()});
function fillSendUsers(){
  const users=(STATE.push&&STATE.push.users)||[];
  const el=$('push-send-user');if(!el)return;
  el.innerHTML=users.map(u=>`<option value="${esc(u.userToken)}">${esc(u.username||u.tokenMasked||u.userToken.slice(0,12))}</option>`).join('');
  fillSendDevices();
}
function fillSendDevices(){
  const users=(STATE.push&&STATE.push.users)||[];
  const u=users.find(x=>x.userToken===$('push-send-user').value);
  $('push-send-device').innerHTML='<option value="">全部设备</option>'+(u?(u.devices||[]).map(d=>`<option value="${esc(d.deviceId)}">${esc(d.name||d.deviceId)}</option>`).join(''):'');
}
async function savePushSettings(){
  const d=await api('/admin/api/push/settings',{method:'POST',body:JSON.stringify({icon:$('push-icon').value.trim()})});
  if(d.ok){toast('Bark 自定义图标已保存');loadPushSettings()}else toast(d.error||'保存失败',true);
}
async function sendAdminNotice(){
  const token=$('push-send-user').value,dev=$('push-send-device').value;
  const channels=readChannelChecks('push-send-ch');
  if(!channels.length){toast('至少勾选一个推送通道',true);return}
  const title=$('push-send-title').value,body=$('push-send-body').value;
  const d=await api('/admin/api/push/send',{method:'POST',body:JSON.stringify({userToken:token,deviceIds:dev?[dev]:[],channels,title,body})});
  if(d.ok){toast(`已发送：Bark ${d.sent||0}/${d.total||0} 台设备${d.wechatOk?'，微信已发':''}${d.wecom&&d.wecom.ok?'，企微已发':''}${d.robotOk?'，机器人已入队':''}`);loadRobot();loadPush()}
  else toast(d.error||d.reason||'发送失败',true);
}
async function sendTargetCustom(){
  const tokens=[];(STATE.push?.users||[]).forEach((u,i)=>{const el=$('custom-user-'+i);if(el&&el.checked)tokens.push(u.userToken)});
  if(!tokens.length){toast('先勾选接收用户',true);return}
  const channels=readChannelChecks('target-custom-ch');
  if(!channels.length){toast('至少勾选一个推送通道',true);return}
  const title=$('target-custom-title').value.trim(),body=$('target-custom-body').value.trim();
  if(!title&&!body){toast('标题和正文至少填一项',true);return}
  let ok=0,devices=0,fail=0,robot=0;
  for(const token of tokens){
    const d=await api('/admin/api/push/send',{method:'POST',body:JSON.stringify({userToken:token,deviceIds:[],channels,title,body})});
    if(d.ok){ok++;devices+=Number(d.sent||0);if(d.robotOk)robot++}else fail++;
  }
  const txt=`成功 ${ok}/${tokens.length} 人，送达 ${devices} 台设备${robot?`，机器人 ${robot} 人`:''}${fail?`，失败 ${fail} 人`:''}`;
  $('target-custom-status').textContent=txt;toast(txt,!!fail);
}
$('target-custom-send').onclick=sendTargetCustom;
async function loadTarget(){
  let d;
  try{d=await api('/admin/api/push/overview')}catch(e){return}
  if(!d.ok)return;
  STATE.push=d;
  const users=d.users||[];
  $('backup-recipients').innerHTML=users.map((u,i)=>`<label class="chk"><input type="checkbox" id="backup-user-${i}" value="${esc(u.userToken)}">${esc(u.username||u.tokenMasked)} · ${roleName(u.role)}</label>`).join('')||'<span class="muted">暂无用户</span>';
  $('target-custom-users').innerHTML=users.map((u,i)=>`<label class="chk"><input type="checkbox" id="custom-user-${i}" value="${esc(u.userToken)}">${esc(u.username||u.tokenMasked)} · ${roleName(u.role)}</label>`).join('')||'<span class="muted">暂无用户</span>';
  await loadBackupNotify();
}

/* ---------- 通知模板 ---------- */
const TPL_MODULES={system:'tpl-system',meter:'tpl-meter',house:'tpl-house',business:'tpl-business',todo:'tpl-todo'};
const TPL_TITLES={system:'系统通知',meter:'电表通知',house:'房源通知',business:'经营通知',todo:'待办通知'};
async function loadPushSettings(){
  try{
    const d=await api('/admin/api/push/settings');STATE.pushSettings=d;
    const icon=$('push-icon');if(icon)icon.value=(d.settings&&d.settings.icon)||'';
    renderAllTemplates();fillSendUsers();
  }catch(e){}
}
function renderAllTemplates(){Object.keys(TPL_MODULES).forEach(renderModuleTemplates)}
function renderModuleTemplates(module){
  const host=$(TPL_MODULES[module]);if(!host)return;
  const mod=(STATE.pushSettings&&STATE.pushSettings.modules||[]).find(m=>m.module===module);
  if(!mod||!mod.events.length){host.innerHTML='<p class="muted">这个板块还没有可编辑的事件</p>';return}
  const rows=mod.events.map(e=>{
    const t=e.template||{};
    const docMap={};
    (e.placeholderDocs||[]).forEach(d=>{if(d&&d.key)docMap[d.key]=d.desc||''});
    const ph=(e.placeholders||[]).map(x=>`<div class="ph-item"><code>${esc(x)}</code>${docMap[x]?`<span>${esc(docMap[x])}</span>`:''}</div>`).join('');
    const evName={'meter:low':'低电量通知','meter:recharge':'充值提醒'}[e.key]||e.name;
    return `<div class="tpl-row tpl-card-v2 no-group" data-key="${esc(e.key)}">
      <section class="tpl-meta-col">
        <div class="ev-name">${esc(evName)}</div>
        <div class="ph"><div class="ph-h">可用占位符与说明</div>${ph||'<span class="muted">无</span>'}</div>
      </section>
      <section class="tpl-edit-col">
        <div class="field"><div class="lbl">标题模板</div><input class="tpl-title" placeholder="{title}" value="${esc(t.title||'')}"></div>
        <div class="field"><div class="lbl">正文模板</div><textarea class="tpl-body" placeholder="{body}">${esc(t.body||'')}</textarea></div>
      </section>
      <section class="tpl-preview-col">
        <div class="tpl-preview-box" data-preview="${esc(e.key)}"><div class="lbl">文案预览</div><div class="pv-title">${esc(e.previewTitle||e.sampleTitle||'')}</div><div class="pv-body">${esc(e.previewBody||e.sampleBody||'')}</div></div>
      </section>
      <section class="tpl-act tpl-actions-col"><button class="btn soft-test sm tpl-preview" data-key="${esc(e.key)}">预览</button><button class="btn soft-test sm tpl-test" data-key="${esc(e.key)}">测试这条</button></section>
    </div>`;
  }).join('');
  host.innerHTML=`<div class="tpl-box"><div class="tpl-head"><span class="tpl-tip">所有通道共用这一套文案（BARK / 微信公众号 / 企业微信 / 微信机器人）</span></div>${rows}<div class="tpl-actions"><button class="btn primary save-tpl">保存本板块文案</button><span class="tpl-tip">保存后四个通道立即生效</span></div></div>`;
  host.querySelector('.save-tpl').onclick=()=>saveModuleTemplates(module);
  host.querySelectorAll('.tpl-test').forEach(btn=>btn.onclick=()=>testTemplateRow(module,btn.dataset.key,btn));
  host.querySelectorAll('.tpl-preview').forEach(btn=>btn.onclick=()=>previewTemplateRow(btn.closest('.tpl-row'),btn.dataset.key));
}
function renderTemplatePreview(row,doc){
  if(!row||!doc||!doc.ok)return;
  const box=row.querySelector('.tpl-preview-box');if(!box)return;
  box.innerHTML=`<div class="lbl">当前文案预览</div><div class="pv-title">${esc(doc.title||'')}</div><div class="pv-body">${esc(doc.body||'')}</div>`;
}
async function previewTemplateRow(row,key){
  if(!row)return;
  const title=row.querySelector('.tpl-title').value.trim();
  const body=row.querySelector('.tpl-body').value.trim();
  try{
    const d=await api('/admin/api/push/template/preview',{method:'POST',body:JSON.stringify({key,title,body})});
    renderTemplatePreview(row,d);
  }catch(e){}
}
async function previewModuleTemplates(module){
  const host=$(TPL_MODULES[module]);if(!host)return;
  await Promise.all([...host.querySelectorAll('.tpl-row[data-key]')].map(row=>previewTemplateRow(row,row.dataset.key)));
}
async function testTemplateRow(module,key,btn){
  const row=btn.closest('.tpl-row');const title=row.querySelector('.tpl-title').value.trim();const body=row.querySelector('.tpl-body').value.trim();
  const saved=await api('/admin/api/push/settings',{method:'POST',body:JSON.stringify({template:{[key]:{title,body}}})});
  if(!saved.ok){toast('保存失败：'+(saved.error||'未知错误'),true);return}
  btn.disabled=true;const old=btn.textContent;btn.textContent='发送中…';
  const d=await api('/admin/api/push/template/test',{method:'POST',body:JSON.stringify({key})});
  btn.disabled=false;btn.textContent=old;
  const who=(d.recipients||[]).map(x=>x.username||x.tokenMasked).join('、');
  const tpl=d.templateApplied?`｜已套用 ${d.templateKey}`:`｜默认文案 ${d.templateKey||''}`;
  const ch=d.channel?`｜通道 ${d.channel}`:'';
  toast(d.ok?`模板测试已发管理员：${who||'—'}${ch}${tpl}`:(d.message||d.error||d.reason||'发送失败'),!d.ok);
}
async function saveModuleTemplates(module){
  const host=$(TPL_MODULES[module]);if(!host)return;
  const templates={};
  host.querySelectorAll('.tpl-row[data-key]').forEach(row=>{templates[row.dataset.key]={title:row.querySelector('.tpl-title').value.trim(),body:row.querySelector('.tpl-body').value.trim()}});
  const d=await api('/admin/api/push/settings',{method:'POST',body:JSON.stringify({template:templates})});
  if(d.ok){
    toast('文案已保存，四个通道都生效');
    await loadPushSettings();
    await previewModuleTemplates(module);
  }else toast(d.error||'保存失败',true);
}
function switchNotifyTab(module){
  document.querySelectorAll('#notify-tabs button').forEach(b=>b.classList.toggle('on',b.dataset.tpl===module));
  Object.entries(TPL_MODULES).forEach(([k,id])=>$(id)?.classList.toggle('hidden',k!==module));
}
document.querySelectorAll('#notify-tabs button').forEach(b=>b.onclick=()=>switchNotifyTab(b.dataset.tpl));
$('notify-refresh').onclick=loadPushSettings;
