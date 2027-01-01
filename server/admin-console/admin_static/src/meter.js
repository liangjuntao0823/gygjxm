/* ============================================================
   电表值守 / 服务器 / 审计日志
   ============================================================ */
async function loadMeter(){
  try{
    const [d,c]=await Promise.all([api('/admin/api/meter/tenants'),api('/admin/api/meter/code')]);
    STATE.meterTenants=d.tenants||[];
    const s=d.summary||{};
    STATE.meterSummary=s;
    $('meter-summary').innerHTML=`
      <div class="kpi"><div class="kpi-top"><span class="kpi-label">接入账户</span><span class="kpi-icon"><svg class="ico"><use href="#i-users"/></svg></span></div><div class="kpi-value"><b>${s.tenants||0}</b><small>个</small></div><div class="kpi-sub"><span>${s.active||0} 正常</span><span class="sep"></span><span>${s.paused||0} 暂停</span></div></div>
      <div class="kpi"><div class="kpi-top"><span class="kpi-label">电表总数</span><span class="kpi-icon green"><svg class="ico"><use href="#i-gauge"/></svg></span></div><div class="kpi-value"><b>${s.meters||0}</b><small>块</small></div><div class="kpi-sub"><span>低电量自动预警</span></div></div>
      <div class="kpi"><div class="kpi-top"><span class="kpi-label">推送正常</span><span class="kpi-icon purple"><svg class="ico"><use href="#i-wifi"/></svg></span></div><div class="kpi-value"><b>${s.pushOk||0}</b><small>/ ${s.tenants||0}</small></div><div class="kpi-sub"><span>任一通道可用即正常</span></div></div>
      <div class="kpi"><div class="kpi-top"><span class="kpi-label">推送异常</span><span class="kpi-icon amber"><svg class="ico"><use href="#i-alert-triangle"/></svg></span></div><div class="kpi-value"><b>${s.pushBad||0}</b><small>个</small></div><div class="kpi-sub"><span>${s.pushBad?'需要检查通道配置':'暂无异常'}</span></div></div>`;
    $('meter-push-summary').textContent=`${s.pushOk||0}/${s.tenants||0} 推送正常`;
    $('meter-push-summary').className='chip '+(s.pushBad?'red':'green');
    setNavCount('nav-meter-count',s.meters);
    renderEnrollCode(c);
    loadMeterLibrary();
    loadEmptyHouse();
    const rows=STATE.meterTenants.map((t,i)=>{
      const h=t.hub||{};
      const pushTag=!h.bound?'<span class="tag gray">未绑定</span>':h.pushOk?'<span class="tag g">正常</span>':'<span class="tag r">异常</span>';
      const poll=t.settings.pollMode==='fixed'?`每天 ${t.settings.fixedPollTime||'08:00'}`:`${Math.round((t.settings.pollIntervalSeconds||3600)/60)} 分钟`;
      const low=(t.meters||[]).filter(m=>m.low).length;
      return `<tr>
        <td><div class="room-cell"><span class="landlord-avatar" style="width:28px;height:28px">${esc((h.username||t.device||'?').slice(-1))}</span><span class="room-txt"><b>${esc(h.username||'—')}</b><span>${esc(h.notifyToken||'')}</span></span></div></td>
        <td>${esc(cleanDevice(t.device,t.hub?.username))}<div class="subtitle">${t.enabled?'正常':'暂停'}</div></td>
        <td>${t.enabled?'<span class="chip green"><span class="dot"></span>正常</span>':'<span class="chip gray"><span class="dot"></span>暂停</span>'}</td>
        <td>${t.settings.lowThreshold} 度<div class="subtitle">${esc(poll)}</div></td>
        <td>${(t.meters||[]).length} 块${low?`<div class="subtitle" style="color:var(--red)">${low} 块低电量</div>`:''}</td>
        <td>${pushTag}</td>
        <td class="muted">${esc(t.state?.lastError||(h.devices&&h.devices[0]?h.devices[0].lastError:'')||'—')}</td>
        <td><div class="row-actions"><button class="row-btn" onclick="meterDetail(${i})">详情</button><button class="row-btn" onclick="meterToggle(${i})">${t.enabled?'暂停':'开启'}</button><button class="row-btn danger" onclick="removeMeterTenant(${i})">移除</button></div></td>
      </tr>`;
    }).join('');
    $('meter-table').querySelector('tbody').innerHTML=rows||'<tr><td colspan="8"><div class="empty"><svg class="ico"><use href="#i-gauge"/></svg><div>还没有接入账户</div></div></td></tr>';
  }catch(e){toast('电表读取失败：'+e.message,true)}
}
function meterDetail(i){
  const t=STATE.meterTenants[i];if(!t)return;
  const poll=t.settings.pollMode==='fixed'?`每天 ${t.settings.fixedPollTime||'08:00'}`:`${Math.round((t.settings.pollIntervalSeconds||3600)/60)} 分钟`;
  const rows=(t.meters||[]).map(m=>{
    const source=m.roomSource==='auto'?'自动识别':(m.roomSource==='manual'?'手动备注':'未识别');
    return `<tr class="meter-detail-row" data-q="${esc(((m.roomManual||'')+' '+(m.roomAuto||'')+' '+m.uid).toLowerCase())}">
      <td><input class="meter-room-input" data-uid="${esc(m.uid)}" value="${esc(m.roomManual||'')}" placeholder="${esc(m.roomAuto||'自动识别')}" style="width:118px;height:30px;font-size:11px"><div class="subtitle">${esc(source)}${m.roomAuto?`：${esc(m.roomAuto)}`:''}</div></td>
      <td>${esc(m.uid)}</td><td>${m.shengyu} 度</td><td>${m.leiji}</td><td>${esc(m.zhuangtai||'—')}</td>
      <td>${esc(m.lastReadAt||'—')}</td><td>${m.low?'<span class="tag r">低电量</span>':'<span class="tag g">正常</span>'}</td>
      <td><div class="row-actions"><button class="row-btn" onclick="saveMeterRoom('${esc(t.token)}','${esc(m.uid)}',this)">保存房号</button><button class="row-btn" onclick="meterRecords(${i},'${esc(m.uid)}')">刷新记录</button><button class="row-btn" onclick="meterMeterRecords('${esc(m.uid)}',${i})">充值记录</button></div></td></tr>`;
  }).join('');
  openModal(`<div class="modal-close"><button class="btn ghost sm" onclick="closeModal()">关闭</button></div>
    <h3>账户 ${esc(t.hub?.username||t.device||t.token)} 电表明细</h3>
    <p class="subtitle" style="margin-bottom:10px">轮询：${esc(poll)} · 阈值：${t.settings.lowThreshold} 度 · 电表 ${(t.meters||[]).length} 块</p>
    <div class="row" style="margin-bottom:10px;align-items:center;gap:8px"><input id="meter-detail-q" placeholder="搜索房号 / UID" autocomplete="off" style="max-width:260px;height:32px" oninput="meterDetailSearch()"><span class="chip gray" id="meter-detail-count">共 ${(t.meters||[]).length} 块</span></div>
    <div class="table-wrap" id="meter-detail-table"><table><thead><tr><th>房号（可修改）</th><th>UID</th><th>剩余</th><th>累计</th><th>状态</th><th>最后抄表时间</th><th>判定</th><th>操作</th></tr></thead><tbody>${(rows||'<tr><td colspan="8"><div class="empty">无电表</div></td></tr>')}<tr id="meter-detail-empty" style="display:none"><td colspan="8"><div class="empty">没有匹配电表</div></td></tr></tbody></table></div>
    <div class="row" style="margin-top:12px;justify-content:space-between"><button class="btn ghost" onclick="closeModal()">关闭</button><button class="btn danger" onclick="removeMeterTenant(${i})">移除该账户</button></div>`,null,true);
}
function meterDetailSearch(){
  const q=(($('meter-detail-q')||{}).value||'').trim().toLowerCase();
  const rows=[...document.querySelectorAll('#meter-detail-table tbody tr.meter-detail-row')];
  let shown=0;
  rows.forEach(r=>{
    const hit=!q||String(r.dataset.q||'').includes(q);
    r.style.display=hit?'':'none';
    if(hit)shown++;
  });
  const cnt=$('meter-detail-count'); if(cnt)cnt.textContent=q?`显示 ${shown} / ${rows.length} 块`:`共 ${rows.length} 块`;
  const empty=$('meter-detail-empty'); if(empty)empty.style.display=(q&&!shown)?'':'none';
}
async function meterRecords(i,uid){
  const t=STATE.meterTenants[i];if(!t)return;
  const m=(t.meters||[]).find(x=>String(x.uid)===String(uid));if(!m)return;
  openModal(`<div class="modal-close"><button class="btn ghost sm" onclick="meterDetail(${i})">返回账户详情</button></div>
    <h3>${esc(m.room||m.roomAuto||`电表${m.uid.slice(-4)}`)} · 刷新记录</h3>
    <p class="subtitle" style="margin-bottom:10px">UID ${esc(m.uid)} · 读取服务器刷新记录中…</p>
    <div class="loading">读取中…</div>`,null,true);
  try{
    const r=await api(`/admin/api/meter/tenants/${encodeURIComponent(t.token)}/meters/${encodeURIComponent(uid)}/history`);
    if(!r.ok)throw new Error(r.error||'读取失败');
    const hist=(r.history||[]).filter(p=>Number(p.t)>0);
    const recent=[...hist].reverse();
    const chart=hist.length?meterTrendSvg(hist):'<div class="empty"><svg class="ico"><use href="#i-activity"/></svg><div>服务器暂时没有刷新记录，等下一轮值守抄表后自动出现</div></div>';
    const rows=recent.map(p=>`<tr><td>${esc(meterTime(p.t))}</td><td>${Number(p.s).toFixed(2)} 度</td><td>${Number(p.l).toFixed(2)}</td></tr>`).join('');
    openModal(`<div class="modal-close"><button class="btn ghost sm" onclick="meterDetail(${i})">返回账户详情</button></div>
      <h3>${esc(r.room||m.room||m.roomAuto||`电表${m.uid.slice(-4)}`)} · 刷新记录</h3>
      <p class="subtitle" style="margin-bottom:10px">UID ${esc(m.uid)} · 共 ${hist.length} 条（最多保留 200 条，与 App 同一份服务器记录）</p>
      <div class="meter-trend">${chart}</div>
      <div class="table-wrap"><table><thead><tr><th>刷新时间</th><th>剩余电量</th><th>累计用量</th></tr></thead><tbody>${rows||'<tr><td colspan="3"><div class="empty">暂无刷新记录</div></td></tr>'}</tbody></table></div>
      <div class="row" style="margin-top:12px"><button class="btn ghost" onclick="meterDetail(${i})">返回账户详情</button><button class="btn ghost" onclick="closeModal()">关闭</button></div>`,null,true,false,true);
  }catch(e){toast('刷新记录读取失败：'+e.message,true);meterDetail(i)}
}
function meterTime(ts){
  const d=new Date(Number(ts)*1000);
  if(Number.isNaN(d.getTime()))return '—';
  const p=n=>String(n).padStart(2,'0');
  return `${d.getFullYear()}-${p(d.getMonth()+1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}
function meterTrendSvg(hist){
  const pts=hist.slice(-100).map(p=>({t:Number(p.t),s:Number(p.s),l:Number(p.l)}));
  if(pts.length<2)return `<div class="empty">至少 2 条刷新记录才能画趋势图（当前 ${pts.length} 条）</div>`;
  const W=760,H=190,L=44,R=16,T=18,B=32;
  const t0=pts[0].t,t1=pts[pts.length-1].t||t0+1;
  let min=Math.min(...pts.map(p=>p.s)),max=Math.max(...pts.map(p=>p.s));
  if(max-min<1){const mid=(max+min)/2;min=Math.max(0,mid-0.5);max=mid+0.5}
  const x=p=>L+(t1===t0?0:(p.t-t0)/(t1-t0))*(W-L-R);
  const y=s=>T+(1-(s-min)/(max-min))*(H-T-B);
  const line=pts.map(p=>`${x(p).toFixed(1)},${y(p.s).toFixed(1)}`).join(' ');
  const last=pts[pts.length-1];
  const grid=[0,.25,.5,.75,1].map(r=>{const yy=T+r*(H-T-B);return `<line x1="${L}" y1="${yy}" x2="${W-R}" y2="${yy}" class="trend-grid"/>`}).join('');
  return `<svg viewBox="0 0 ${W} ${H}" class="trend-svg" preserveAspectRatio="xMidYMid meet" role="img" aria-label="用电趋势">
    ${grid}<polyline points="${line}" class="trend-line"/>
    <circle cx="${x(last).toFixed(1)}" cy="${y(last.s).toFixed(1)}" r="4" class="trend-dot"/>
    <text x="4" y="${y(max)+4}" class="trend-label">${max.toFixed(1)}</text>
    <text x="4" y="${y(min)+4}" class="trend-label">${min.toFixed(1)}</text>
    <text x="${L}" y="${H-8}" class="trend-axis">${esc(meterTime(pts[0].t).slice(5,16))}</text>
    <text x="${W-R}" y="${H-8}" text-anchor="end" class="trend-axis">${esc(meterTime(last.t).slice(5,16))}</text>
  </svg>`;
}
async function removeMeterTenant(i){
  const t=STATE.meterTenants[i];if(!t)return;
  const name=t.hub?.username||t.device||t.token;
  if(!await uiConfirm(`确定把「${name}」从电表值守移除？\n只移出电表账户，不删登录账户、不删房源；移除后该设备需重新接入才能恢复云端值守。`,{title:'移除电表账户',okText:'移除'}))return;
  const r=await api(`/admin/api/meter/tenants/${encodeURIComponent(t.token)}`,{method:'DELETE'});
  if(r.ok){closeModal();toast('已移除电表账户');loadMeter()}else toast('移除失败：'+(r.error||'未知错误'),true);
}
async function saveMeterRoom(token,uid,btn){
  const tr=btn.closest('tr');const inp=tr?tr.querySelector('.meter-room-input'):null;
  const room=inp?inp.value:'';
  const r=await api(`/admin/api/meter/tenants/${encodeURIComponent(token)}/meters/${encodeURIComponent(uid)}/room`,{method:'POST',body:JSON.stringify({room})});
  if(!r.ok){toast('保存失败：'+(r.error||'未知错误'),true);return}
  if(inp){inp.value=r.roomManual||'';inp.placeholder=r.roomAuto||'自动识别'}
  toast(`已保存：${r.room||'自动识别'}`);
}
function meterToggle(i){
  const t=STATE.meterTenants[i];if(!t)return;
  openModal(`<h3>${t.enabled?'暂停':'开启'}值守</h3><p>账户：${esc(t.hub?.username||t.device||t.token)}</p>${notifyPicker('self')}
    <div class="row"><button class="btn primary" id="m-ok">确认</button><button class="btn ghost" onclick="closeModal()">取消</button></div>`,
    async()=>{
      const r=await api(`/admin/api/meter/tenants/${encodeURIComponent(t.token)}/enabled`,{method:'POST',body:JSON.stringify({enabled:!t.enabled,notifyScope:pickScope(),notifyUser:t.hub?.notifyToken})});
      closeModal();if(r.ok){toast(t.enabled?'已暂停值守':'已开启值守');loadMeter()}else toast('失败：'+r.error,true);
    });
}

/* ---- 电表总库 / 充值记录 ---- */
const METER_LIB={tab:'masters',q:'',statsYear:'',page:1,pageCount:0,floorPages:[],currentFloor:null,bindOnly:false,rechargePage:1,rechargePageCount:0,rechargeTotal:0,statsMonthPage:1};
async function loadMeterLibrary(){
  try{
    const s=await api('/admin/api/meter/library/summary');
    if(!s.ok)throw new Error(s.error||'总库不可用');
    const st=s.stats||{}, rb=s.robot||{};
    const seen=rb.lastSeenAt?meterTime(rb.lastSeenAt):'从未上报';
    $('meter-lib-robot').textContent=`机器人：${seen}`;
    $('meter-lib-robot').className='chip '+(rb.lastSeenAt&&Date.now()/1000-rb.lastSeenAt<600?'green':'amber');
    $('meter-lib-summary').innerHTML=`
      <span class="chip gray">底表 ${s.count||0} 块</span>
      <span class="chip ${(s.unbound||0)?'amber':'green'}">已绑定 ${s.bound||0} · 未绑定 ${s.unbound||0}</span>
      <span class="chip gray">1座 ${(s.towers||{})['1座']||0}</span>
      <span class="chip gray">2座 ${(s.towers||{})['2座']||0}</span>
      <span class="chip gray">特殊房号 ${s.special||0}</span>
      <span class="chip gray">充值 ${st.recharges||0} 笔</span>
      <span class="chip ${st.pushFailed?'red':'green'}">推送成功 ${st.pushSuccess||0} · 失败 ${st.pushFailed||0}</span>
      <span class="chip gray">总库链接 ${s.masterConfig?.masterLink?'已配置':'默认'}</span>
      <span class="chip gray">绑定同步 ${s.bindCheckedAt?esc(meterTime(s.bindCheckedAt)):'未同步'}</span>
      ${METER_LIB.bindOnly?'<span class="chip amber" id="meter-lib-bind-chip">只看未绑定</span>':''}`;
    const un=$('meter-lib-unbound');
    if(un){
      un.classList.toggle('soft',METER_LIB.bindOnly);
      un.textContent=METER_LIB.bindOnly?'返回全部户号':`查看未绑定户号 (${s.unbound||0})`;
    }
    if(METER_LIB.tab==='stats'){await meterLibStatsLoad();return}
    if(METER_LIB.tab==='recharges'){await meterLibLoadRecharges();return}
    const page=Math.max(1,Number(METER_LIB.page||1));
    const params=new URLSearchParams({limit:'500',page:String(page)});
    if(METER_LIB.bindOnly)params.set('bind','unbound');
    const m=await api('/admin/api/meter/library/masters?'+params.toString());
    if(!m.ok)throw new Error(m.error||'总库不可用');
    METER_LIB.masterData=m;
    METER_LIB.page=Number(m.page||page);
    METER_LIB.pageCount=Number(m.pageCount||0);
    METER_LIB.floorPages=m.floorPages||[];
    METER_LIB.currentFloor=m.currentFloor||null;
    renderMeterLib();
  }catch(e){toast('电表总库读取失败：'+e.message,true)}
}
function meterSourceName(s){
  const k=String(s||'');
  return {plugin:'机器人',manual:'后台补录','admin-manual':'后台补录','admin-sim':'后台模拟'}[k]||k||'未知';
}
function meterStatusChip(s){
  const k=String(s||'未监控').trim();
  if(['合闸','正常','在线'].includes(k))return `<span class="tag g">${esc(k)}</span>`;
  if(['拉闸','欠费','离线','异常'].includes(k))return `<span class="tag r">${esc(k)}</span>`;
  if(k==='读取失败')return '<span class="tag amber">读取失败</span>';
  return `<span class="tag gray">${esc(k||'未监控')}</span>`;
}
function meterLibSetPager(page,pageCount,label,jump){
  const box=$('meter-lib-pager'); if(!box)return;
  const jumpBox=$('meter-lib-jump');
  if(!pageCount){box.style.display='none';return}
  box.style.display='flex';
  page=Math.max(1,Math.min(page||1,pageCount));
  $('meter-lib-page-label').textContent=label;
  $('meter-lib-prev').disabled=page<=1;
  $('meter-lib-next').disabled=page>=pageCount;
  if(jumpBox)jumpBox.style.display=jump?'inline-flex':'none';
}
function meterLibRenderPager(d){
  if(METER_LIB.tab==='masters'){
    const pages=METER_LIB.floorPages||[];
    if(METER_LIB.bindOnly||!pages.length){const b=$('meter-lib-pager');if(b)b.style.display='none';return}
    const idx=Math.max(0,Math.min((METER_LIB.page||1)-1,pages.length-1));
    meterLibSetPager(idx+1,pages.length,`第 ${idx+1} / ${pages.length} 页 · ${pages[idx].label}（${pages[idx].count} 块）`,true);
    return;
  }
  if(METER_LIB.tab==='recharges'){
    const page=Math.max(1,Number(METER_LIB.rechargePage||1));
    const total=Number(METER_LIB.rechargeTotal||0);
    const count=Math.max(1,Math.ceil(total/100));
    meterLibSetPager(page,count,`第 ${page} / ${count} 页 · 共 ${total} 条`,false);
    return;
  }
  if(METER_LIB.tab==='stats'){
    const months=meterLibStatsMonths();
    const pages=Math.max(1,months.length);
    const page=Math.max(1,Math.min(Number(METER_LIB.statsMonthPage||1),pages));
    const current=months[page-1];
    meterLibSetPager(page,pages,current
      ? `${current.label} · 第 ${page} / ${pages} 个月（每月一页）`
      : `第 1 / 1 个月`,false);
  }
}
function meterLibStatsMonthKeys(){
  const filters=METER_LIB.statsData?.filters||{};
  const start=String(filters.startDate||'').slice(0,7);
  const end=String(filters.endDate||'').slice(0,7);
  const sm=start.match(/^(\d{4})-(\d{2})$/);
  const em=end.match(/^(\d{4})-(\d{2})$/);
  const keys=[];
  if(sm&&em){
    let year=Number(sm[1]), month=Number(sm[2]);
    const endYear=Number(em[1]), endMonth=Number(em[2]);
    while(year<endYear || (year===endYear && month<=endMonth)){
      keys.push(`${year}-${String(month).padStart(2,'0')}`);
      month+=1;
      if(month>12){month=1;year+=1}
    }
  }else{
    for(const row of (METER_LIB.statsData?.daily||[])){
      const key=String(row.date||'').slice(0,7);
      if(/^\d{4}-\d{2}$/.test(key)&&!keys.includes(key))keys.push(key);
    }
  }
  return keys.sort().reverse();
}
function meterLibStatsMonths(){
  const daily=METER_LIB.statsData?.daily||[];
  const byKey=new Map();
  for(const row of daily){
    const key=String(row.date||'').slice(0,7);
    if(!/^\d{4}-\d{2}$/.test(key))continue;
    if(!byKey.has(key))byKey.set(key,[]);
    byKey.get(key).push(row);
  }
  return meterLibStatsMonthKeys().map(key=>{
    const rows=byKey.get(key)||[];
    return {
      key,
      label:`${key.slice(0,4)}年${Number(key.slice(5,7))}月`,
      rows,
      count:rows.reduce((sum,row)=>sum+Number(row.count||0),0),
      amount:rows.reduce((sum,row)=>sum+Number(row.amount||0),0)
    };
  });
}
function meterLibStatsCurrentMonth(){
  const months=meterLibStatsMonths();
  const page=Math.max(1,Math.min(Number(METER_LIB.statsMonthPage||1),Math.max(1,months.length)));
  METER_LIB.statsMonthPage=page;
  return months[page-1]||null;
}
async function meterLibLoadRecharges(){
  const params=new URLSearchParams({limit:'100',offset:String((Math.max(1,METER_LIB.rechargePage)-1)*100)});
  if(METER_LIB.q)params.set('q',METER_LIB.q);
  const r=await api('/admin/api/meter/recharges?'+params.toString());
  if(!r.ok)throw new Error(r.error||'读取失败');
  METER_LIB.rechargeData=r;
  METER_LIB.rechargeTotal=Number(r.total||0);
  METER_LIB.rechargePageCount=Math.max(1,Math.ceil(METER_LIB.rechargeTotal/100));
  renderMeterLib();
}
async function meterLibGoPage(delta){
  if(METER_LIB.tab==='recharges'){
    const next=Math.max(1,Math.min(METER_LIB.rechargePageCount||1,METER_LIB.rechargePage+delta));
    if(next===METER_LIB.rechargePage)return;
    METER_LIB.rechargePage=next;
    await meterLibLoadRecharges();
    return;
  }
  if(METER_LIB.tab==='stats'){
    const pages=Math.max(1,meterLibStatsMonths().length);
    const next=Math.max(1,Math.min(pages,METER_LIB.statsMonthPage+delta));
    if(next===METER_LIB.statsMonthPage)return;
    METER_LIB.statsMonthPage=next;
    renderMeterLib();
    return;
  }
  const pages=METER_LIB.floorPages||[];
  if(!pages.length)return;
  const next=Math.max(1,Math.min(pages.length,(METER_LIB.page||1)+delta));
  if(next===METER_LIB.page)return;
  METER_LIB.page=next;
  await loadMeterLibrary();
}
async function meterLibJumpPage(){
  const pages=METER_LIB.floorPages||[];
  if(!pages.length)return;
  const raw=($('meter-lib-page-input')?.value||'').trim();
  const n=Number(raw);
  if(!Number.isInteger(n)||n<1||n>pages.length){toast(`请输入 1–${pages.length} 之间的页码`,true);return}
  if(n===METER_LIB.page)return;
  METER_LIB.page=n;
  await loadMeterLibrary();
}
function renderMeterLib(){
  const tab=METER_LIB.tab;
  $('meter-lib-tabs').querySelectorAll('button').forEach(b=>b.classList.toggle('on',b.dataset.lib===tab));
  $('meter-lib-date-row').classList.toggle('hidden',tab!=='stats');
  $('meter-lib-table').classList.toggle('stats-table',tab==='stats');
  ['meter-lib-q','meter-lib-search','meter-lib-unbound'].forEach(id=>{
    const el=$(id);if(el)el.classList.toggle('hidden',tab==='stats');
  });
  if(tab==='stats'){
    meterLibSyncYearSelect();
  }
  if(tab==='masters'){
    const d=METER_LIB.masterData||{rows:[]};
    $('meter-lib-table').querySelector('thead').innerHTML='<tr><th>户号</th><th>房号</th><th>座</th><th>楼层</th><th>绑定状态</th><th>状态</th><th>最后抄表时间</th><th>最后检测结果</th><th>操作</th></tr>';
    $('meter-lib-table').querySelector('tbody').innerHTML=(d.rows||[]).map(r=>{
      const bind=r.bound?`<span class="tag g">已绑定</span>`:`<span class="tag r">未绑定</span><button class="row-btn" onclick="meterLibBindOne('${esc(r.uid)}','${esc(r.room)}')">一键绑定</button>`;
      const ck=String(r.lastCheckResult||'—');
      const ckChip=ck==='疑似空房'?`<span class="tag amber">疑似空房</span>`:ck==='有人居住'?`<span class="tag g">有人居住</span>`:ck==='—'?`<span class="muted">—</span>`:`<span class="tag gray">${esc(ck)}</span>`;
      const ckAt=r.lastCheckAt&&r.lastCheckAt!=='—'?`<div class="subtitle">${esc(r.lastCheckAt)}</div>`:'';
      return `<tr><td><code>${esc(r.uid)}</code></td><td><b>${esc(r.room)}</b></td><td>${esc(r.tower)}</td><td>${r.floor}</td><td><div class="row-actions">${bind}</div></td><td>${meterStatusChip(r.status)}</td><td class="muted">${esc(r.lastReadAt||'—')}</td><td>${ckChip}${ckAt}</td><td><div class="row-actions"><button class="row-btn" onclick="meterLibRecharge('${esc(r.uid)}','${esc(r.room)}')">充值</button><button class="row-btn" onclick="meterMeterRecords('${esc(r.uid)}')">充值记录</button><button class="row-btn" onclick="meterLibHistory('${esc(r.uid)}','${esc(r.room)}')">刷新记录</button><button class="row-btn danger" onclick="meterLibDeleteMaster('${esc(r.uid)}','${esc(r.room)}')">解绑</button></div></td></tr>`;
    }).join('')||'<tr><td colspan="9"><div class="empty">没有匹配户号</div></td></tr>';
    const bx=$('meter-lib-bind-chip');if(bx)bx.textContent=`只看未绑定 · ${d.total||0} 块`;
    meterLibRenderPager(d);
    return;
  }
  if(tab==='stats'){
    meterLibSyncYearSelect();
  }
  if(tab==='masters'){
    const d=METER_LIB.masterData||{rows:[]};
    $('meter-lib-table').querySelector('thead').innerHTML='<tr><th>户号</th><th>房号</th><th>座</th><th>楼层</th><th>状态</th><th>最后抄表时间</th><th>操作</th></tr>';
    $('meter-lib-table').querySelector('tbody').innerHTML=(d.rows||[]).map(r=>`<tr><td><code>${esc(r.uid)}</code></td><td><b>${esc(r.room)}</b></td><td>${esc(r.tower)}</td><td>${r.floor}</td><td>${meterStatusChip(r.status)}</td><td class="muted">${esc(r.lastReadAt||'—')}</td><td><div class="row-actions"><button class="row-btn" onclick="meterLibRecharge('${esc(r.uid)}','${esc(r.room)}')">充值</button><button class="row-btn" onclick="meterMeterRecords('${esc(r.uid)}')">充值记录</button><button class="row-btn" onclick="meterLibHistory('${esc(r.uid)}','${esc(r.room)}')">刷新记录</button><button class="row-btn danger" onclick="meterLibDeleteMaster('${esc(r.uid)}','${esc(r.room)}')">删除</button></div></td></tr>`).join('')||'<tr><td colspan="7"><div class="empty">没有匹配户号</div></td></tr>';
    return;
  }
  if(tab==='stats'){
    const d=METER_LIB.statsData||{daily:[],total:{},today:{},month:{},towers:[],filters:{}};
    const money=v=>Number(v||0).toFixed(2).replace(/\.00$/,'');
    const range=d.filters||{};
    const label=d.mode==='year'
      ? `${range.year||''}年累计（${range.startDate||''} 至 ${range.endDate||''}）`
      : d.mode==='range'
        ? `区间累计 ${range.startDate||''} 至 ${range.endDate||''}`
        : `最近365天累计（${range.startDate||''} 至 ${range.endDate||''}）`;
    const currentMonth=meterLibStatsCurrentMonth();
    const daily=currentMonth?.rows||[];
    const now=new Date();
    const todayStr=`${now.getFullYear()}-${String(now.getMonth()+1).padStart(2,'0')}-${String(now.getDate()).padStart(2,'0')}`;
    const thisMonth=todayStr.slice(0,7);
    const todayInRange=!!range.startDate&&todayStr>=range.startDate&&todayStr<=range.endDate;
    const monthInRange=!!range.startDate&&range.startDate.slice(0,7)<=thisMonth&&range.endDate.slice(0,7)>=thisMonth;
    $('meter-lib-table').querySelector('thead').innerHTML='<tr><th>日期</th><th>充值笔数</th><th>充值金额</th><th>操作</th></tr>';
    $('meter-lib-table').querySelector('tbody').innerHTML=daily.map(r=>`<tr><td><b>${esc(r.date)}</b></td><td>${r.count||0} 笔</td><td><b>${money(r.amount)} 元</b></td><td><button class="row-btn" onclick="meterLibStatsDetail('${esc(r.date)}')">详细记录</button></td></tr>`).join('')||'<tr><td colspan="4"><div class="empty">这个区间还没有真实充值记录</div></td></tr>';
    $('meter-lib-summary').innerHTML=`
      <span class="chip gray">${esc(label)} ${d.total?.count||0} 笔 · ${money(d.total?.amount)} 元</span>
      <span class="chip blue">${currentMonth?esc(currentMonth.label)+'：'+(currentMonth.count||0)+' 笔 · '+money(currentMonth.amount)+' 元':'暂无月份'}</span>
      ${todayInRange?`<span class="chip gray">今日 ${d.today?.count||0} 笔 · ${money(d.today?.amount)} 元</span>`:''}
      ${monthInRange?`<span class="chip gray">本月 ${d.month?.count||0} 笔 · ${money(d.month?.amount)} 元</span>`:''}
      ${d.mode!=='default'?`<span class="chip gray">全部历史累计参考 ${d.allTotal?.count||0} 笔 · ${money(d.allTotal?.amount)} 元</span>`:''}
      ${(d.towers||[]).map(t=>`<span class="chip gray">${esc(t.tower)} ${t.count||0} 笔 · ${money(t.amount)} 元</span>`).join('')}`;
    meterLibRenderPager(d);
    return;
  }
  const d=METER_LIB.rechargeData||{rows:[]};
  $('meter-lib-table').querySelector('thead').innerHTML='<tr><th>到账时间</th><th>房号</th><th>金额</th><th>订单号</th><th>推送</th><th>来源</th><th>操作</th></tr>';
  $('meter-lib-table').querySelector('tbody').innerHTML=(d.rows||[]).map(r=>{
    const push=r.pushFailed?`<span class="tag r">失败 ${r.pushFailed}</span>`:(r.pushOk?`<span class="tag g">成功 ${r.pushOk}</span>`:'<span class="tag gray">未推送</span>');
    return `<tr><td>${esc(r.paidAt||r.capturedAt||'—')}</td><td><b>${esc(r.room||r.uid)}</b><div class="subtitle">${esc(r.uid)}</div></td><td>${Number(r.amount||0).toFixed(0)} 元</td><td><code>${esc(r.orderNo)}</code><div class="subtitle">${esc(r.parseStatus||'')}${r.isTest?' · 测试':''}</div></td><td>${push}</td><td>${esc(r.sourceName||meterSourceName(r.source))}</td><td><div class="row-actions"><button class="row-btn" onclick="meterLibPushes(${r.id})">明细</button><button class="row-btn" onclick="meterLibRepush(${r.id})">补发</button><button class="row-btn danger" onclick="meterLibDeleteRecharge(${r.id},'${esc(r.room||r.uid||'')}')">删除</button></div></td></tr>`;
  }).join('')||'<tr><td colspan="7"><div class="empty">还没有充值记录</div></td></tr>';
  const total=Number(METER_LIB.rechargeTotal||0);
  const pages=Math.max(1,Math.ceil(total/100));
  $('meter-lib-summary').innerHTML=`
    <span class="chip gray">${METER_LIB.q?`搜索“${esc(METER_LIB.q)}”：`:''}共 ${total} 笔</span>
    <span class="chip gray">第 ${Math.min(METER_LIB.rechargePage,pages)} / ${pages} 页 · 本页 ${(d.rows||[]).length} 笔</span>`;
  meterLibRenderPager(d);
}
async function meterLibSearch(){
  const q=($('meter-lib-q').value||'').trim();
  METER_LIB.q=q;
  try{
    if(METER_LIB.tab==='masters'){
      if(!q&&!METER_LIB.bindOnly){METER_LIB.page=1;await loadMeterLibrary();return}
      const params=new URLSearchParams({limit:'500'});
      if(q)params.set('q',q);
      if(METER_LIB.bindOnly)params.set('bind','unbound');
      METER_LIB.masterData=await api('/admin/api/meter/library/masters?'+params.toString());
      METER_LIB.floorPages=[];METER_LIB.pageCount=0;
      meterLibRenderPager(METER_LIB.masterData);
    }else if(METER_LIB.tab==='stats'){
      METER_LIB.statsMonthPage=1;
      await meterLibStatsLoad();
      return;
    }else{
      METER_LIB.rechargePage=1;
      await meterLibLoadRecharges();
      return;
    }
    renderMeterLib();
  }catch(e){toast('查询失败：'+e.message,true)}
}
async function meterLibToggleUnbound(){
  METER_LIB.tab='masters';
  METER_LIB.bindOnly=!METER_LIB.bindOnly;
  METER_LIB.q='';
  if($('meter-lib-q'))$('meter-lib-q').value='';
  METER_LIB.page=1;
  await loadMeterLibrary();
}
async function meterLibOpen(tab){
  METER_LIB.tab=tab; METER_LIB.q=''; METER_LIB.bindOnly=false;
  $('meter-lib-q').value='';
  if(tab==='masters'){METER_LIB.page=1;await loadMeterLibrary();return}
  if(tab==='recharges'){
    METER_LIB.rechargePage=1;
    try{await meterLibLoadRecharges()}catch(e){toast('充值记录读取失败：'+e.message,true);return}
    return;
  }
  if(tab==='stats'){
    await meterLibStatsLoad(); return;
  }
  renderMeterLib();
}
function meterLibSyncYearSelect(){
  const sel=$('meter-lib-year');
  if(!sel)return;
  const current=String(METER_LIB.statsYear||'');
  const currentYear=String(new Date().getFullYear());
  const years=[...new Set([
    ...(METER_LIB.statsData?.years||[]), currentYear, current
  ].map(y=>String(y||'').trim()).filter(y=>/^\d{4}$/.test(y)))]
    .sort((a,b)=>b.localeCompare(a));
  sel.innerHTML='<option value="">最近365天（默认）</option>'
    +years.map(y=>`<option value="${esc(y)}"${y===current?' selected':''}>${esc(y)}年</option>`).join('');
  sel.value=current;
  const hint=$('meter-lib-year-hint');
  if(hint){
    hint.textContent=current
      ? `正在查看 ${current} 年全年；每月一页，可点上一页/下一页切换月份`
      : '默认统计最近 365 天；选择年份查看全年，每月一页';
  }
}
async function meterLibStatsLoad(){
  METER_LIB.statsMonthPage=1;
  const params=new URLSearchParams();
  if(METER_LIB.statsYear)params.set('year',METER_LIB.statsYear);
  else params.set('days','365');
  try{
    METER_LIB.statsData=await api('/admin/api/meter/library/recharge-stats?'+params.toString());
    if(METER_LIB.statsYear && METER_LIB.statsData?.mode==='year'){
      METER_LIB.statsYear=String(METER_LIB.statsData.filters?.year||METER_LIB.statsYear);
    }
    meterLibSyncYearSelect();
    renderMeterLib();
  }catch(e){toast('充值统计读取失败：'+e.message,true)}
}
function meterLibStatsYearChange(){
  METER_LIB.statsYear=String($('meter-lib-year')?.value||'');
  meterLibStatsLoad();
}
async function meterLibStatsDetail(date){
  try{
    const params=new URLSearchParams({date,limit:'300'});
    const r=await api('/admin/api/meter/recharges?'+params.toString());
    if(!r.ok)throw new Error(r.error||'读取失败');
    const money=v=>Number(v||0).toFixed(2).replace(/\.00$/,'');
    const rows=(r.rows||[]).map(x=>`<tr><td>${esc(x.paidAt||x.capturedAt||'—')}</td><td><b>${esc(x.room||x.uid)}</b><div class="subtitle">${esc(x.uid)}</div></td><td><b>${money(x.amount)} 元</b></td><td><code>${esc(x.orderNo)}</code></td><td>${esc(x.sourceName||meterSourceName(x.source))}</td><td>${x.pushFailed?`<span class="tag r">失败 ${x.pushFailed}</span>`:(x.pushOk?`<span class="tag g">成功 ${x.pushOk}</span>`:'<span class="tag gray">未推送</span>')}</td></tr>`).join('');
    openModal(`<div class="modal-close"><button class="btn ghost sm" onclick="closeModal()">关闭</button></div>
      <h3>${esc(date)} · 当天充值记录</h3>
      <p class="subtitle">共 ${r.total||0} 笔${Number(r.total||0)>Number((r.rows||[]).length)?`，当前显示最近 ${(r.rows||[]).length} 笔`:''} · 已按到账时间倒序</p>
      <div class="table-wrap"><table><thead><tr><th>到账时间</th><th>房号</th><th>金额</th><th>订单号</th><th>来源</th><th>推送</th></tr></thead><tbody>${rows||'<tr><td colspan="6"><div class="empty">当天没有充值记录</div></td></tr>'}</tbody></table></div>`,null,true,false,true);
  }catch(e){toast('当天明细读取失败：'+e.message,true)}
}
async function meterLibDeleteMaster(uid,room){
  if(!await uiConfirm(`把 ${room||uid}（${uid}）从公众号解绑？\n只解绑，不删除底表行，充值记录和电表值守都保留；解绑失败则保持绑定。`,{title:'解绑公众号',okText:'确认解绑'}))return;
  const r=await api('/admin/api/meter/library/masters/delete',{method:'POST',body:JSON.stringify({uids:[uid]})});
  if(!r.ok){toast('解绑失败：'+(r.error||r.detail||'未知错误'),true);return}
  if((r.failed||[]).length){toast(`公众号解绑失败：${r.failed[0].error||'平台拒绝'}`,true);return}
  toast(r.notBound?'该户号原本未绑定，已刷新状态':`已解绑 ${room||uid}，底表已保留`);
  await loadMeterLibrary();
}
async function meterLibBindOne(uid,room){
  if(!await uiConfirm(`把 ${room||uid}（${uid}）绑定到当前总库公众号？\n只做单向绑定，不新增/删除底表，也不会影响充值记录。`,{title:'一键绑定公众号',okText:'绑定'}))return;
  const r=await api('/admin/api/meter/library/masters/add',{method:'POST',body:JSON.stringify({uids:[uid]})});
  if(!r.ok){toast('绑定失败：'+(r.error||r.detail||'未知错误'),true);return}
  if((r.failed||[]).length){toast('绑定失败：'+(r.failed[0].error||'平台拒绝'),true);return}
  toast(r.already?'该户号原本已绑定':`已绑定 ${room||uid}`);
  await loadMeterLibrary();
}
function meterLibBatchAdd(){
  openModal(`<div class="modal-close"><button class="btn ghost sm" onclick="closeModal()">关闭</button></div>
    <h3>批量绑定公众号</h3>
    <p class="subtitle">只对固定底表内已有户号做公众号绑定，不再新增总库行；每行一个，也可用逗号/空格分隔。已绑定的会自动跳过。</p>
    <div class="field"><label>户号列表</label><textarea id="ml-add-uids" rows="7" placeholder="012348\n010401\n010402"></textarea></div>
    <div class="row" style="margin-top:12px"><button class="btn" onclick="meterLibDoBatchAdd()">确认绑定</button><button class="btn ghost" onclick="closeModal()">取消</button></div>`,null,true);
}
async function meterLibDoBatchAdd(){
  const uids=($('ml-add-uids').value||'').split(/[\s,，、;；]+/).map(x=>x.trim()).filter(Boolean);
  if(!uids.length){toast('请先填写户号',true);return}
  const r=await api('/admin/api/meter/library/masters/add',{method:'POST',body:JSON.stringify({uids})});
  if(!r.ok){toast('绑定失败：'+(r.error||r.detail||'未知错误'),true);return}
  closeModal();
  toast(`绑定完成：新绑定 ${r.bound||0} 块，原本已绑定 ${r.already||0} 块${(r.failed||[]).length?`，失败 ${r.failed.length} 块`:''}${(r.invalid||[]).length?`，无效 ${r.invalid.length} 个`:''}${(r.notInBase||[]).length?`，底表外 ${r.notInBase.length} 个`:''}`);
  const missing=[...(r.invalid||[]),...(r.notInBase||[])];
  if(missing.length)openModal(`<div class="modal-close"><button class="btn ghost sm" onclick="closeModal()">关闭</button></div><h3>以下户号未绑定</h3><p class="subtitle">格式不对或不在固定底表内，底表不再新增：</p><div class="table-wrap"><table><tbody>${missing.map(x=>`<tr><td><code>${esc(x)}</code></td></tr>`).join('')}</tbody></table></div>`,null,true);
  await loadMeterLibrary();
}
function meterLibBatchDelete(){
  openModal(`<div class="modal-close"><button class="btn ghost sm" onclick="closeModal()">关闭</button></div>
    <h3>批量解绑公众号</h3>
    <p class="subtitle">只解绑当前查询链接里的公众号绑定，底表行、充值历史、电表值守全部保留。解绑失败的户号保持原状态。</p>
    <div class="field"><label>户号列表</label><textarea id="ml-del-uids" rows="7" placeholder="012348\n010401"></textarea></div>
    <div class="row" style="margin-top:12px"><button class="btn danger" onclick="meterLibDoBatchDelete()">确认解绑</button><button class="btn ghost" onclick="closeModal()">取消</button></div>`,null,true);
}
async function meterLibDoBatchDelete(){
  const uids=($('ml-del-uids').value||'').split(/[\s,，、;；]+/).map(x=>x.trim()).filter(Boolean);
  if(!uids.length){toast('请先填写户号',true);return}
  if(!await uiConfirm(`确认把这 ${uids.length} 个户号从公众号解绑？\n底表不删、充值历史不丢；解绑失败的保持绑定。`,{title:'批量解绑公众号',okText:'确认解绑'}))return;
  const r=await api('/admin/api/meter/library/masters/delete',{method:'POST',body:JSON.stringify({uids})});
  if(!r.ok){toast('删除失败：'+(r.error||r.detail||'未知错误'),true);return}
  closeModal();
  const failed=(r.failed||[]).length;
  toast(`解绑完成：成功 ${r.unbound||0} 块${r.notBound?`，原本未绑定 ${r.notBound} 块`:''}${failed?`，失败 ${failed} 块`:''}${(r.invalid||[]).length?`，无效 ${r.invalid.length} 个`:''}；底表未删除`);
  await loadMeterLibrary();
}
async function meterLibConfig(){
  try{
    const r=await api('/admin/api/meter/library/config');
    if(!r.ok)throw new Error(r.error||'读取失败');
    openModal(`<div class="modal-close"><button class="btn ghost sm" onclick="closeModal()">关闭</button></div>
      <h3>总库配置链接</h3>
      <p class="subtitle">保存后立即拉取新链接的公众号绑定表，只更新每块表的绑定状态；固定底表、充值历史、电表值守全部不删除。</p>
      <div class="field"><label>总库配置链接</label><input id="ml-config-link" value="${esc(r.masterLink||'')}" placeholder="http://...?openId=..."></div>
      <div class="muted" style="font-size:10.5px;margin-top:6px">${r.linkSyncedAt?`上次同步 ${r.linkCount||0} 块 · 已绑定 ${r.boundCount||0} · 未绑定 ${r.unboundCount||0}${r.ignoredCount?` · 底表外 ${r.ignoredCount}`:''} · ${esc(meterTime(r.linkSyncedAt))}`:'还没有同步过绑定状态'}</div>
      <div class="row" style="margin-top:12px"><button class="btn" onclick="meterLibDoConfig()">保存并同步绑定状态</button><button class="btn ghost" onclick="meterLibSyncBindings()">手动同步绑定状态</button><button class="btn ghost" onclick="closeModal()">取消</button></div>`,null,true);
  }catch(e){toast('配置读取失败：'+e.message,true)}
}
async function meterLibDoConfig(){
  const link=($('ml-config-link').value||'').trim();
  if(!/^https?:\/\//.test(link)){toast('链接必须以 http:// 或 https:// 开头',true);return}
  if(!await uiConfirm(`保存后会拉取新链接的公众号绑定表，只刷新绑定状态。\n固定底表、充值历史和电表值守都不会删除。确认继续？`,{title:'更换总库数据源',okText:'保存并同步'}))return;
  const r=await api('/admin/api/meter/library/config',{method:'POST',body:JSON.stringify({masterLink:link})});
  if(!r.ok){toast('同步失败：'+(r.detail||r.error||'未知错误'),true);return}
  closeModal();toast(r.message||`已同步绑定 ${r.sync?.count||0} 块`);
  await loadMeterLibrary();
}
async function meterLibSyncBindings(){
  if(!await uiConfirm('重新拉取当前查询链接的公众号绑定表，刷新每块表的绑定状态？\n底表、充值记录都不动。',{title:'手动同步绑定状态',okText:'同步'}))return;
  const r=await api('/admin/api/meter/library/sync-bindings',{method:'POST',body:'{}'});
  if(!r.ok){toast('同步失败：'+(r.detail||r.error||'未知错误'),true);return}
  closeModal();toast(r.message||`已同步 ${r.sync?.count||0} 块`);
  await loadMeterLibrary();
}
async function meterLibPushes(id){
  try{
    const r=await api('/admin/api/meter/recharges/'+id+'/pushes');
    if(!r.ok)throw new Error(r.error||'读取失败');
    const rows=(r.pushes||[]).map(p=>`<tr><td>${esc(p.username||p.userToken||'—')}</td><td>${esc(p.channel||'—')}</td><td>${p.status==='success'?'<span class="tag g">成功</span>':'<span class="tag r">失败</span>'}</td><td class="muted">${esc(p.reason||'—')}</td><td>${p.sentAt?esc(meterTime(p.sentAt)):'—'}</td></tr>`).join('');
    const rec=r.recharge||{};
    openModal(`<div class="modal-close"><button class="btn ghost sm" onclick="closeModal()">关闭</button></div>
      <h3>充值 #${id} · ${esc(rec.room||rec.uid||'')}</h3>
      <p class="subtitle">${esc(rec.order_no||'')} · ${Number(rec.amount||0).toFixed(0)} 元 · 到账 ${esc(rec.paid_at||rec.captured_at||'')}</p>
      <div class="table-wrap"><table><thead><tr><th>接收人</th><th>通道</th><th>状态</th><th>失败原因</th><th>时间</th></tr></thead><tbody>${rows||'<tr><td colspan="5"><div class="empty">没有登记用户，未产生推送</div></td></tr>'}</tbody></table></div>`,null,true);
  }catch(e){toast('推送明细读取失败：'+e.message,true)}
}
async function meterLibRepush(id){
  if(!await uiConfirm(`给这笔充值重新推送一次？\n同一块表登记了几个用户就推几个，通道沿用现有电表推送规则。`,{title:'补发充值通知',okText:'补发'}))return;
  const r=await api('/admin/api/meter/recharges/'+id+'/repush',{method:'POST',body:JSON.stringify({})});
  if(r.ok){
    if(!(r.total||0))toast('这笔充值没有登记用户，未发送；先确认该户号已在电表轮询里登记');
    else toast(`已补发：成功 ${r.sent||0} / 共 ${r.total||0}`);
  }else toast('补发失败：'+(r.error||r.reason||'未知错误'),true);
  loadMeterLibrary();
}
let METER_RECHARGE_RETURN=null;
async function meterMeterRecords(uid,accountIndex=null){
  const fromAccount=Number.isInteger(accountIndex);
  METER_RECHARGE_RETURN=fromAccount?{type:'account',index:accountIndex,uid}:null;
  try{
    const r=await api('/admin/api/meter/library/meters/'+encodeURIComponent(uid)+'/recharges');
    if(!r.ok)throw new Error(r.error||'读取失败');
    const money=v=>Number(v||0).toFixed(2).replace(/\.00$/,'');
    const rows=(r.rows||[]).map(x=>`<tr><td>${esc(x.paidAt||x.capturedAt||'—')}</td><td><b>${money(x.amount)} 元</b></td><td><code>${esc(x.orderNo)}</code></td><td>${esc(x.sourceName||meterSourceName(x.source))}</td><td>${x.pushFailed?`<span class="tag r">失败 ${x.pushFailed}</span>`:(x.pushOk?`<span class="tag g">成功 ${x.pushOk}</span>`:'<span class="tag gray">未推送</span>')}</td><td><button class="row-btn danger" onclick="meterLibDeleteRecharge(${x.id},'${esc(r.room||r.uid)}','${esc(r.uid)}')">删除</button></td></tr>`).join('');
    const topAction=fromAccount
      ? `<button class="btn ghost sm" onclick="meterDetail(${accountIndex})">返回账户详情</button>`
      : `<button class="btn ghost sm" onclick="closeModal()">关闭</button>`;
    const footer=fromAccount
      ? `<div class="row" style="margin-top:12px;justify-content:space-between"><button class="btn ghost" onclick="meterDetail(${accountIndex})">返回账户详情</button><button class="btn ghost" onclick="closeModal()">关闭</button></div>`
      : `<div class="row" style="margin-top:12px;justify-content:flex-end"><button class="btn ghost" onclick="closeModal()">关闭</button></div>`;
    openModal(`<div class="modal-close">${topAction}</div>
      <h3>${esc(r.room||r.uid)} · 充值记录</h3>
      <p class="subtitle">户号 <code>${esc(r.uid)}</code> · 累计 <b>${r.count||0} 笔 / ${money(r.amount)} 元</b>${r.firstAt?` · 首次 ${esc(r.firstAt)} · 最近 ${esc(r.lastAt)}`:''}</p>
      <div class="row" style="margin:10px 0"><button class="btn sm" onclick="meterLibRecharge('${esc(r.uid)}','${esc(r.room||'')}',true)">补录一笔充值</button></div>
      <div class="table-wrap"><table><thead><tr><th>到账时间</th><th>金额</th><th>订单号</th><th>来源</th><th>推送</th><th>操作</th></tr></thead><tbody>${rows||'<tr><td colspan="6"><div class="empty">这块表还没有充值记录</div></td></tr>'}</tbody></table></div>
      ${footer}`,null,true,false,true);
  }catch(e){toast('单表充值记录读取失败：'+e.message,true)}
}
async function meterLibDeleteRecharge(id,name,uid=''){
  if(!await uiConfirm(`删除这笔充值记录？\n${name||''} #${id}\n删除后总库、统计和单表账本都会同步消失，不能恢复。`,{title:'删除充值记录',okText:'删除'}))return;
  const r=await api('/admin/api/meter/recharges/'+id,{method:'DELETE'});
  if(!r.ok){toast('删除失败：'+(r.error||'未知错误'),true);return}
  const back=uid?METER_RECHARGE_RETURN:null;
  if(back&&back.type==='account'&&Number.isInteger(back.index)&&back.uid===uid){
    toast('已删除充值记录 #'+id);
    await meterMeterRecords(uid,back.index);
    return;
  }
  closeModal();
  toast('已删除充值记录 #'+id);
  METER_RECHARGE_RETURN=null;
  if(METER_LIB.tab==='masters')await loadMeterLibrary();
  else await meterLibOpen(METER_LIB.tab);
}
async function meterLibHistory(uid,room){
  try{
    const r=await api('/admin/api/meter/library/meters/'+encodeURIComponent(uid)+'/history');
    if(!r.ok)throw new Error(r.error||'读取失败');
    const rows=(r.history||[]).slice().reverse().map(p=>`<tr><td>${esc(meterTime(p.t))}</td><td><b>${Number(p.s||0).toFixed(2)} 度</b></td><td>${Number(p.l||0).toFixed(2)}</td></tr>`).join('');
    openModal(`<div class="modal-close"><button class="btn ghost sm" onclick="closeModal()">关闭</button></div>
      <h3>${esc(room||r.room||uid)} · 刷新记录</h3>
      <p class="subtitle">户号 <code>${esc(uid)}</code> · 共 ${r.count||0} 条 · 来源：${esc((r.sources||[]).join('、')||'—')}</p>
      <div class="trend-box" style="margin:12px 0">${meterTrendSvg((r.history||[]))}</div>
      <div class="table-wrap"><table><thead><tr><th>刷新时间</th><th>剩余电量</th><th>累计用量</th></tr></thead><tbody>${rows||'<tr><td colspan="3"><div class="empty">这块表还没有刷新记录</div></td></tr>'}</tbody></table></div>`,null,true,false,true);
  }catch(e){toast('刷新记录读取失败：'+e.message,true)}
}
function meterRechargeCancel(){
  const back=METER_RECHARGE_RETURN;
  if(back&&back.type==='account'&&Number.isInteger(back.index)&&back.uid){
    return meterMeterRecords(back.uid,back.index);
  }
  closeModal();
}
function meterLibRecharge(uid,room,fromAccount=false){
  if(!fromAccount)METER_RECHARGE_RETURN=null;
  openModal(`<div class="modal-close"><button class="btn ghost sm" onclick="meterRechargeCancel()">返回充值记录</button></div>
    <h3>${esc(room||'')} · 补录充值</h3>
    <p class="subtitle">用于机器人漏抓时手工补齐真实充值单；这里不发起微信支付，实际充值仍在米兰公馆公众号完成。补录后按该户号登记的电表关系推送。</p>
    <div class="field"><label>电表户号</label><input id="man-uid" value="${esc(uid)}" readonly></div>
    <div class="field"><label>充值金额（元，米兰公馆最低 100）</label><input id="man-amount" value="100" type="number" min="100" step="1"></div>
    <div class="field"><label>订单号（可留空自动生成）</label><input id="man-order" placeholder="公众号订单号"></div>
    <div class="field"><label>到账时间</label><input id="man-paid" value="${esc(meterTime(Date.now()/1000))}"></div>
    <div class="field"><label><input id="man-push" type="checkbox" checked style="width:auto;margin-right:6px">按电表登记关系立即推送</label></div>
    <div class="row" style="margin-top:12px"><button class="btn" onclick="meterLibDoManual()">确认补录</button><button class="btn ghost" onclick="meterRechargeCancel()">取消</button></div>`,null,true);
}
async function meterLibDoManual(){
  const uid=($('man-uid').value||'').trim();
  const amount=Number($('man-amount').value||0);
  if(!/^\d{6}$/.test(uid)){toast('户号必须是 6 位数字',true);return}
  if(amount<100){toast('米兰公馆单笔充值最低 100 元',true);return}
  const body={amount,orderNo:($('man-order').value||'').trim(),paidAt:($('man-paid').value||'').trim(),push:!!$('man-push').checked};
  const r=await api('/admin/api/meter/library/meters/'+encodeURIComponent(uid)+'/recharge',{method:'POST',body:JSON.stringify(body)});
  if(!r.ok){toast('补录失败：'+(r.error||'未知错误'),true);return}
  const back=METER_RECHARGE_RETURN;
  toast(r.duplicate?'这个订单号已存在，没有重复入库':`已补录：${r.room||uid} ${Number(r.amount).toFixed(0)} 元${r.queued?'，正在按登记关系推送':''}`);
  await loadMeterLibrary();
  if(back&&back.type==='account'&&Number.isInteger(back.index)&&back.uid===uid){
    await meterMeterRecords(uid,back.index);
  }else{
    closeModal();
    METER_RECHARGE_RETURN=null;
    meterLibOpen(METER_LIB.tab);
  }
}
function meterLibSimulate(){
  const stamp=new Date().toISOString().replace(/[-:TZ.]/g,'').slice(0,14);
  openModal(`<div class="modal-close"><button class="btn ghost sm" onclick="closeModal()">关闭</button></div>
    <h3>模拟一笔充值</h3>
    <p class="subtitle">不花钱预演整条链路：入库 → 找登记用户 → 按电表推送规则发通知。测试默认只入库不推送，勾选后才真推。</p>
    <div class="field"><label>电表户号（6 位）</label><input id="sim-uid" value="012348" maxlength="6"></div>
    <div class="field"><label>充值金额（元）</label><input id="sim-amount" value="100" type="number" min="1"></div>
    <div class="field"><label>订单号</label><input id="sim-order" value="TEST${stamp}"></div>
    <div class="field"><label>到账时间</label><input id="sim-paid" value="${esc(meterTime(Date.now()/1000))}"></div>
    <div class="field"><label><input id="sim-push" type="checkbox" style="width:auto;margin-right:6px">真的推送（不勾只入库）</label></div>
    <div class="row" style="margin-top:12px"><button class="btn" onclick="meterLibDoSimulate()">提交模拟</button><button class="btn ghost" onclick="closeModal()">取消</button></div>`,null,true);
}
async function meterLibDoSimulate(){
  const uid=($('sim-uid').value||'').trim();
  const body={uid,amount:Number($('sim-amount').value||0),orderNo:($('sim-order').value||'').trim(),paidAt:($('sim-paid').value||'').trim(),push:!!$('sim-push').checked};
  if(!/^\d{6}$/.test(uid)){toast('户号必须是 6 位数字',true);return}
  const r=await api('/admin/api/meter/recharges/simulate',{method:'POST',body:JSON.stringify(body)});
  if(!r.ok){toast('模拟失败：'+(r.error||'未知错误'),true);return}
  closeModal(); toast(r.duplicate?'这笔订单已存在，没有重复入库':`已入库：${r.room} ${Number(r.amount).toFixed(0)} 元${r.queued?'，正在推送':''}`);
  await meterLibOpen('recharges'); loadMeterLibrary();
}
$('meter-lib-tabs').querySelectorAll('button').forEach(b=>b.onclick=()=>meterLibOpen(b.dataset.lib));
$('meter-lib-search').onclick=meterLibSearch;
$('meter-lib-unbound').onclick=meterLibToggleUnbound;
$('meter-lib-page-input')?.addEventListener('keydown',e=>{if(e.key==='Enter')meterLibJumpPage()});
let meterQTimer=null;
$('meter-lib-q').addEventListener('keydown',e=>{if(e.key==='Enter')meterLibSearch()});
$('meter-lib-q').addEventListener('input',e=>{
  clearTimeout(meterQTimer);
  const v=String(e.target.value||'').trim();
  if(!v){meterQTimer=setTimeout(()=>{meterLibSearch()},180)}
});
$('meter-lib-refresh').onclick=loadMeterLibrary;
$('meter-lib-add').onclick=meterLibBatchAdd;
$('meter-lib-batch-delete').onclick=meterLibBatchDelete;
$('meter-lib-config').onclick=meterLibConfig;
$('meter-lib-prev').onclick=()=>meterLibGoPage(-1);
$('meter-lib-next').onclick=()=>meterLibGoPage(1);
$('meter-lib-year').addEventListener('change',meterLibStatsYearChange);
$('meter-lib-simulate').onclick=meterLibSimulate;
$('meter-refresh').onclick=loadMeter;
$('meter-export').onclick=()=>{location.href='/admin/api/meter/export'};
$('meter-rotate').onclick=async()=>{
  if(!await uiConfirm('立即轮换 App 设备授权码？旧码即刻失效。\n已绑定的 App 不受影响。',{okText:'立即轮换'}))return;
  await api('/admin/api/meter/code/rotate',{method:'POST'});toast('App 设备授权码已轮换');loadEnrollCode();
};
$('meter-code-copy').onclick=()=>{
  const text=($('meter-code').textContent||'').trim();
  if(!text||text==='读取中…'){toast('授权码还没读出来',true);return}
  if(navigator.clipboard&&navigator.clipboard.writeText){navigator.clipboard.writeText(text).then(()=>toast('已复制 App 设备授权码'),()=>toast('复制失败，请手动选中',true));return}
  const ta=document.createElement('textarea');ta.value=text;document.body.appendChild(ta);ta.select();
  try{document.execCommand('copy');toast('已复制 App 设备授权码')}catch(e){toast('复制失败，请手动选中',true)}
  ta.remove();
};
$('robot-bind-code-copy').onclick=()=>{
  const text=($('robot-bind-code').textContent||'').trim();
  if(!text||text==='读取中…'){toast('机器人绑定码还没读出来',true);return}
  if(navigator.clipboard&&navigator.clipboard.writeText){navigator.clipboard.writeText(text).then(()=>toast('已复制机器人绑定码'),()=>toast('复制失败，请手动选中',true));return}
  const ta=document.createElement('textarea');ta.value=text;document.body.appendChild(ta);ta.select();
  try{document.execCommand('copy');toast('已复制机器人绑定码')}catch(e){toast('复制失败，请手动选中',true)}
  ta.remove();
};
$('robot-bind-code-rotate').onclick=async()=>{
  if(!await uiConfirm('立即轮换机器人绑定码？旧码即刻失效。\n已绑定微信不受影响。',{okText:'立即轮换'}))return;
  await api('/admin/api/meter/robot-code/rotate',{method:'POST'});toast('机器人绑定码已轮换');loadEnrollCode();
};

