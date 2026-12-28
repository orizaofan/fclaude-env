'use strict';
const $=q=>document.querySelector(q), modal=$('dialog');
const key=location.hash.slice(1);
history.replaceState(null,'','/');
const expired='管理页已失效，请按住 Shift 点击棱镜图标重新打开。';
let current, editing;
// Theme preference synced with Prism Console & Mirror when available.
const themeBtn=$('#theme-toggle');
function currentTheme(){
  const explicit=document.documentElement.dataset.theme;
  if(explicit==='light'||explicit==='dark')return explicit;
  return window.matchMedia?.('(prefers-color-scheme:dark)').matches?'dark':'light';
}
function applyTheme(mode){
  if(mode==='light'||mode==='dark')document.documentElement.dataset.theme=mode;
  const dark=currentTheme()==='dark';
  if(themeBtn){
    themeBtn.textContent=dark?'☀ 浅色':'☾ 深色';
    themeBtn.title=dark?'切换到浅色主题':'切换到深色主题';
  }
}
try{applyTheme(localStorage.getItem('fclaude_theme'));}catch{applyTheme();}
if(themeBtn)themeBtn.onclick=()=>{
  const next=currentTheme()==='dark'?'light':'dark';
  applyTheme(next);
  try{localStorage.setItem('fclaude_theme',next);}catch{}
};
function resetSecrets(){
  for(const btn of document.querySelectorAll('.toggle-secret')){
    const input=$('#'+btn.dataset.for);
    if(input){input.value='';input.type='password';}
    btn.textContent='显示';
  }
}
for(const btn of document.querySelectorAll('.toggle-secret')){
  btn.onclick=()=>{
    const input=$('#'+btn.dataset.for);
    if(!input)return;
    const show=input.type==='password';
    input.type=show?'text':'password';
    btn.textContent=show?'隐藏':'显示';
  };
}
const copyDetailBtn=$('#copy-detail');
if(copyDetailBtn)copyDetailBtn.onclick=async()=>{
  const text=$('#detail').textContent.trim();
  if(!text||!navigator.clipboard)return;
  try{
    await navigator.clipboard.writeText(text);
    const prev=copyDetailBtn.textContent;
    copyDetailBtn.textContent='已复制 ✓';
    copyDetailBtn.classList.add('copied');
    setTimeout(()=>{copyDetailBtn.textContent=prev;copyDetailBtn.classList.remove('copied');},1400);
  }catch{}
};
function setCopyable(show){
  if(copyDetailBtn)copyDetailBtn.hidden=!show;
}
function closeModal(){
  resetSecrets();setCopyable(false);
  if(modal.open)modal.close();
}
modal.addEventListener('click',e=>{
  if(e.target!==modal||$('#save').disabled)return;
  const rect=modal.getBoundingClientRect();
  if(e.clientX<rect.left||e.clientX>rect.right||e.clientY<rect.top||e.clientY>rect.bottom)closeModal();
});
document.addEventListener('keydown',e=>{
  if(e.isComposing||modal.open||e.ctrlKey||e.metaKey||e.altKey)return;
  if(e.key.toLowerCase()==='r'&&!e.target.closest('input,select,textarea')){
    e.preventDefault();refresh();
  }
});
async function api(op, data={}) {
  if(!key)throw Error(expired);
  const response=await fetch('/manage',{method:'POST',credentials:'omit',
    headers:{'Content-Type':'application/json','X-Prism-Manager':key},
    body:JSON.stringify({op,...data})}).catch(()=>{throw Error(expired);});
  const result=await response.json();
  if(!response.ok) throw Error(result.error||expired);
  return result;
}
function say(message){$('#msg').textContent=message;}
const operation=$('#operation');
operation.onchange=()=>{
  const action=operation.value;
  resetSecrets();
  $('#chain-fields').hidden=action!=='chain';
  $('#limits').hidden=!['plan','apply','trial'].includes(action);
  for(const el of document.querySelectorAll('#limits input'))el.disabled=$('#limits').hidden;
  $('#ops-note').textContent={
    overview:'沙箱出口和延迟为本次实测。主机翻译服务单独联网。',
    chain:'仅允许已固定的香港 SSH 目标。两段都不允许降级，保存前需关闭活动会话。',
    validate:'验证双跳顺序、代理入口与配置格式，保留原设置。',
    enable:'Mac 登录后每两分钟检查。连接、恢复或出口变化时通知。',
    disable:'仅暂停此服务器的后台采样和通知。',
    trial:'在无网络、无工作区挂载的临时容器中验证工具链和资源限制。',
    plan:'试跑通过后保存配额，现有容器保持原配置。',
    apply:'先试跑再更新当前容器的资源限制。有活动会话时拒绝更改。',
    build:'构建统一开发镜像并隔离试跑。保留当前容器，可能需要几分钟。',
    backup:'加密保存此机部署配置及组件到 Mac，保留已有快照。工作区和对话不在备份范围内。',
    verify:'在临时目录还原并对照线上文件、镜像、运行时和配额。',
    restore:'将最近快照中的部署文件恢复到原机。服务重启后生效，不重建容器。'
  }[action];
  $('#save').textContent=action==='overview'?'刷新':operation.selectedOptions[0].textContent;
};
function form(op,r={}) {
  setCopyable(false);
  editing={op,id:r.id||'',revision:current.revision,gateway:r.gateway||r.id==='legacy'};
  const pick=op==='import', remove=op==='remove', deploy=op==='deploy';
  const net=op==='network', health=op==='health';
  const fleet=op==='fleet', ops=op==='ops';
  $('#ops-field').hidden=!ops;
  operation.value='overview';
  operation.disabled=false;
  for(const opt of operation.options){
    opt.hidden=opt.disabled=(['chain','validate'].includes(opt.value)&&!r.transit);
  }
  operation.onchange();
  for(const el of document.querySelectorAll('#limits input'))el.value=el.defaultValue;
  $('#fleet-field').hidden=!fleet;
  $('#fleet-action').value='inspect';
  $('#fleet-action').disabled=false;
  $('#fleet-action option[value=runtime]').disabled=editing.gateway;
  $('#check-field').hidden=!health||editing.gateway;
  $('#check-mode').value='live';
  $('#check-mode').disabled=false;
  $('#runtime-field').hidden=!deploy||!!r.standard;
  $('#runtime').value='runc';
  $('#cancel').textContent='取消';
  $('h2').textContent={ops:'运行管理 · '+r.label,fleet:'版本与审计 · '+r.label,add:'添加服务器',edit:'编辑服务器',import:'从 SSH 导入',remove:'移除服务器',health:'健康检查 · '+r.label,deploy:r.standard?'重新验收':'部署标准版 Prism',network:'网络保护 · '+r.label}[op];
  $('#fields').hidden=remove||deploy||net||health||fleet||ops;
  $('#network').hidden=!net;
  $('#action').value='set';
  $('#url-field').hidden=false;
  $('#alias').hidden=pick;
  $('#fields label').htmlFor=pick?'available':'alias';
  $('#alias').value=r.alias||'';
  $('#available').hidden=!pick;
  $('#available').replaceChildren(...current.aliases.filter(a=>!current.servers.some(s=>s.alias.toLowerCase()===a.toLowerCase())).map(a=>new Option(a,a)));
  $('#name').value=r.label||'';
  $('#detail').textContent=health?'使用随机测试图和短句实测对话、截图识别和翻译，可能产生少量费用。已有会话保持不变。':
    deploy&&r.standard?'SSH 目标  '+r.alias+'\n保留当前容器与运行时。将复验登录、网络与已配置的模型、截图、翻译，可能产生少量费用。':
    net?'SSH 目标  '+r.alias+'\n此服务器的全部终端共用一个上游。支持 VLESS（TLS 或 REALITY）、SS-2022、HTTPS、HTTP 和 SOCKS5。凭据仅保存在目标宿主机。切换会中断现有代理连接。':
    deploy?'SSH 目标  '+r.alias+'\n\n适用于 Ubuntu 22.04 / 24.04 或 Debian 12 / 13，需 root 或免密 sudo。\n\n将安装 Docker、tmux、Claude Code 和 Prism，启用开机自启并自动验收。标准版不含内置 MITM 审计。首次部署默认断网，请到「网络保护」配置代理并预检。已有标准版仅复验，其他已有项目不会覆盖。':
    remove?'只从本机移除「'+r.label+'」，保留远端数据和已打开的会话。':
    pick&&!$('#available').options.length?'没有可导入的别名，请先在 SSH 配置中添加 Host。':'保存后检查连接和部署状态，不会自动安装服务。';
  $('#save').disabled=pick&&!$('#available').options.length;
  $('#save').textContent=health?'开始检查':net?'保存并预检':deploy?'确认并执行':remove?'确认移除':'保存';
  $('.danger').textContent='';
  modal.showModal();
  if(ops){$('form').requestSubmit();}
  if(fleet){
    $('#fleet-action').onchange();
    $('form').requestSubmit();
  }
}
$('#fleet-action').onchange=()=>{
  const action=$('#fleet-action').value;
  $('#fleet-help').textContent={
    inspect:'仅显示组件版本、权限状态和最近三条运维记录。',
    update:'备份后同步组件并校验。已运行的进程保持原状，新进程加载新版。',
    rollback:'恢复上次升级前的组件，保留工作区、凭据和正在运行的会话。',
    runtime:'固定版本并校验架构。必要时重载 Docker 配置，保留现有容器。',
    secure:'仅收紧已有凭据文件的组和其他用户权限，不修改文件内容。'
  }[action];
  $('#save').textContent=action==='inspect'?'刷新':'确认执行';
};
$('#check-mode').onchange=()=>{
  $('#detail').textContent=$('#check-mode').value==='live'?'随机测试图和短句可能产生模型及翻译费用。':'在独立临时容器中中断测试代理，约两分钟。需要已安装的运行时和 VLESS 或 SS-2022 代理。现有会话保持不变。';
  $('#save').textContent='开始检查';
};
$('#cancel').onclick=closeModal;
modal.onclose=()=>{resetSecrets();setCopyable(false);};
$('#action').onchange=()=>{
  const action=$('#action').value;
  resetSecrets();
  $('#url-field').hidden=action!=='set';
  $('#save').textContent={check:'开始预检',set:'保存并预检',clear:'确认清除并断网'}[action];
};
$('form').onsubmit=async e=>{
  e.preventDefault();
  const request=editing;
  const {op,id,revision}=request;
  $('#save').disabled=true;
  try{
    if(op==='ops'){
      const action=operation.value,params={};
      if(['restore','apply','chain'].includes(action)&&!confirm($('#ops-note').textContent+' 确认继续？'))return;
      if(action==='chain'){
        params.entry=$('#entry').value.trim();params.exit=$('#exit').value.trim();resetSecrets();
      }
      if(!$('#limits').hidden)params.values=['#cpus','#memory','#pids'].map(q=>$(q).valueAsNumber);
      operation.disabled=true;
      $('.danger').textContent='';
      $('#detail').textContent='正在处理…';
      try{
        const result=await api('ops',{id,revision,action,params});
        if(request!==editing)return;
        $('#detail').textContent=result.items.join('\n');
        setCopyable(Boolean(result.items.length));
        $('#cancel').textContent='关闭';
      }catch(error){
        if(request===editing)$('#detail').textContent='';
        throw error;
      }finally{
        if(request===editing){operation.disabled=false;operation.value='overview';operation.onchange();}
      }
      return;
    }
    if(op==='fleet'){
      const selector=$('#fleet-action');
      selector.disabled=true;
      $('#detail').textContent='正在核验…';
      $('.danger').textContent='';
      try{
        const result=await api('fleet',{id,revision,action:selector.value});
        if(request!==editing)return;
        $('#detail').textContent=result.items.join('\n');
        setCopyable(Boolean(result.items.length));
        $('#cancel').textContent='关闭';
      }catch(err){
        if(request===editing)$('#detail').textContent='';
        throw err;
      }finally{
        if(request===editing){selector.disabled=false;selector.value='inspect';selector.onchange();}
      }
      return;
    }
    if(op==='health'){
      $('#check-mode').disabled=true;
      $('#detail').textContent='正在检查，请稍候…';
      $('#save').textContent='检查中…';
      const result=await api('health',{id,revision,mode:request.gateway?'gateway':$('#check-mode').value});
      if(request!==editing)return;
      $('#detail').textContent=result.items.join('\n');
      setCopyable(Boolean(result.items.length));
      $('#cancel').textContent='关闭';
      $('#save').textContent='重新检查';
      return;
    }
    if(op==='network'){
      const action=$('#action').value, value=$('#proxy').value;
      resetSecrets();
      $('#save').textContent='预检中…';
      const result=await api('network',{id,revision,action,value});
      modal.close();await refresh();say(result.message);return;
    }
    if(op==='deploy')await api('deploy',{id,revision,runtime:$('#runtime').value});
    else await api(op==='import'?'add':op,{id,revision,alias:op==='import'?$('#available').value:$('#alias').value.trim(),name:$('#name').value.trim()});
    modal.close();await refresh();
  }catch(e){if(request===editing){$('.danger').textContent=e.message;if(op==='health')$('#check-mode').onchange();}}
  finally{if(request===editing){$('#check-mode').disabled=false;$('#save').disabled=false;if(op==='network')$('#action').onchange();}}
};
async function monitor(a,id,job){
  const line=a.querySelector('.job');
  while(a.isConnected && job){
    line.classList.toggle('active',!!job.active);
    line.classList.toggle('ok',job.ok);
    line.classList.toggle('danger',!job.active&&!job.ok);
    line.textContent=(job.active?'':'上次执行 · ')+job.text;
    if(!job.active)return;
    a.querySelector('.probe').textContent='部署中 · 可关闭此页';
    for(const button of a.querySelectorAll('button'))button.disabled=true;
    await new Promise(resolve=>setTimeout(resolve,1500));
    if(!a.isConnected)return;
    try{
      job=await api('deployment',{id});
      if(!job?.active && a.isConnected)return refresh();
    }catch(e){line.textContent=e.message;return;}
  }
}
async function refresh(){
  try{
    const state=await api('list');
    current=state;
    say('');
    $('#rows').replaceChildren();
    if(!state.servers.length){
      const empty=document.createElement('p');empty.className='empty';empty.textContent='尚未添加服务器。使用 SSH 别名开始连接。';$('#rows').append(empty);
    }
    for(const r of state.servers){
      const a=$('#item').content.firstElementChild.cloneNode(true);
      const q=s=>a.querySelector(s), pinned=r.id===state.default;
      q('strong').textContent=r.label;
      q('b').textContent=pinned?'★ 默认':'';
      q('p').textContent=r.alias;
      q('.star').textContent=pinned?'取消默认':'设为默认';
      q('.star').onclick=async()=>{try{await api('default',{id:pinned?'':r.id,revision:state.revision});await refresh();}catch(e){say(e.message);}};
      q('.edit').onclick=()=>form('edit',r);
      q('.remove').onclick=()=>form('remove',r);
      q('.connect').onclick=async e=>{
        const button=e.currentTarget;
        button.disabled=true;button.textContent='连接中…';
        try{await api('connect',{id:r.id});say(r.label+' · 已请求打开控制台');}
        catch(e){say(e.message);}
        finally{button.disabled=false;button.textContent='连接';}
      };
      $('#rows').append(a);
      const job=state.jobs?.[r.id];
      monitor(a,r.id,job);
      if(job?.active)continue;
      const el=q('.probe');
      const retry=message=>{
        const button=document.createElement('button');
        button.type='button';button.textContent='重试检测';
        button.onclick=probe;
        el.replaceChildren(message+'  ',button);
      };
      async function probe(){
        el.classList.remove('ok');
        el.classList.add('checking');
        el.textContent='正在检测…';
        try{
          const v=await api('probe',{id:r.id});
          el.classList.remove('checking');
          if(!v.online)return retry('○ 未连接 · '+v.status);
          r.gateway=!!v.gateway||r.id==='legacy';
          q('.fleet').hidden=v.installable||!(v.standard||r.gateway);
          q('.deploy').hidden=true;
          q('.network').hidden=true;
          if(r.gateway)q('.job').hidden=true;
          q('.ops').hidden=q('.fleet').hidden;
          q('.ops').onclick=()=>form('ops',r);
          q('.fleet').onclick=()=>form('fleet',r);
          q('.health').hidden=!v.health;
          q('.health').onclick=()=>form('health',r);
          if(!r.gateway && (v.installable || v.standard || job)){
            r.standard=!!v.standard;
            q('.deploy').hidden=false;
            q('.deploy').textContent=v.standard?'重新验收':'一键部署';
            q('.deploy').onclick=()=>form('deploy',r);
          }
          if(v.installable)q('.connect').disabled=true;
          if(!r.transit && !r.gateway && v.standard && v.network){
            q('.network').hidden=false;
            q('.network').onclick=()=>form('network',r);
          }
          el.classList.toggle('ok',v.ready);
          el.textContent=(v.online?'● 在线 · '+v.ms+' ms · '+(v.count??'–')+' 个会话':'○ 未连接')+' · '+v.status+(v.environment?'\n'+v.environment:'');
        }catch(e){el.classList.remove('checking');retry(e.message);}
      }
      probe();
    }
    $('#add').disabled=$('#import').disabled=false;
  }catch(e){say(e.message);}
}
$('#refresh').onclick=refresh;
$('#add').disabled=$('#import').disabled=true;
$('#add').onclick=()=>form('add');
$('#import').onclick=()=>form('import');
refresh();
