'use strict';
const $ = id => document.getElementById(id);
const state = {snapshot:null, history:[], selected:null, since:0, session:null, pending:false, lastSuccess:0, profile:null, revision:null, bridge:null, connecting:false, newProfile:null, templates:[]};
const states = {running:'运行中',passed:'已完成',failed:'已停止 · 有报错',starting:'正在启动',
  resource_preflight:'显存预检',waiting_for_gpu:'等待 GPU',resource_unavailable:'等待资源处理',
  analyzing:'正在分析',not_found:'等待实验目录',unknown:'状态未知',read_error:'状态读取失败'};
const isNum = x => typeof x === 'number' && Number.isFinite(x);
const fmt = (x,d=1) => isNum(x) ? x.toLocaleString('zh-CN',{minimumFractionDigits:d,maximumFractionDigits:d}) : '—';
const gib = x => isNum(x) ? fmt(x/1024,2) : '—';
const pct = x => Math.max(0,Math.min(100,isNum(x)?x:0));
const esc = x => String(x??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const clock = t => t ? new Intl.DateTimeFormat('zh-CN',{hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false}).format(new Date(t)) : '—';
function duration(seconds){if(seconds<3600)return Math.ceil(seconds/60)+' 分钟';return fmt(seconds/3600,1)+' 小时';}
function node(html){const t=document.createElement('template');t.innerHTML=html.trim();return t.content.firstElementChild;}
function gpuTag(gpu,exp){
  if((exp.workers||[]).some(w=>Number(w.gpu)===gpu.index)) return ['本实验运行','running'];
  return ['监测中',''];
}
function renderOverview(data){
  const exp=data.experiment||{};
  $('subtitle').textContent=`${exp.phase?'Phase '+exp.phase+' · ':''}${exp.run_name||'服务器遥测'}${exp.max_mpc_rounds?' · MPC 上限 '+exp.max_mpc_rounds+' 轮':''}`;
  $('completed').textContent=fmt(exp.complete,0);
  $('planned').textContent=exp.planned?' / '+fmt(exp.planned,0):'';
  $('totalBar').style.width=pct(exp.planned?100*exp.complete/exp.planned:0)+'%';
  $('progressNote').textContent=isNum(exp.complete)&&exp.planned?`${fmt(100*exp.complete/exp.planned,1)}% · 单位 ${exp.unit||'episode'}${isNum(exp.streams_planned)?' · 已完成 '+(exp.streams_complete||0)+' / '+exp.streams_planned+' 条流':''}`:'尚无可用进度 · 请检查结果目录与读取规则';
  $('runState').textContent=states[exp.state]||exp.state||'等待采集';
  $('runState').classList.toggle('error-text',exp.state==='failed'||exp.state==='read_error');
  $('workerNote').textContent=exp.supervisor_alive==null?'尚未适配进程归属':`${(exp.workers||[]).length} 个活跃 worker · 调度器${exp.supervisor_alive?'存活':'未运行'}${exp.recovery?' · 断点续跑':''}`;
  $('adapterName').textContent=exp.adapter_label||'实验状态文件';
  $('experimentPath').textContent=exp.run_dir||'等待实验目录';
  $('adapterNote').textContent=exp.state_updated_utc?'状态更新时间 '+exp.state_updated_utc:'GPU 与实验状态分别采集';
  const values=state.history.filter(p=>p.t>=Date.now()-5*60*1000&&isNum(p.complete));
  const first=values[0],last=values[values.length-1];
  const delta=first&&last?last.complete-first.complete:0;
  const elapsed=first&&last?(last.t-first.t)/1000:0;
  let eta='吞吐量需要至少 1 分钟的观测';
  if(isNum(exp.complete)&&exp.planned&&exp.complete>=exp.planned)eta='全部 '+(exp.unit||'episode')+' 已完成';
  else if(exp.state==='read_error')eta='进度读取失败，暂无法估算';
  else if(['failed','resource_unavailable'].includes(exp.state))eta='当前任务已停止';
  else if(elapsed>=60&&delta>0){
    eta=`近 ${fmt(elapsed/60,1)} 分钟：${fmt(delta*60/elapsed,1)} ${exp.unit||'episode'}/min`;
    if(exp.state==='running'&&exp.planned)eta+=` · 预计剩余 ${duration((exp.planned-exp.complete)*elapsed/delta)}`;
  }else if(elapsed>=60)eta='近 5 分钟暂无新增完成记录';
  $('eta').textContent=eta;
}
function renderGPUs(data){
  const exp=data.experiment||{},gpus=data.gpus||[];
  if(state.selected===null||!gpus.some(g=>g.index===state.selected)){
    const active=(exp.workers||[]).map(w=>Number(w.gpu));
    state.selected=active.find(i=>gpus.some(g=>g.index===i))??gpus[0]?.index??null;
  }
  // Keep the focused card DOM in place across live updates.
  for(const gpu of gpus){
    let card=$('gpu-'+gpu.index);
    if(!card){card=document.createElement('button');card.id='gpu-'+gpu.index;card.type='button';card.className='gpu-card';
      card.addEventListener('click',()=>{state.selected=gpu.index;renderGPUs(state.snapshot);renderDetail(state.snapshot);});$('gpuGrid').append(card);}
    const [tag,tagClass]=gpuTag(gpu,exp);
    const used=isNum(gpu.used_mib)&&gpu.total_mib?100*gpu.used_mib/gpu.total_mib:0;
    card.classList.toggle('selected',state.selected===gpu.index);
    card.setAttribute('aria-pressed',String(state.selected===gpu.index));
    card.setAttribute('aria-label',`GPU ${gpu.index}，空闲 ${gib(gpu.free_mib)} GiB，利用率 ${fmt(gpu.util_pct,0)}%，${tag}`);
    card.innerHTML=`<div class="gpu-top"><strong>GPU ${gpu.index}</strong><span class="tag ${tagClass}">${tag}</span></div>
      <div class="gpu-name">${esc(gpu.name)}</div><div class="free-value">${gib(gpu.free_mib)}<small>GiB 空闲</small></div>
      <div class="bar-track"><div class="bar-used" style="width:${pct(used)}%"></div></div>
      <div class="gpu-stats"><span>已用 ${gib(gpu.used_mib)} GiB</span><span>总计 ${gib(gpu.total_mib)} GiB</span></div>
      <div class="util-row"><span>利用率</span><div class="util-track"><div class="util-fill" style="width:${pct(gpu.util_pct)}%"></div></div><span class="util-number">${fmt(gpu.util_pct,0)}%</span></div>
      <div class="gpu-footer"><span>${fmt(gpu.temp_c,0)} °C</span><span>${fmt(gpu.power_w,0)} / ${fmt(gpu.power_limit_w,0)} W</span></div>`;
  }
  for(const el of [...$('gpuGrid').children])if(!gpus.some(g=>el.id==='gpu-'+g.index))el.remove();
  $('sampleTime').textContent=`采集 ${clock(data.gpu_collected_ms)} · ${data.interval_s||5} 秒刷新${data.gpu_stale?' · GPU 数据暂未更新':''}`;
}
function chart(container,points,maxY,memory){
  container.classList.toggle('memory',memory);
  if(!points.length){container.replaceChildren(node('<div class="chart-empty">等待有效采样</div>'));return;}
  const width=Math.max(230,container.clientWidth||480),height=195,left=42,right=14,top=22,bottom=29;
  const innerW=width-left-right,innerH=height-top-bottom;
  const actualStart=points[0].t,end=points[points.length-1].t;
  const start=end-actualStart<60000?end-60000:actualStart;
  const scaleX=t=>left+innerW*(t-start)/Math.max(1,end-start);
  const scaleY=v=>top+innerH*(1-v/maxY);
  const valid=points.filter(p=>isNum(p.v));
  const latest=valid[valid.length-1];
  const segments=[];let segment=[];let prev=null;
  for(const p of points){
    if(!isNum(p.v)||(prev!==null&&p.t-prev>20000)){
      if(segment.length)segments.push(segment);segment=[];
    }
    if(isNum(p.v))segment.push(p);
    prev=p.t;
  }
  if(segment.length)segments.push(segment);
  let marks='';
  for(let i=0;i<=2;i++){
    const value=maxY*i/2,y=scaleY(value);
    marks+=`<line class="grid-line" x1="${left}" x2="${width-right}" y1="${y}" y2="${y}"/><text class="axis-label" x="${left-8}" y="${y+4}" text-anchor="end">${fmt(value,memory?1:0)}</text>`;
  }
  for(const [t,anchor] of [[start,'start'],[(start+end)/2,'middle'],[end,'end']]){
    marks+=`<text class="axis-label" x="${scaleX(t)}" y="${height-5}" text-anchor="${anchor}">${clock(t).slice(0,5)}</text>`;
  }
  for(const seg of segments){
    const path=seg.map((p,i)=>`${i?'L':'M'}${scaleX(p.t).toFixed(2)},${scaleY(p.v).toFixed(2)}`).join(' ');
    if(seg.length>1)marks+=`<path class="area" d="${path} L${scaleX(seg[seg.length-1].t)},${top+innerH} L${scaleX(seg[0].t)},${top+innerH} Z"/>`;
    marks+=`<path class="trace" d="${path}"/>`;
  }
  if(latest)marks+=`<circle cx="${scaleX(latest.t)}" cy="${scaleY(latest.v)}" r="3" fill="${memory?'#297fae':'#178d79'}"/>`;
  container.innerHTML=`<svg viewBox="0 0 ${width} ${height}" role="img" aria-label="GPU ${state.selected} ${memory?'空闲显存，单位 GiB':'利用率，单位百分比'}趋势"><title>${memory?'空闲显存':'GPU 利用率'}</title>${marks}</svg>`;
}
function renderDetail(data){
  const gpu=(data.gpus||[]).find(g=>g.index===state.selected);
  if(!gpu)return;
  const exp=data.experiment||{};
  $('detailTitle').textContent=`GPU ${gpu.index} · 趋势与进程`;
  $('freeNow').textContent=gib(gpu.free_mib)+' GiB';$('utilNow').textContent=fmt(gpu.util_pct,0)+'%';
  const points=state.history.map(p=>({t:p.t,g:(p.gpus||[]).find(g=>g.index===gpu.index)}));
  $('historyCount').textContent=`${points.filter(p=>p.g).length} 个采样点`;
  chart($('memoryChart'),points.map(p=>({t:p.t,v:isNum(p.g?.free_mib)?p.g.free_mib/1024:null})),gpu.total_mib?gpu.total_mib/1024:24,true);
  chart($('utilChart'),points.map(p=>({t:p.t,v:p.g?.util_pct??null})),100,false);
  const ownPids=new Set((exp.workers||[]).map(w=>Number(w.pid)));
  const processes=(data.processes||[]).filter(p=>p.gpu_uuid===gpu.uuid).sort((a,b)=>(b.used_mib||0)-(a.used_mib||0));
  $('processNote').textContent=`${processes.length} 个计算进程${data.processes_stale?' · 暂用上次数据':''}`;
  $('processRows').replaceChildren(...(processes.length?processes.map(p=>node(`<tr><td>${p.pid}</td><td>${esc(p.name)}</td><td><span class="tag ${ownPids.has(p.pid)?'running':''}">${ownPids.has(p.pid)?'本实验 worker':'其他进程'}</span></td><td class="numeric">${gib(p.used_mib)} GiB</td></tr>`)):[node('<tr><td colspan="4" class="empty">未查询到计算进程</td></tr>')]));
}
function renderExperiment(data){
  const exp=data.experiment||{},streams=exp.streams||[],workers=exp.workers||[];
  $('experimentPanel').hidden=!Array.isArray(exp.streams);
  $('runPath').textContent=exp.run_dir||'等待实验目录';
  $('streamCount').textContent=`${exp.streams_complete||0} / ${exp.streams_planned||0} 条流完成`;
  $('workers').replaceChildren(...(workers.length?workers.map(w=>node(`<div class="worker"><strong>GPU ${esc(w.gpu)}</strong><span>PID ${esc(w.pid)}</span><span>${esc(w.stream||'正在加载模型')}</span>${w.chunk_episodes?'<span>每 '+esc(w.chunk_episodes)+' episode 接续</span>':''}</div>`)):[node('<p>当前没有存活的实验 worker。</p>')]));
  $('streamRows').replaceChildren(...(streams.length?streams.map(s=>{
    const active=workers.find(w=>w.stream===s.id);
    const label=s.error?'有报错':s.finished?'已完成':active?'GPU '+active.gpu+' 运行中':s.complete?'已保存 · 待接续':'等待运行';
    return node(`<tr><td>${esc(s.id)}</td><td>${esc(s.condition)}</td><td>${esc(s.method)}</td><td><div class="stream-progress"><div class="progress"><div style="width:${pct(s.planned?100*s.complete/s.planned:0)}%"></div></div><span>${esc(s.complete)} / ${esc(s.planned)}</span></div></td><td><span class="tag ${s.error?'error':active?'running':s.finished?'ready':''}">${label}</span></td></tr>`);
  }):[node('<tr><td colspan="5" class="empty">未发现已配置的实验流</td></tr>')]));
  $('footerInfo').textContent=`服务器本地采集 · SSH 隧道访问 · 只读监控${exp.recovery_oom_events?' · 续跑期间已记录 '+exp.recovery_oom_events+' 次资源 OOM':''}`;
}
function render(data){
  document.body.classList.remove('awaiting-data');
  renderProfiles(data);renderOverview(data);renderGPUs(data);renderDetail(data);renderExperiment(data);
  const warnings=[...(data.warnings||[])];
  const exp=data.experiment||{};
  if(exp.state==='read_error')warnings.unshift('实验进度读取失败：'+(exp.error||'请检查读取规则。'));
  if(exp.state==='failed')warnings.unshift('实验已停止。'+(exp.error||'请检查实验 error.json。'));
  else if(exp.state==='running'&&exp.supervisor_alive===false)warnings.unshift('状态文件写为运行中，但没有找到存活的调度器。请检查服务器进程。');
  if(data.gpu_stale&&data.gpus?.length)warnings.unshift('GPU 采集暂时失败，卡片保留上次有效读数。');
  $('notice').hidden=!warnings.length;
  $('notice').textContent=warnings.join(' · ');
}
function connection(ok,text){$('liveDot').className='live-dot '+(ok?'good':'bad');$('connectionText').textContent=text;}
async function refresh(){
  if(state.pending)return;
  state.pending=true;$('refresh').disabled=true;
  const requestedProfile=state.profile;
  let followup=false;
  const controller=new AbortController(),timeout=setTimeout(()=>controller.abort(),12000);
  try{
    const response=await fetch('/api/snapshot?since='+state.since+(requestedProfile?'&experiment='+encodeURIComponent(requestedProfile):''),{cache:'no-store',signal:controller.signal});
    if(requestedProfile!==state.profile)return;
    if(response.status===400&&requestedProfile){state.profile=null;state.revision=null;state.history=[];state.since=0;followup=true;return;}
    if(!response.ok)throw new Error('HTTP '+response.status);
    const data=await response.json();
    if(state.session&&data.session!==state.session){state.history=[];state.since=0;}
    const revision=data.experiment?.profile_revision||null;
    if(state.revision&&state.revision!==revision){state.history=[];state.since=0;followup=true;}
    state.revision=revision;
    state.session=data.session;state.snapshot=data;
    const seen=new Set(state.history.map(p=>p.t));
    for(const p of data.history||[])if(!seen.has(p.t)){state.history.push(p);seen.add(p.t);}
    state.history.sort((a,b)=>a.t-b.t);
    state.history=state.history.filter(p=>p.t>=Date.now()-3600*1000).slice(-1800);
    state.since=state.history[state.history.length-1]?.t||0;
    state.lastSuccess=Date.now();
    const age=data.collected_ms?Date.now()-data.collected_ms:null;
    const stale=data.gpu_stale||(age!==null&&age>Math.max(20000,3000*data.interval_s));
    connection(!stale,data.demo?'测试数据预览':data.collected_ms?(stale?'数据暂未更新':'实时连接'):'首次采集中');
    render(data);
  }catch(error){
    connection(false,state.lastSuccess?'连接中断':'尚未连接');$('notice').hidden=false;
    if(state.bridge){$('subtitle').textContent='等待服务器实时数据';$('notice').textContent=state.bridge.message;}
    else $('notice').textContent=`暂时无法连接监控服务。请保持 SSH 监控终端连接；恢复连接后页面会自动刷新。${state.lastSuccess?' 上次成功连接 '+clock(state.lastSuccess)+'。':''}`;
  }finally{clearTimeout(timeout);state.pending=false;$('refresh').disabled=false;if(followup)state.since=0;if(followup||(requestedProfile!==state.profile&&state.snapshot?.experiment?.profile_id!==state.profile))setTimeout(refresh,0);}
}
function renderProfiles(data){
  const profiles=data.profiles||[];
  const selected=data.experiment?.profile_id||profiles[0]?.id||'';
  const select=$('experimentSelect');
  const signature=JSON.stringify(profiles.map(p=>[p.id,p.name]));
  if(select.dataset.signature!==signature){
    select.replaceChildren(...profiles.map(p=>{const option=document.createElement('option');option.value=p.id;option.textContent=p.name;return option;}));
    if(!profiles.length){const option=document.createElement('option');option.textContent='尚未登记实验';select.append(option);}
    select.dataset.signature=signature;
  }
  select.value=selected;select.disabled=!profiles.length;
  // Initial selection is supplied by the server; remember it without discarding GPU history.
  state.profile=selected||null;
  if(state.newProfile&&profiles.some(p=>p.id===state.newProfile)){
    const target=state.newProfile;state.newProfile=null;
    setTimeout(()=>{select.value=target;select.dispatchEvent(new Event('change'));},0);
  }
}
async function checkSSH(){
  try{
    const response=await fetch('/api/connection',{cache:'no-store',signal:AbortSignal.timeout(4000)});
    if(response.status===404){$('sshPanel').hidden=true;return;}
    if(!response.ok)throw Error('HTTP '+response.status);
    const info=await response.json(),wasReady=state.bridge?.ready;
    state.bridge=info;$('sshPanel').hidden=false;
    $('sshTarget').textContent=info.target;
    $('sshHint').textContent=info.message;
    if(!info.ready&&!state.lastSuccess){connection(false,'尚未连接');$('subtitle').textContent='等待服务器实时数据';$('notice').hidden=false;$('notice').textContent=info.message;}
    $('connectServer').disabled=info.ready||state.connecting;
    $('connectServer').textContent=info.ready?'SSH 已连接':info.state==='waiting'?'重新打开 Terminal':'用 Terminal 连接 SSH';
    $('terminalCommand').textContent=info.command;
    if(info.ready&&!wasReady){
      refresh();
      if($('experimentAdmin').open)loadTemplates();
    }
  }catch{
    $('sshHint').textContent='本地连接服务暂时不可用，请重新打开“GPU监控.command”。';
    $('connectServer').disabled=true;
  }
}
async function connectSSH(){
  if(!state.bridge?.token||state.connecting)return;
  state.connecting=true;$('connectServer').disabled=true;
  $('sshHint').textContent='正在打开 Terminal…';
  try{
    const response=await fetch('/api/connect',{method:'POST',headers:{'X-Local-Token':state.bridge.token},signal:AbortSignal.timeout(16000)});
    const info=await response.json();
    if(!response.ok)throw Error(info.error||'Terminal 启动失败');
    state.bridge=info;$('sshHint').textContent=info.message;
  }catch(error){$('sshHint').textContent=error.message;}
  finally{state.connecting=false;$('connectServer').disabled=Boolean(state.bridge?.ready);}
}
async function experimentSettings(){
  const response=await fetch('/api/experiments',{cache:'no-store',signal:AbortSignal.timeout(5000)});
  const settings=await response.json();
  if(!response.ok)throw Error(settings.error||'请先连接 SSH。');
  return settings;
}
async function loadTemplates(){
  try{
    const settings=await experimentSettings(),select=$('experimentTemplate');
    const selected=select.value;
    state.templates=settings.experiments;
    select.replaceChildren(new Option('手动填写',''),...state.templates.map(item=>new Option(item.name,item.id)));
    if(state.templates.some(item=>item.id===selected))select.value=selected;
  }catch{
    // The form also supports entering a rule manually.
  }
}
function selectedTemplate(){
  return state.templates.find(item=>item.id===$('experimentTemplate').value);
}
function applyTemplate(){
  const template=selectedTemplate();
  if(!template)return;
  $('newExperimentAdapter').value=template.adapter;
  $('jsonMappingFields').hidden=template.adapter!=='json';
  $('newExperimentUnit').value=template.unit||(template.adapter==='json'?'step':'episode');
  for(const field of ['complete','planned','state']){
    $(field+'File').value=template.fields?.[field]?.file||'';
    $(field+'Key').value=template.fields?.[field]?.key||'';
  }
}
async function saveExperiment(event){
  event.preventDefault();
  const button=$('saveExperiment'),status=$('experimentFormStatus');
  button.disabled=true;status.textContent='正在保存…';
  try{
    const adapter=$('newExperimentAdapter').value;
    const item={name:$('newExperimentName').value.trim(),run_dir:$('newExperimentPath').value.trim(),adapter,unit:$('newExperimentUnit').value.trim()};
    if(adapter==='json'){
      const template=selectedTemplate();
      item.fields={};
      if(template?.fields?.updated_utc)item.fields.updated_utc=template.fields.updated_utc;
      for(const field of ['complete','planned','state']){
        const file=$(field+'File').value.trim(),key=$(field+'Key').value.trim();
        if(file&&key)item.fields[field]={file,key};
        else if(field!=='state')throw Error('请填写当前进度与总进度的文件和字段。');
      }
      item.state_map=template?.state_map||{training:'running',done:'passed',completed:'passed',error:'failed'};
    }
    const settings=await experimentSettings();
    const response=await fetch('/api/experiments',{method:'POST',headers:{'Content-Type':'application/json','X-Monitor-Token':settings.token},body:JSON.stringify(item),signal:AbortSignal.timeout(6000)});
    const result=await response.json();
    if(!response.ok)throw Error(result.error||'保存失败');
    status.textContent='已保存。采集到新实验后会自动选中。';
    state.newProfile=result.experiment.id;
    $('newExperimentName').value='';
    loadTemplates();
    refresh();
  }catch(error){status.textContent=error.message;}
  finally{button.disabled=false;}
}
function start(){
  $('addExperimentForm').addEventListener('submit',saveExperiment);
  $('experimentAdmin').addEventListener('toggle',event=>{
    if(event.target.open)loadTemplates();
  });
  $('experimentTemplate').addEventListener('change',applyTemplate);
  $('newExperimentAdapter').addEventListener('change',event=>{
    $('experimentTemplate').value='';
    $('jsonMappingFields').hidden=event.target.value!=='json';
    $('newExperimentUnit').value=event.target.value==='json'?'step':'episode';
  });
  $('connectServer').addEventListener('click',connectSSH);
  checkSSH();setInterval(checkSSH,3000);
  try{state.profile=localStorage.getItem('gpu-monitor-experiment')||null;}catch{}
  $('experimentSelect').addEventListener('change',event=>{
    state.profile=event.target.value;state.history=[];state.since=0;state.revision=null;
    try{localStorage.setItem('gpu-monitor-experiment',state.profile);}catch{}
    connection(false,'正在切换实验');
    refresh();
  });
  $('refresh').addEventListener('click',refresh);
  document.addEventListener('visibilitychange',()=>{if(!document.hidden)refresh();});
  let resizeTimer;window.addEventListener('resize',()=>{clearTimeout(resizeTimer);resizeTimer=setTimeout(()=>{if(state.snapshot)renderDetail(state.snapshot);},100);});
  refresh();setInterval(()=>{if(!document.hidden)refresh();},5000);
}
// Export pure formatting/rendering functions for offline fixture checks.
if(typeof module!=='undefined'&&module.exports)module.exports={fmt,gib,pct,esc,gpuTag,duration,state};
else start();