/* ---------- 服务器 ---------- */
async function loadSys(){
  loadEnrollCode();
  try{
    const [o,s,a]=await Promise.all([api('/admin/api/sys/overview'),api('/admin/api/sys/services'),api('/admin/api/sys/audit?limit=500')]);
    const ov=o.overview||{};
    const tr=ov.traffic||{};
    const quota=trafficParts(tr.quotaBytes),left=trafficParts(tr.remainingBytes);
    const hasTraffic=Number(tr.quotaBytes||0)>0;
    const usedPct=Math.max(0,Number(tr.usedPercent||0));
    const leftPct=Math.max(0,Math.min(100,100-usedPct));
    const leftCls=usedPct>=90?'amber':'green';
    $('sys-stats').innerHTML=`
      <div class="kpi"><div class="kpi-top"><span class="kpi-label">CPU</span><span class="kpi-icon"><svg class="ico"><use href="#i-activity"/></svg></span></div><div class="kpi-value"><b>${ov.cpuPercent??0}</b><small>%</small></div><div class="kpi-sub"><span>${ov.cpuCores||'—'} 核</span></div><div class="kpi-foot"><i class="blue" style="width:${Math.min(100,ov.cpuPercent||0)}%"></i></div></div>
      <div class="kpi"><div class="kpi-top"><span class="kpi-label">内存</span><span class="kpi-icon green"><svg class="ico"><use href="#i-database"/></svg></span></div><div class="kpi-value"><b>${ov.memPercent??0}</b><small>%</small></div><div class="kpi-sub"><span>${fmtMB(ov.memUsed)} / ${fmtMB(ov.memTotal)}</span></div><div class="kpi-foot"><i class="green" style="width:${Math.min(100,ov.memPercent||0)}%"></i></div></div>
      <div class="kpi"><div class="kpi-top"><span class="kpi-label">磁盘</span><span class="kpi-icon amber"><svg class="ico"><use href="#i-server"/></svg></span></div><div class="kpi-value"><b>${ov.diskPercent??0}</b><small>%</small></div><div class="kpi-sub"><span>${fmtGB(ov.diskUsed)} / ${fmtGB(ov.diskTotal)}</span></div><div class="kpi-foot"><i class="amber" style="width:${Math.min(100,ov.diskPercent||0)}%"></i></div></div>
      <div class="kpi"><div class="kpi-top"><span class="kpi-label">剩余流量</span><span class="kpi-icon ${leftCls}"><svg class="ico"><use href="#i-gauge"/></svg></span></div><div class="kpi-value"><b>${hasTraffic?left.v:'—'}</b><small>${hasTraffic?left.u:''}</small></div><div class="kpi-sub"><span>${hasTraffic?`剩余 ${leftPct.toFixed(1)}% · 套餐 ${quota.v}${quota.u}`:'流量额度未配置'}</span></div><div class="kpi-foot"><i class="${leftCls}" style="width:${leftPct}%"></i></div></div>`;
    try{renderServerRelease(ov.release);}catch(e){}
    $('sys-svc').querySelector('tbody').innerHTML=(s.services||[]).map(x=>`
      <tr><td>${esc(x.display)}<div class="subtitle">${esc(x.desc||'')}</div></td>
      <td><span class="tag ${x.active==='active'?'g':'r'}">${{active:'运行中',inactive:'已停止',dead:'已停止',failed:'异常',unknown:'未知'}[x.active]||x.active}</span></td>
      <td>${{running:'运行中',dead:'已停止',waiting:'等待中',exited:'已退出',failed:'异常',stopped:'已停止'}[x.subState]||x.subState||'—'}</td><td>${x.pid||'—'}</td><td>${x.memoryKb?Math.round(x.memoryKb/1024)+' MB':'—'}</td>
      <td>${x.canControl?`<div class="row-actions"><button class="row-btn" onclick="sysCtrl('${x.unit}','start')">启动</button><button class="row-btn" onclick="sysCtrl('${x.unit}','restart')">重启</button><button class="row-btn danger" onclick="sysCtrl('${x.unit}','stop')">停止</button></div>`:'<span class="muted">只读</span>'}</td></tr>`).join('')||'<tr><td colspan="6"><div class="empty">暂无服务</div></td></tr>';
    STATE.audit=a.audit||[];
    renderAudit();
    loadReadonly();
  }catch(e){toast('服务器信息读取失败：'+e.message,true)}
}
const AUDIT_ACTION_LABELS={start:'启动服务',restart:'重启服务',stop:'停止服务',update:'修改设置',delete:'删除',backup:'创建备份',create:'新增',restore:'还原备份',login:'登录',logout:'退出登录',password:'修改密码',send:'发送消息',rotate:'轮换密钥/接入码',upload:'上传文件',download:'下载文件',export:'导出数据',view:'查看',preview:'预览',enable:'启用',revoke:'停用/吊销',ban:'封禁 IP',unban:'解封 IP',unauthorized:'未授权访问',ssh_bruteforce:'SSH 爆破尝试',ssh_auto_banned:'SSH 爆破自动封禁',ssh_password_login:'SSH 密码/root 登录',sensitive_file_download:'敏感文件下载',web_scan_detected:'网站扫描/接口爆破'};
const AUDIT_SECURITY_ACTIONS=new Set(['unauthorized','ban','unban','ssh_bruteforce','ssh_auto_banned','ssh_password_login','sensitive_file_download','web_scan_detected']);
function auditDescriptionFallback(x){
  const label=x.eventLabel||AUDIT_ACTION_LABELS[x.action]||x.action||'操作';
  const actor=x.actor||'系统';
  const target=x.target?`，对象：${x.target}`:'';
  const parts=[`${actor}执行了「${label}」${target}`];
  const req=[x.method,x.path||x.url].filter(Boolean).join(' ');
  if(req)parts.push(`请求：${req}`);
  if(x.ip)parts.push(`来源 IP：${x.ip}${x.ipLocation||x.location?`（归属地：${x.ipLocation||x.location}）`:''}`);
  if(x.detail)parts.push(`详情：${x.detail}`);
  const result=x.responseOk===true?'成功':(x.responseOk===false?'失败':'未记录结果');
  const status=x.responseStatus?`HTTP ${x.responseStatus} · `:'';
  parts.push(`结果：${status}${result}`);
  if(x.responseError)parts.push(`错误：${x.responseError}`);
  return parts.join('；')+'。';
}
function auditBodyText(v){
  if(v===null||v===undefined||v==='')return '';
  if(typeof v==='string'){
    try{return JSON.stringify(JSON.parse(v),null,2)}catch(e){return v}
  }
  try{return JSON.stringify(v,null,2)}catch(e){return String(v)}
}
function auditEventText(v){
  if(v===null||v===undefined||v==='')return '';
  if(typeof v==='string'){
    try{return JSON.stringify(JSON.parse(v),null,2)}catch(e){return v}
  }
  try{return JSON.stringify(v,null,2)}catch(e){return String(v)}
}
function auditShortUA(ua){
  const s=String(ua||'');
  if(!s)return '—';
  let browser='未知浏览器';
  if(/MicroMessenger/i.test(s))browser='微信';
  else if(/wxwork/i.test(s))browser='企业微信';
  else if(/Edg\//i.test(s))browser='Edge';
  else if(/Chrome\//i.test(s))browser='Chrome';
  else if(/Safari\//i.test(s))browser='Safari';
  else if(/Firefox\//i.test(s))browser='Firefox';
  let os='';
  if(/iPhone|iPad|iPod/i.test(s))os='iOS';
  else if(/Android/i.test(s))os='Android';
  else if(/Windows NT/i.test(s))os='Windows';
  else if(/Mac OS X/i.test(s))os='macOS';
  else if(/Linux/i.test(s))os='Linux';
  return [browser,os].filter(Boolean).join(' · ')||'未知设备';
}
function auditRequestLine(x){
  const method=x.method||'';
  const path=x.path||x.url||'';
  if(!method&&!path)return '';
  const query=x.query?`?${x.query}`:'';
  return `${method?esc(method)+' ':''}<code>${esc(path)}${esc(query)}</code>`;
}
function getAuditRows(){
  const q=(STATE.auditQuery||'').toLowerCase();
  const onlySecurity=!!($('audit-security-only')&&$('audit-security-only').checked);
  return (STATE.audit||[]).filter(x=>{
    if(onlySecurity && !(AUDIT_SECURITY_ACTIONS.has(x.action)||x.event))return false;
    return !q||JSON.stringify(x).toLowerCase().includes(q);
  });
}
function renderAudit(){
  const rows=getAuditRows();
  STATE.auditFiltered=rows;
  $('sys-audit').querySelector('tbody').innerHTML=rows.map(x=>{
    const body=auditBodyText(x.requestBody);
    const eventRaw=auditEventText(x.eventData);
    const ip=x.ip||x.remoteAddr||'—';
    const ipSubs=[];
    if(x.remoteAddr&&x.remoteAddr!==x.ip)ipSubs.push(`直连 ${esc(x.remoteAddr)}`);
    if(x.forwardedFor&&x.forwardedFor!==x.ip)ipSubs.push(`转发 ${esc(x.forwardedFor)}`);
    if(x.realIp&&x.realIp!==x.ip&&!String(x.forwardedFor||'').includes(x.realIp))ipSubs.push(`X-Real-IP ${esc(x.realIp)}`);
    const ok=x.responseOk===true;
    const resultCls=ok?'g':(x.responseOk===false?'r':'gray');
    const resultText=x.responseOk===true?'成功':(x.responseOk===false?'失败':'未记录');
    const security=AUDIT_SECURITY_ACTIONS.has(x.action)||!!x.event;
    const actionLabel=x.eventLabel||AUDIT_ACTION_LABELS[x.action]||x.action||'—';
    const description=x.description||auditDescriptionFallback(x);
    return `<tr>
      <td class="nowrap">${esc(x.ts||'')}</td>
      <td>${esc(x.actor||'—')}</td>
      <td><span class="tag ${security?'r':'gray'}">${esc(actionLabel)}</span></td>
      <td>${esc(x.target||'—')}</td>
      <td><div class="audit-desc ${security?'security':''}">${esc(description)}</div></td>
      <td class="audit-detail">
        ${x.detail?`<div class="audit-raw-detail">${esc(x.detail)}</div>`:''}
        ${auditRequestLine(x)?`<div class="subtitle audit-line">${auditRequestLine(x)}</div>`:''}
        ${body?`<details class="audit-body"><summary>请求参数（已脱敏凭据）</summary><pre>${esc(body)}</pre></details>`:''}
        ${eventRaw?`<details class="audit-body"><summary>原始安全事件字段</summary><pre>${esc(eventRaw)}</pre></details>`:''}
        ${x.responseError?`<div class="subtitle" style="color:#d33">错误：${esc(x.responseError)}</div>`:''}
        ${x.referer?`<div class="subtitle" title="${esc(x.referer)}">来源页：${esc(x.referer)}</div>`:''}
      </td>
      <td class="nowrap"><code>${esc(ip)}</code>${x.ipLocation||x.location?`<div class="subtitle">${esc(x.ipLocation||x.location)}</div>`:''}${ipSubs.length?`<div class="subtitle">${ipSubs.join('<br>')}</div>`:''}</td>
      <td><div>${esc(auditShortUA(x.userAgent))}</div>${x.userAgent?`<details class="audit-ua"><summary>完整 User-Agent</summary><div class="subtitle">${esc(x.userAgent)}</div></details>`:''}</td>
      <td class="nowrap"><span class="tag ${resultCls}">${esc(x.responseStatus||'—')} · ${resultText}</span>${x.durationMs?`<div class="subtitle">${esc(x.durationMs)} ms</div>`:''}</td>
    </tr>`;
  }).join('')||'<tr><td colspan="9"><div class="empty">没有匹配的日志</div></td></tr>';
}
function renderServerRelease(rel){
  const box=$('sys-release');
  if(!box)return;
  try{
    if(!rel||!rel.version){box.innerHTML='<div class="empty">版本信息暂不可用（后端可能尚未更新到含版本号的版本）</div>';return;}
    const rows=(rel.releases||[]).map(r=>{
      const tags=[r.current?'<span class="tag g">当前</span>':'',r.backfilled?'<span class="tag gray">历史补登</span>':''].join(' ');
      const changes=(r.changes||[]).map(c=>`<li>${esc(c)}</li>`).join('');
      return `<tr>
        <td class="nowrap">${esc(r.date||'—')}</td>
        <td class="nowrap"><b>${esc(r.version||'—')}</b> ${tags}</td>
        <td><code>${esc(r.commit||'—')}</code></td>
        <td><b>${esc(r.title||'')}</b>${changes?`<ul style="margin:6px 0 0;padding-left:18px;line-height:1.7">${changes}</ul>`:''}</td>
      </tr>`;
    }).join('');
    box.innerHTML=`
      <div class="row" style="gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:12px">
        <span class="tag g" style="font-size:13px;padding:4px 12px">服务端 ${esc(rel.version)}</span>
        <span class="muted tiny">发布日期 ${esc(rel.releasedAt||'—')}</span>
        <span class="muted tiny">健康探针 <code>/api/meter/health</code> 返回 <code>serverVersion</code></span>
      </div>
      <div class="table-wrap"><table><thead><tr><th style="width:104px">日期</th><th style="width:118px">版本</th><th style="width:168px">对应提交</th><th>更新内容</th></tr></thead><tbody>${rows||'<tr><td colspan="4"><div class="empty">暂无发布记录</div></td></tr>'}</tbody></table></div>
      <div class="muted tiny" style="margin-top:8px">2026-12-31 之前的后端变更未逐条回溯；自 v1.0 起每次后端发布在此登记。</div>`;
  }catch(e){box.innerHTML='<div class="empty">版本信息渲染失败</div>';}
}
async function sysCtrl(unit,action){
  const label={start:'启动',restart:'重启',stop:'停止'}[action]||action;
  if(!await uiConfirm(`确认 ${label} ${unit}？`,{okText:'确认'+label}))return;
  const r=await api('/admin/api/sys/control',{method:'POST',body:JSON.stringify({unit,action})});
  toast(r.ok?'操作已执行':('失败：'+(r.detail||r.error)),!r.ok);loadSys();
}
$('sys-refresh').onclick=loadSys;
$('audit-q').addEventListener('input',e=>{STATE.auditQuery=e.target.value.trim();renderAudit()});
$('audit-security-only').addEventListener('change',renderAudit);
$('audit-export').onclick=()=>{
  const exportRows=STATE.auditFiltered||getAuditRows();
  const headers=['时间','操作人','动作','目标','详细动作说明','原始详情','来源IP','IP归属地','直连IP','X-Forwarded-For','X-Real-IP','方法','路径','查询串','完整URL','User-Agent','Referer','Accept-Language','Content-Type','请求参数','响应状态','是否成功','响应错误','耗时ms','事件编号','事件时间','事件结果','来源','原因','封禁时长','原始安全事件'];
  const rows=[headers,...exportRows.map(x=>[
    x.ts||'',x.actor||'',x.eventLabel||AUDIT_ACTION_LABELS[x.action]||x.action||'',x.target||'',
    x.description||auditDescriptionFallback(x),x.detail||'',
    x.ip||'',x.ipLocation||x.location||'',x.remoteAddr||'',x.forwardedFor||'',x.realIp||'',
    x.method||'',x.path||'',x.query||'',x.url||'',x.userAgent||'',x.referer||'',
    x.acceptLanguage||'',x.contentType||'',auditBodyText(x.requestBody),
    x.responseStatus||'',x.responseOk===true?'成功':(x.responseOk===false?'失败':''),
    x.responseError||'',x.durationMs||'',x.event||'',x.eventTime||'',x.eventResult||'',x.source||'',
    x.reason||'',x.durationLabel||'',auditEventText(x.eventData)
  ])];
  const csv=rows.map(r=>r.map(v=>`"${String(v??'').replace(/"/g,'""')}"`).join(',')).join('\n');
  const blob=new Blob(['\ufeff'+csv],{type:'text/csv;charset=utf-8'});
  const a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download=`后台操作日志-${new Date().toISOString().slice(0,10)}.csv`;a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000);
};

/* ---------- 只读接入（微信插件） ---------- */
async function loadReadonly(){
  let d;
  try{ d=await api('/admin/api/readonly') }catch(e){ return }
  if(!d.ok)return;
  STATE.readonly=d;
  $('readonly-code').value=d.code||'';
  const rows=(d.tokens||[]).map(t=>{
    const active=!!t.active;
    const st=active?'<span class="tag g">启用中</span>':'<span class="tag gray">已停用</span>';
    const action=active
      ? `<button class="row-btn danger" onclick="readonlyRevoke('${esc(t.id)}')">停用</button>`
      : `<button class="row-btn danger" onclick="readonlyDelete('${esc(t.id)}')">删除记录</button>`;
    const scopes=(t.scopes||['read']).map(x=>x==='robot'?'机器人':'只读房源').join(' · ');
    return `<tr><td>${esc(t.device||'—')}</td>
      <td><span class="tag ${t.scopes&&t.scopes.includes('robot')?'a':'gray'}">${esc(scopes)}</span></td>
      <td style="max-width:360px"><code style="word-break:break-all;font-size:12px">${esc(t.token||'')}</code><div class="row-actions" style="margin-top:4px"><button class="row-btn" onclick="readonlyCopy('${esc(t.token||'')}')">复制</button></div></td>
      <td>${fmtTime(t.createdAt)}</td><td>${t.lastUsedAt?fmtTime(t.lastUsedAt):'<span class="muted">从未使用</span>'}</td>
      <td>${st}${t.revokedAt?`<div class="subtitle">${fmtTime(t.revokedAt)}</div>`:''}</td>
      <td><div class="row-actions">${action}</div></td></tr>`;
  }).join('')||'<tr><td colspan="7"><div class="empty">还没有下发过只读令牌</div></td></tr>';
  $('readonly-table').querySelector('tbody').innerHTML=rows;
}
function readonlyCopy(text){
  if(!text)return;
  if(navigator.clipboard&&navigator.clipboard.writeText){
    navigator.clipboard.writeText(text).then(()=>toast('令牌已复制'),()=>toast('复制失败，请手动选中',true));
    return;
  }
  const ta=document.createElement('textarea');ta.value=text;document.body.appendChild(ta);ta.select();
  try{document.execCommand('copy');toast('令牌已复制')}catch(e){toast('复制失败，请手动选中',true)}
  ta.remove();
}
async function readonlySaveCode(){
  const code=($('readonly-code').value||'').trim();
  if(!/^\d{4}$/.test(code)){toast('外部只读码只能是 4 位数字',true);return}
  if(!await uiConfirm(`把外部只读码改为 ${code}？旧码立即失效；已下发令牌不受影响，除非你同时清空令牌。`,{okText:'保存接入码'}))return;
  const d=await api('/admin/api/readonly/code',{method:'POST',body:JSON.stringify({code})});
  if(d.ok){toast('接入码已更新');loadReadonly()}else toast(d.detail||d.error||'保存失败',true);
}
async function readonlyIssue(){
  const device=($('readonly-device').value||'').trim()||'第三方只读工具';
  const d=await api('/admin/api/readonly/tokens',{method:'POST',body:JSON.stringify({device})});
  if(d.ok){toast('已下发新令牌，可在下表复制');$('readonly-device').value='';loadReadonly()}
  else toast(d.detail||d.error||'下发失败',true);
}
async function readonlyRevoke(id){
  if(!await uiConfirm('停用后这只令牌立即失效，插件需要重新用接入码换令牌。确认停用？',{okText:'停用令牌'}))return;
  const d=await api('/admin/api/readonly/tokens/revoke',{method:'POST',body:JSON.stringify({id})});
  if(d.ok){toast('已停用');loadReadonly()}else toast(d.detail||d.error||'操作失败',true);
}
async function readonlyDelete(id){
  if(!await uiConfirm('删除这条令牌记录？只会删记录，不能恢复。',{okText:'删除记录'}))return;
  const d=await api('/admin/api/readonly/tokens/delete',{method:'POST',body:JSON.stringify({id})});
  if(d.ok){toast('已删除');loadReadonly()}else toast(d.detail||d.error||'删除失败',true);
}
$('readonly-reset').onclick=async()=>{
  if(!await uiConfirm('清空全部已下发的只读/机器人令牌？\n清空后所有插件和第三方工具立即失效，必须重新用 4 位只读码换新令牌。房源数据不会动。',{title:'清空全部令牌',okText:'确认清空'}))return;
  const d=await api('/admin/api/readonly/tokens/reset',{method:'POST'});
  if(d.ok){toast('已清空 '+(d.removed||0)+' 条令牌');loadReadonly()}else toast(d.detail||d.error||'清空失败',true);
};
$('readonly-refresh').onclick=loadReadonly;
$('readonly-code-save').onclick=readonlySaveCode;
$('readonly-issue').onclick=readonlyIssue;

/* ---------- 空房检测轮询 ---------- */
let EMPTY_HOUSE={settings:null,task:null,reports:[]};
function ehAllFloors(){
  const out={};for(let i=4;i<=24;i++)out['1座']=(out['1座']||[]).concat([i]);
  for(let i=4;i<=21;i++)out['2座']=(out['2座']||[]).concat([i]);return out;
}
function ehSyncMode(){
  const mode=($('eh-mode')?.value||'area');
  const box=$('eh-floor-field');
  if(box)box.classList.toggle('hidden',mode==='all');
  const areaFields=['eh-area-days-field','eh-area-gap-field'];
  areaFields.forEach(id=>{const el=$(id);if(el)el.classList.toggle('hidden',mode==='all')});
  const allField=$('eh-all-gap-field');
  if(allField)allField.classList.toggle('hidden',mode!=='all');
}
function renderEhFloors(area){
  const box=$('eh-floors');
  if(!box)return;
  const towers=['1座','2座'];
  box.innerHTML=towers.map(t=>{
    const floors=t==='1座'?Array.from({length:21},(_,i)=>i+4):Array.from({length:18},(_,i)=>i+4);
    const sel=new Set(((area||{})[t]||[]).map(Number));
    return `<div><b style="margin-right:6px">${t}</b>${floors.map(f=>`<label class="subtitle" style="display:inline-flex;align-items:center;gap:3px;margin:2px 5px 2px 0"><input type="checkbox" data-tower="${t}" value="${f}" ${sel.has(f)?'checked':''}>${f}</label>`).join('')}</div>`;
  }).join('');
}
function ehStatusText(t){
  if(!t)return '还没有任务';
  const s={running:'运行中',paused:'已暂停',completed:'已完成',stopped:'已停止'}[t.status]||t.status;
  const now=t.currentRoom?` · 当前 ${esc(t.currentRoom)}`:'';
  const err=t.lastError?` · 最近错误：${esc(t.lastError)}`:'';
  return `${s} · 已刷 ${t.done||0}/${t.total||0}${now}${err}`;
}
function renderEmptyHouse(data){
  EMPTY_HOUSE=data||{settings:null,task:null,reports:[]};
  const st=EMPTY_HOUSE.settings||{};
  $('eh-mode').value=st.mode||'area';
  $('eh-query-link').value=st.queryLink||'';
  $('eh-area-days').value=st.areaRefreshDays??'';
  $('eh-meter-gap').value=st.meterGapMinutes??'';
  $('eh-full-gap').value=st.fullGapMinutes??'';
  $('eh-refresh-count').value=st.refreshCount??'';
  $('eh-fail-limit').value=st.singleFailLimit??'';
  $('eh-total-threshold').value=st.totalThreshold??'';
  $('eh-single-threshold').value=st.singleThreshold??'';
  renderEhFloors(st.area||ehAllFloors());
  ehSyncMode();
  const t=EMPTY_HOUSE.task;
  const chip=$('eh-state-chip');
  chip.textContent=t?({running:'运行中',paused:'已暂停',completed:'已完成',stopped:'已停止'}[t.status]||t.status):'未开始';
  chip.className='chip '+(t&&t.status==='running'?'green':(t&&t.status==='paused'?'amber':'gray'));
  $('eh-status').innerHTML=ehStatusText(t);
  const pct=t&&t.total?Math.min(100,Math.round((t.done||0)*100/t.total)):0;
  $('eh-progress-bar').style.width=pct+'%';
  const ehPb=$('eh-progress-btn');
  if(ehPb)ehPb.style.display=(t&&(t.status==='running'||t.status==='paused'))?'':'none';
  const reports=EMPTY_HOUSE.reports||[];
  $('eh-report-table').querySelector('tbody').innerHTML=reports.map(r=>{
    const s=r.summary||{};
    return `<tr><td>${esc(meterTime(r.createdAt))}</td><td>${esc(r.mode==='area'?'指定区域':'全库')}</td><td><b>${s.empty||0}</b></td><td>${s.occupied||0}</td><td>${s.insufficient||0}</td><td><button class="row-btn" onclick="ehViewReport('${esc(r.id)}')">查看报告</button></td></tr>`;
  }).join('')||'<tr><td colspan="6"><div class="empty">还没有检测报告</div></td></tr>';
}
async function loadEmptyHouse(){
  if(!$('eh-state-chip'))return;
  try{
    const r=await api('/admin/api/meter/empty/status?reportLimit=10');
    if(!r.ok)throw new Error(r.error||'接口未返回');
    renderEmptyHouse(r);
  }catch(e){
    renderEmptyHouse({settings:null,task:null,reports:[]});
    $('eh-status').textContent='空房检测读取失败：'+e.message;
  }
}
function ehCollectSettings(){
  const area={'1座':[],'2座':[]};
  $('eh-floors').querySelectorAll('input[type=checkbox]').forEach(c=>{if(c.checked)area[c.dataset.tower].push(Number(c.value))});
  return {
    mode:$('eh-mode').value,
    queryLink:($('eh-query-link').value||'').trim(),
    area,
    areaRefreshDays:$('eh-area-days').value,
    meterGapMinutes:$('eh-meter-gap').value,
    fullGapMinutes:$('eh-full-gap').value,
    refreshCount:$('eh-refresh-count').value,
    singleFailLimit:$('eh-fail-limit').value,
    totalThreshold:$('eh-total-threshold').value,
    singleThreshold:$('eh-single-threshold').value,
  };
}
async function ehSave(showToast=true){
  const r=await api('/admin/api/meter/empty/settings',{method:'POST',body:JSON.stringify(ehCollectSettings())});
  if(!r.ok){toast('保存失败：'+(r.error||'未知错误'),true);return false}
  if(showToast)toast('空房检测设置已保存');
  await loadEmptyHouse();return true;
}
async function ehStart(){
  if(!await ehSave(false))return;
  if(!await uiConfirm('开始空房检测任务？\n任务会按设置逐台抄表，可随时暂停/继续/停止；全库模式耗时较长。',{title:'开始空房检测',okText:'开始'}))return;
  const r=await api('/admin/api/meter/empty/start',{method:'POST',body:JSON.stringify({mode:$('eh-mode').value})});
  if(!r.ok){toast('启动失败：'+(r.error||'未知错误'),true);return}
  toast('空房检测任务已启动');loadEmptyHouse();
}
async function ehControl(action){
  if(action==='stop'&&!await uiConfirm('停止当前空房检测任务？\n已刷到的读数会保留并生成一份停止时的报告。',{okText:'停止任务'}))return;
  if(action==='pause'&&!await uiConfirm('暂停当前任务？已刷读数保留，继续后接着跑。',{okText:'暂停'}))return;
  const r=await api('/admin/api/meter/empty/'+action,{method:'POST',body:'{}'});
  if(!r.ok){toast('操作失败：'+(r.error||'未知错误'),true);return}
  toast({pause:'已暂停',resume:'已继续',stop:'已停止'}[action]||'操作完成');loadEmptyHouse();
}
let EH_REPORT=null;
let EH_REPORT_TAB='all';
let EH_REPORT_Q='';
const EH_RESULT_TABS=[['all','全部'],['疑似空房','疑似空房'],['有人居住','有人居住'],['数据不足','数据不足'],['读取失败','读取失败']];
function ehFmtDuration(sec){
  sec=Math.max(0,Math.floor(Number(sec)||0));
  if(sec<60)return sec+' 秒';
  const m=Math.floor(sec/60),s=sec%60;
  if(m<60)return m+' 分'+(s?(' '+s+' 秒'):'');
  return Math.floor(m/60)+' 时 '+(m%60)+' 分';
}
function ehResultTag(result){
  const map={'疑似空房':'amber','有人居住':'g','数据不足':'gray','读取失败':'red'};
  const cls=map[result]||'gray';
  return `<span class="tag ${cls}">${esc(result||'-')}</span>`;
}
function ehReportInfo(rep){
  const p=rep.params||{};const stg=rep.settings||{};
  const pv=k=>{
    if(p[k]!==undefined&&p[k]!==null&&p[k]!=='')return p[k];
    if(stg[k]!==undefined&&stg[k]!==null&&stg[k]!=='')return stg[k];
    return '-';
  };
  const total=(rep.summary&&(rep.summary.total||rep.summary.Total))||0;
  const scope=(rep.scope&&rep.scope.text)
    ||(rep.mode==='all'
      ? `全库所有电表${total?'（共 '+total+' 块）':''}`
      : `指定区域${total?'（本次检测 '+total+' 块）':''}`);
  const gap=rep.mode==='area'?pv('meterGapMinutes'):pv('fullGapMinutes');
  const dur=rep.durationText||ehFmtDuration(
    (rep.startedAt&&rep.endedAt)?(rep.endedAt-rep.startedAt):0);
  const items=[
    ['检测对象',scope],
    ['检测模式',`${rep.modeName||'-'} · ${rep.statusName||rep.status||'-'}`],
    ['触发方式',rep.triggerName||'手动触发'],
    ['操作人',rep.operator||'-'],
    ['开始时间',meterTime(rep.startedAt)],
    ['结束时间',meterTime(rep.endedAt)],
    ['总耗时',dur],
    ['成功读数 / 失败上限',`${pv('refreshCount')} 次 / ${pv('singleFailLimit')} 次`],
    ['累计 / 单次阈值',`${pv('totalThreshold')} 度 / ${pv('singleThreshold')} 度`],
    [rep.mode==='area'?'两表间隔 / 复测周期':'相邻表间隔',
      rep.mode==='area'?`${gap} 分钟 / ${pv('areaRefreshDays')} 天`:`${gap} 分钟`],
  ];
  return `<div class="eh-info-grid">${items.map(([k,v])=>
    `<div class="eh-info"><span>${esc(k)}</span><b>${esc(v)}</b></div>`).join('')}</div>`;
}
function ehRenderReportRows(){
  const tb=$('eh-report-rows');
  if(!tb||!EH_REPORT)return;
  const q=EH_REPORT_Q.trim().toLowerCase();
  let rows=EH_REPORT.rows||[];
  if(EH_REPORT_TAB!=='all')rows=rows.filter(x=>x.result===EH_REPORT_TAB);
  if(q)rows=rows.filter(x=>`${x.uid||''} ${x.room||''} ${x.reason||''}`.toLowerCase().includes(q));
  tb.innerHTML=rows.map(x=>`<tr>
      <td><code>${esc(x.uid)}</code><div class="subtitle">${esc(x.room)}</div></td>
      <td>${ehResultTag(x.result)}</td>
      <td class="muted eh-reason">${esc(x.reason)}</td>
      <td>${x.success||0}</td>
    </tr>`).join('')
    ||'<tr><td colspan="4"><div class="empty">没有符合条件的明细</div></td></tr>';
  const cnt=$('eh-report-shown');
  if(cnt)cnt.textContent=`显示 ${rows.length} / ${(EH_REPORT.rows||[]).length} 块`;
}
function ehSetReportTab(tab){
  EH_REPORT_TAB=tab;
  document.querySelectorAll('.eh-tab[data-r]').forEach(b=>
    b.classList.toggle('on',b.dataset.r===tab));
  ehRenderReportRows();
}
function ehReportSearch(v){EH_REPORT_Q=v||'';ehRenderReportRows()}
async function ehExportPdf(btn){
  if(!EH_REPORT||!EH_REPORT.id)return;
  const id=EH_REPORT.id;
  try{
    if(btn){btn.disabled=true;btn.textContent='生成中…'}
    const resp=await fetch('/admin/api/meter/empty/report/'+encodeURIComponent(id)+'/pdf',
      {credentials:'same-origin'});
    if(!resp.ok){
      let msg='';
      try{const j=await resp.json();msg=j.detail||j.error||''}catch(e){}
      throw new Error(msg||('HTTP '+resp.status));
    }
    const blob=await resp.blob();
    const url=URL.createObjectURL(blob);
    const a=document.createElement('a');
    a.href=url;a.download=`空房检测报告-${id}.pdf`;
    document.body.appendChild(a);a.click();a.remove();
    setTimeout(()=>URL.revokeObjectURL(url),5000);
    toast('PDF 已开始下载');
  }catch(e){toast('导出 PDF 失败：'+e.message,true)}
  finally{if(btn){btn.disabled=false;btn.textContent='导出 PDF'}}
}
async function ehViewReport(id){
  try{
    const r=await api('/admin/api/meter/empty/report/'+encodeURIComponent(id));
    if(!r.ok)throw new Error(r.error||'读取失败');
    EH_REPORT=r.report||{};
    EH_REPORT_TAB='all';EH_REPORT_Q='';
    const s=EH_REPORT.summary||{};
    const tabs=EH_RESULT_TABS.map(([k,name])=>{
      const n=k==='all'?(s.total||0):(s[{ '疑似空房':'empty','有人居住':'occupied','数据不足':'insufficient','读取失败':'failed'}[k]]||0);
      return `<button class="eh-tab${k==='all'?' on':''}" data-r="${esc(k)}" onclick="ehSetReportTab('${esc(k)}')">${esc(name)} ${n}</button>`;
    }).join('');
    openModal(`<div class="modal-close">
        <button class="btn ghost sm" id="eh-pdf-btn" onclick="ehExportPdf(this)">导出 PDF</button>
        <button class="btn ghost sm" onclick="closeModal()">关闭</button>
      </div>
      <h3>空房检测报告 · ${esc(EH_REPORT.modeName||'')}</h3>
      ${ehReportInfo(EH_REPORT)}
      <div class="eh-filter-bar">
        <div class="eh-tabs">${tabs}</div>
        <input class="eh-search" placeholder="搜索户号 / 房号 / 理由" oninput="ehReportSearch(this.value)">
      </div>
      <div class="eh-shown muted" id="eh-report-shown"></div>
      <div class="table-wrap"><table><thead><tr><th>户号 / 房号</th><th>结果</th><th>判定理由</th><th>成功读数</th></tr></thead>
        <tbody id="eh-report-rows"></tbody></table></div>`,null,true,false,true);
    const mb=$('modal-box'); if(mb) mb.classList.add('eh-fit');
    ehRenderReportRows();
  }catch(e){toast('报告读取失败：'+e.message,true)}
}

/* ---- 进行中任务的详细进度 ---- */
let EH_PROG_TIMER=null;
let EH_PROG_TAB='all';
const EH_PROG_TABS=[['all','全部'],['completed','已完成'],['failed','失败跳过'],['retrying','重试中'],['waiting','等待中']];
function ehProgStateTag(st){
  const map={completed:['g','已完成'],failed:['red','失败跳过'],retrying:['amber','失败重试'],waiting:['blue','等待中']};
  const [cls,name]=map[st]||['gray',st];
  return `<span class="tag ${cls}">${name}</span>`;
}
function ehProgNextText(x,now){
  if(x.state==='completed')return '已完成';
  if(x.state==='failed')return '已跳过';
  if(x.state==='retrying')return x.failStreak?`连续失败 ${x.failStreak} 次，将重试`:'等待重试';
  if(x.dueInSec>0)return `${ehFmtDuration(x.dueInSec)}后开始`;
  return x.nextAt?meterTime(x.nextAt):'排队中';
}
function ehRenderProgress(r){
  const head=$('eh-progress-head'),tb=$('eh-progress-rows'),tabs=$('eh-prog-tabs');
  if(!head||!tb)return;
  const t=r.task||{};const c=r.counts||{};const now=r.now||Date.now()/1000;
  if(!t.id){
    head.innerHTML='<div class="empty">当前没有进行中的检测任务</div>';
    if(tabs)tabs.innerHTML='';
    tb.innerHTML='';
    return;
  }
  const pct=t.total?Math.min(100,Math.round((t.done||0)*100/t.total)):0;
  const running=t.status==='running';
  const elapsed=t.startedAt?ehFmtDuration((running?now:(t.endedAt||now))-t.startedAt):'-';
  head.innerHTML=`
    <div class="eh-prog-top">
      <span class="chip ${running?'green':(t.status==='paused'?'amber':'gray')}">${ehStatusText(t).split(' · ')[0]||'-'}</span>
      <b>${esc(t.currentRoom?('正在处理 '+t.currentRoom):(t.status==='paused'?'已暂停':''))}</b>
      <span class="muted">进度 ${t.done||0}/${t.total||0}（${pct}%）· 已用时 ${elapsed}</span>
    </div>
    <div class="meter-progress" style="margin:8px 0 4px"><i style="width:${pct}%"></i></div>`;
  if(tabs){
    tabs.innerHTML=EH_PROG_TABS.map(([k,name])=>{
      const n=k==='all'?(t.total||0):(c[k]||0);
      return `<button class="eh-tab${k===EH_PROG_TAB?' on':''}" data-p="${k}" onclick="ehSetProgTab('${k}')">${name} ${n}</button>`;
    }).join('');
  }
  const items=r.items||[];
  tb.innerHTML=items.map(x=>{
    const detail=x.lastError?esc(x.lastError)
      :(x.lastTs?`最近读数 ${meterTime(x.lastTs)} · 累计 ${x.total??'-'} 度`: '尚未读到数据');
    return `<tr>
      <td><code>${esc(x.uid)}</code><div class="subtitle">${esc(x.room)}</div></td>
      <td>${ehProgStateTag(x.state)}</td>
      <td>${x.success||0}/${r.refreshCount||'-'}</td>
      <td>${x.failStreak||0}</td>
      <td class="muted">${esc(ehProgNextText(x,now))}</td>
      <td class="muted eh-reason">${detail}</td>
    </tr>`;
  }).join('')||'<tr><td colspan="6"><div class="empty">没有符合条件的表</div></td></tr>';
}
async function ehRefreshProgress(){
  if(!$('eh-progress-rows'))return;
  try{
    const r=await api('/admin/api/meter/empty/progress?state='+encodeURIComponent(EH_PROG_TAB));
    if(!r.ok)throw new Error(r.error||'读取失败');
    if($('eh-progress-rows'))ehRenderProgress(r);
  }catch(e){
    const tb=$('eh-progress-rows');
    if(tb)tb.innerHTML=`<tr><td colspan="6"><div class="empty">进度读取失败：${esc(e.message)}</div></td></tr>`;
  }
}
function ehSetProgTab(k){
  EH_PROG_TAB=k;
  document.querySelectorAll('.eh-tab[data-p]').forEach(b=>b.classList.toggle('on',b.dataset.p===k));
  ehRefreshProgress();
}
function ehOpenProgress(){
  if(EH_PROG_TIMER){clearInterval(EH_PROG_TIMER);EH_PROG_TIMER=null}
  EH_PROG_TAB='all';
  openModal(`<div class="modal-close">
      <button class="btn ghost sm" onclick="ehRefreshProgress()">刷新</button>
      <button class="btn ghost sm" onclick="closeModal()">关闭</button>
    </div>
    <h3>空房检测详细进度</h3>
    <div id="eh-progress-head" class="eh-prog-head"></div>
    <div class="eh-filter-bar"><div class="eh-tabs" id="eh-prog-tabs"></div></div>
    <div class="table-wrap"><table><thead><tr>
      <th>户号 / 房号</th><th>状态</th><th>成功读数</th><th>连续失败</th><th>下一次</th><th>最近情况</th>
    </tr></thead><tbody id="eh-progress-rows"></tbody></table></div>`,null,true,false,true);
  ehRefreshProgress();
  EH_PROG_TIMER=setInterval(()=>{
    if(!$('eh-progress-rows')){clearInterval(EH_PROG_TIMER);EH_PROG_TIMER=null;return}
    ehRefreshProgress();
  },4000);
}
$('eh-save').onclick=()=>ehSave(true);
$('eh-start').onclick=ehStart;
$('eh-pause').onclick=()=>ehControl('pause');
$('eh-resume').onclick=()=>ehControl('resume');
$('eh-stop').onclick=()=>ehControl('stop');
$('eh-progress-btn').onclick=ehOpenProgress;
$('eh-refresh').onclick=loadEmptyHouse;
$('eh-mode').addEventListener('change',ehSyncMode);
ehSyncMode();
