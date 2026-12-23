/* ============================================================
   服务器文件管理（只读）
   ============================================================ */
const FILES_STATE={path:'media_v2',data:null,selected:new Set(),sort:'name',asc:true,q:''};
function filesHuman(n){
  n=Number(n||0);const u=['B','KB','MB','GB','TB'];let i=0;while(n>=1024&&i<u.length-1){n/=1024;i++}
  return (i?'':'')+n.toFixed(i?2:0)+' '+u[i];
}
function filesTime(ts){if(!ts)return'—';const d=new Date(ts*1000);return `${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,'0')}-${String(d.getDate()).padStart(2,'0')} ${String(d.getHours()).padStart(2,'0')}:${String(d.getMinutes()).padStart(2,'0')}`}
function filesIcon(t){return t==='dir'?'i-folder':t==='image'?'i-image':t==='video'?'i-play':t==='text'?'i-file-text':'i-file'}
function filesBread(path){
  const parts=String(path||'').split('/').filter(Boolean),out=[];
  let cur='';
  parts.forEach((p,i)=>{cur=cur?cur+'/'+p:p;out.push(`<button class="crumb" onclick="filesOpen('${esc(cur)}')">${esc(p)}</button>`)});
  return out.join('<span class="crumb-sep">/</span>');
}
function filesEntries(){
  const d=FILES_STATE.data||{},q=FILES_STATE.q.toLowerCase();
  let list=(d.entries||[]).filter(x=>!q||x.name.toLowerCase().includes(q));
  const dir=(a,b)=>(a.type==='dir'?0:1)-(b.type==='dir'?0:1);
  list.sort((a,b)=>{
    if(dir(a,b))return dir(a,b);
    let v=0;
    if(FILES_STATE.sort==='size')v=Number(a.size)-Number(b.size);
    else if(FILES_STATE.sort==='mtime')v=Number(a.mtime)-Number(b.mtime);
    else v=a.name.localeCompare(b.name,'zh');
    return FILES_STATE.asc?v:-v;
  });
  return list;
}
function renderFiles(){
  const d=FILES_STATE.data||{};
  const stats=$('files-stats');
  if(stats)stats.innerHTML=`
    <div class="kpi"><div class="kpi-top"><span class="kpi-label">当前目录</span><span class="kpi-icon"><svg class="ico"><use href="#i-folder"/></svg></span></div><div class="kpi-value"><b>${d.count||0}</b><small>项</small></div><div class="kpi-sub"><span>${esc(d.dirSizeText||'0 B')}</span></div></div>
    <div class="kpi"><div class="kpi-top"><span class="kpi-label">磁盘可用</span><span class="kpi-icon ${d.disk&&d.disk.percent>90?'red':'green'}"><svg class="ico"><use href="#i-server"/></svg></span></div><div class="kpi-value"><b>${esc((d.disk&&d.disk.freeText)||'—')}</b><small>可用</small></div><div class="kpi-sub"><span>已用 ${d.disk?d.disk.percent:0}%</span></div></div>
    <div class="kpi"><div class="kpi-top"><span class="kpi-label">已选文件</span><span class="kpi-icon"><svg class="ico"><use href="#i-check-circle"/></svg></span></div><div class="kpi-value"><b>${FILES_STATE.selected.size}</b><small>项</small></div><div class="kpi-sub"><span>${FILES_STATE.selected.size?'可批量下载':'勾选后可下载'}</span></div></div>`;
  if($('files-crumb'))$('files-crumb').innerHTML=filesBread(FILES_STATE.path);
  if($('files-summary'))$('files-summary').textContent=`${d.count||0} 项 · ${d.dirSizeText||'0 B'}`;
  const tb=$('files-rows');if(!tb)return;
  const list=filesEntries();
  if(!list.length){tb.innerHTML='<div class="empty">该目录没有文件</div>';return}
  tb.innerHTML=list.map(x=>{
    const sel=FILES_STATE.selected.has(x.path);
    const actions=x.type==='dir'?`<button class="row-btn" onclick="filesOpen('${esc(x.path)}')">打开</button>`:
      `${x.previewable?`<button class="row-btn" onclick="filesPreview('${esc(x.path)}','${x.type}','${esc(x.name)}')">预览</button>`:''}
       ${x.downloadable?`<a class="row-btn" href="/admin/api/files/download?path=${encodeURIComponent(x.path)}">下载</a>`:''}
       ${x.locked?'<span class="chip red"><span class="dot"></span>已锁</span>':''}`;
    return `<div class="file-row ${sel?'on':''}">
      <label class="chk"><input type="checkbox" ${sel?'checked':''} ${x.locked?'disabled':''} onchange="filesSelect('${esc(x.path)}',this.checked)"></label>
      <span class="file-ico">${x.thumbUrl?`<img class="file-thumb" loading="lazy" src="${esc(x.thumbUrl)}" alt="">`:`<svg class="ico"><use href="#${filesIcon(x.type)}"/></svg>`}</span>
      <button class="file-name" onclick="${x.type==='dir'?`filesOpen('${esc(x.path)}')`:`filesPreview('${esc(x.path)}','${x.type}','${esc(x.name)}')`}">${esc(x.name)}</button>
      <span class="file-comment" title="${esc(x.comment||'')}">${esc(x.comment||'—')}</span>
      <span class="file-type">${x.type==='dir'?'目录':esc(x.type)}</span>
      <span class="file-size">${x.type==='dir'?'—':esc(x.sizeText)}</span>
      <span class="file-time">${filesTime(x.mtime)}</span>
      <span class="file-actions">${actions}</span>
    </div>`;
  }).join('');
  const tree=$('files-tree');
  if(tree){
    const roots=(d.roots||[]);
    tree.innerHTML=roots.map(r=>`<button class="tree-item ${FILES_STATE.path.split('/')[0]===r?'on':''}" onclick="filesOpen('${esc(r)}')"><svg class="ico"><use href="#i-folder"/></svg>${esc(r)}</button>`).join('');
  }
}
async function filesOpen(path){
  FILES_STATE.path=path;FILES_STATE.selected.clear();FILES_STATE.q='';
  if($('files-search'))$('files-search').value='';
  await loadFiles();
}
async function loadFiles(){
  let d;
  try{d=await api('/admin/api/files/list?path='+encodeURIComponent(FILES_STATE.path))}catch(e){toast('文件列表读取失败：'+e.message,true);return}
  if(!d.ok){toast('读取失败：'+(d.error||''),true);return}
  FILES_STATE.data=d;FILES_STATE.path=d.path||FILES_STATE.path;renderFiles();
}
function filesSelect(path,on){if(on)FILES_STATE.selected.add(path);else FILES_STATE.selected.delete(path);renderFiles()}
function filesSort(k){if(FILES_STATE.sort===k)FILES_STATE.asc=!FILES_STATE.asc;else{FILES_STATE.sort=k;FILES_STATE.asc=true}renderFiles()}
let filesSearchTimer=null;
function filesSearch(v){
  FILES_STATE.q=String(v||'').trim();
  clearTimeout(filesSearchTimer);
  if(!FILES_STATE.q){loadFiles();return}
  filesSearchTimer=setTimeout(()=>filesSearchRun(),300);
}
async function filesSearchRun(){
  let d;
  try{d=await api('/admin/api/files/search?q='+encodeURIComponent(FILES_STATE.q)+'&limit=120')}catch(e){toast('搜索失败：'+e.message,true);return}
  if(!d.ok){toast('搜索失败：'+(d.error||''),true);return}
  FILES_STATE.data=d;
  renderFiles();
  if($('files-summary'))$('files-summary').textContent=`搜索“${FILES_STATE.q}”：${d.count||0} 项`;
}
function filesDownloadSelected(){
  const rows=(FILES_STATE.data?.entries||[]).filter(x=>FILES_STATE.selected.has(x.path)&&x.downloadable);
  if(!rows.length){toast('先勾选可下载的文件',true);return}
  rows.forEach((x,i)=>setTimeout(()=>{const a=document.createElement('a');a.href='/admin/api/files/download?path='+encodeURIComponent(x.path);a.download=x.name;document.body.appendChild(a);a.click();a.remove()},i*250));
}
async function filesPreview(path,type,name){
  const box=$('files-preview');if(!box)return;
  box.classList.remove('hidden');
  box.innerHTML=`<div class="card-head"><div class="card-title"><b>${esc(name)}</b><span>${esc(path)}</span></div><button class="icon-btn" onclick="$('files-preview').classList.add('hidden')"><svg class="ico"><use href="#i-x"/></svg></button></div><div class="file-preview-body" id="file-preview-body">加载中…</div>`;
  const body=$('file-preview-body');
  if(type==='image'){body.innerHTML=`<img src="/admin/api/files/raw?path=${encodeURIComponent(path)}" alt="${esc(name)}">`;return}
  if(type==='video'){body.innerHTML=`<video src="/admin/api/files/raw?path=${encodeURIComponent(path)}" controls preload="metadata"></video>`;return}
  if(type==='text'){
    try{const r=await fetch('/admin/api/files/raw?path='+encodeURIComponent(path));const t=await r.text();body.innerHTML=`<pre>${esc(t.slice(0,200000))}</pre>`}catch(e){body.textContent='读取失败：'+e.message}
    return;
  }
  body.innerHTML=`<div class="empty">该类型不支持在线预览，请下载查看</div>`;
}
