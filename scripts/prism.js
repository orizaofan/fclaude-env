'use strict';
// Immutable per page. Changing sessions unloads the old PTY, SSE and drafts.
window.Prism = (() => {
  const key = new URLSearchParams(location.search).get('session') ?? 'main';
  const scope = url => key === 'main' ? url :
    url + (url.includes('?') ? '&' : '?') + 'session=' + encodeURIComponent(key);
  // Keep the console, transcript and other tabs on the same local preference.
  const themeKey = 'fclaude_theme';
  const toggle = document.getElementById('btn-theme');
  function setTheme(value) {
    const light = value === 'light';
    document.documentElement.dataset.theme = light ? 'light' : 'dark';
    toggle.textContent = light ? '☾ 深色' : '☀ 浅色';
    toggle.title = light ? '切换到深色主题' : '切换到浅色主题';
    toggle.setAttribute('aria-label', toggle.title);
    window.dispatchEvent(new Event('prism-theme'));
  }
  function restoreTheme() {
    try { setTheme(localStorage.getItem(themeKey)); }
    catch { setTheme('dark'); }
  }
  restoreTheme();
  toggle.onclick = () => {
    const value = document.documentElement.dataset.theme === 'light' ? 'dark' : 'light';
    setTheme(value);
    try { localStorage.setItem(themeKey, value); } catch { /* keep this page usable */ }
  };
  window.addEventListener('storage', event => {
    if (event.key === themeKey || event.key === null) restoreTheme();
  });
  window.addEventListener('pageshow', event => { if (event.persisted) restoreTheme(); });

  const area = document.getElementById('prompt') || document.getElementById('input-text');
  const select = document.getElementById('sessions');
  const progress = document.getElementById('stream-text');
  let pending = 0, uploadQueue = Promise.resolve();
  for (const link of document.querySelectorAll('a[href="/"],a[href="/console"]')) {
    link.href = scope(link.getAttribute('href'));
  }
  async function request(url, body) {
    const response = await fetch(scope(url), body ? {method:'POST',
      headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)} : undefined);
    if (!response.ok) throw Error(response.status === 401 ? '请从棱镜启动器重新打开' :
      (await response.json()).error || '请求失败');
    return response.json();
  }
  const go = id => location.assign(location.pathname + '?session=' + encodeURIComponent(id));
  const labels = {running:'运行中', busy:'处理中', closed:'已关闭', unknown:'状态未知'};
  let current, signature = '', updating = false, loading = false;
  let readAt;
  function renderSessions(items) {
    activity(items);
    rows=items;
    if(picker.open) draw();
    const previous = current;
    current = items.find(s => s.id === key);
    if(current?.last && document.hasFocus() && readAt!==current.last && !picker.open) {
      readAt=current.last;
      request('/api/sessions',{op:'read'}).catch(()=>{readAt=null;});
    }
    if (previous && !current) {
      sessionStorage.removeItem(draftKey);
      // Drop stale rendered history if another viewer deleted the session.
      location.replace(location.pathname);
      return;
    }
    const next = JSON.stringify(items);
    if (signature === next) return;
    signature = next;
    const choices = items.map(s => new Option(
      (s.pinned?'★ ':'') + s.name + (s.unread?' · '+s.unread+' 未读':'') + ' · ' + (s.attention?'等待授权':s.failed?'翻译失败':labels[s.status] || labels.unknown) + (s.protected ? ' 🔒' : ''), s.id, false, key === s.id
    ));
    if (!current) {
      choices.unshift(new Option('会话已删除', key, true, true));
      window.dispatchEvent(new Event('prism-closed'));
    }
    const actions = document.createElement('optgroup');
    actions.label = current?.protected ? '主会话受保护' : '会话管理';
    const action = (text, value, disabled=false) => {
      const option = new Option(text, value);
      option.disabled = disabled;
      actions.append(option);
    };
    action('＋ 新建会话…', 'new', !current);
    if (current) {
      action('重命名…', 'rename');
      if (!current.protected) {
        if (current.status === 'closed') action('恢复会话', 'restore');
        else action('关闭会话…', 'close', current.status !== 'running');
        action('删除会话…', 'delete', current.status !== 'closed');
      }
    }
    select.replaceChildren(...choices, actions);
    select.title = current ? current.name + ' · ' + labels[current.status] +
      (current.protected ? ' · 主会话受保护' : ' · 关闭后可恢复或删除') : '请选择其他会话';
    select.disabled = false;
  }
  async function refresh() {
    if (updating || loading || (document.hidden && !notify)) return;
    loading = true;
    try {
      // Read the index independently so a tab whose session was deleted can switch away.
      const response = await fetch('/api/sessions');
      if (!response.ok) throw Error();
      const {items} = await response.json();
      if (!updating) renderSessions(items);
    } catch {
      if (!signature) select.options[0].text = '会话不可用';
    } finally { loading = false; }
  }
  select.onchange = async () => {
    const op = select.value, target = current;
    select.value = key;
    if (op === key || pending || updating) return;
    if (locked) return alert('正在投递，请稍候');
    if (area.value && area.value!==draftData.text) changed();
    if (!['new','rename','close','restore','delete'].includes(op)) return go(op);
    if (!target || (target.protected && !['new','rename'].includes(op))) return;
    updating = select.disabled = true;
    try {
      if (op === 'new' || op === 'rename') {
        const name = prompt(op === 'new' ? '新会话名称' : '修改会话名称', op === 'new' ? '' : target.name);
        if (!name?.trim()) return;
        const result = await request('/api/sessions', {op, name});
        if (op === 'new') go(result.id);
      } else if (op === 'close') {
        if (!confirm('关闭「' + target.name + '」？所有窗口将断开，已保存的对话和译文会保留。')) return;
        await request('/api/sessions', {op});
        window.dispatchEvent(new Event('prism-closed'));
      } else if (op === 'restore') {
        await request('/api/sessions', {op});
        window.dispatchEvent(new Event('prism-restored'));
      } else {
        if (!confirm('永久删除「' + target.name + '」的对话、译文和输入历史？此操作无法撤销。')) return;
        const ticket = await request('/api/sessions', {op:'prepare_delete'});
        if (ticket.name !== target.name) throw Error('名称已更改，请刷新后重试');
        const name = prompt('再次确认删除，请完整输入会话名「' + target.name + '」');
        if (name === null) return;
        if (name !== target.name) throw Error('名称不符，未删除');
        await request('/api/sessions', {op, name, challenge:ticket.challenge});
        sessionStorage.removeItem(draftKey);
        location.replace(location.pathname);
      }
    } catch (e) { alert(e.message); }
    finally {
      updating = select.disabled = false;
      select.blur();
      refresh();
    }
  };
  window.addEventListener('focus', refresh);
  document.addEventListener('visibilitychange', refresh);
  setInterval(() => { if (document.activeElement !== select) refresh(); }, 4000);
  async function fileToPngBase64(file) {
    if (file.type === 'image/png') {
      return new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(reader.result.split(',')[1]);
        reader.onerror = () => reject(Error('读取截图失败'));
        reader.readAsDataURL(file);
      });
    }
    const bitmap = await new Promise((resolve, reject) => {
      const url = URL.createObjectURL(file);
      const img = new Image();
      img.onload = () => { URL.revokeObjectURL(url); resolve(img); };
      img.onerror = () => { URL.revokeObjectURL(url); reject(Error('无法解析图片格式')); };
      img.src = url;
    });
    const canvas = document.createElement('canvas');
    canvas.width = bitmap.naturalWidth || bitmap.width;
    canvas.height = bitmap.naturalHeight || bitmap.height;
    canvas.getContext('2d').drawImage(bitmap, 0, 0);
    return canvas.toDataURL('image/png').split(',')[1];
  }
  const imageCount = () => (area.value.match(/\[截图:[a-f0-9]{16}\]/g)||[]).length;
  function stageImages(files, target) {
    if (locked) return alert('正在投递，请稍候');
    const valid=files.filter(file=>file.size<=8*1024*1024);
    const slots=Math.max(0,4-imageCount()-pending);
    const batch=valid.slice(0,slots);
    const notices=[];
    if (valid.length<files.length) notices.push('截图不能超过 8 MiB，已跳过 '+(files.length-valid.length)+' 张');
    if (valid.length>slots) notices.push('每条最多四张截图，已跳过 '+(valid.length-slots)+' 张');
    if (notices.length) alert(notices.join('\n'));
    if (!batch.length) return;
    // Advance only this drop's insertion range. Preserve edits made during an upload.
    let expected=area.value, start=target.selectionStart??expected.length, end=target.selectionEnd??start;
    pending+=batch.length;
    target.focus();
    uploadState();
    uploadQueue=uploadQueue.then(async()=>{
      for (const file of batch) {
        try {
          const png = await fileToPngBase64(file);
          const {marker} = await request('/api/image', {png});
          if (imageCount()>=4) throw Error('每条最多四张截图');
          if (typeof URL.createObjectURL==='function')
            images.set(marker,{url:URL.createObjectURL(file),name:file.name||'image.png',size:file.size,expiry:Date.now()+900000});
          if (area.value!==expected) start=end=area.value.length;
          area.setRangeText(marker + ' ', start, end, 'end');
          expected=area.value;
          start=end=area.selectionEnd;
          area.dispatchEvent(new Event('input',{bubbles:true}));
        } catch (err) { alert(err.message); }
        finally { pending--;uploadState(); }
      }
    });
  }
  document.addEventListener('paste', async e => {
    const file = Array.from(e.clipboardData?.files || []).find(f => f.type === 'image/png' || /^image\/(jpeg|webp)$/.test(f.type));
    if (!file || (e.target !== area && !(e.target===editor && !confirming) && !document.getElementById('terminal')?.contains(e.target))) return;
    e.preventDefault();
    e.stopImmediatePropagation();
    stageImages([file], e.target===editor?editor:area);
  }, true);
  // Drag-and-drop image staging on composer and fullscreen editor.
  let dragDepth = 0;
  function dropZoneFor(el) {
    if (sheet.open && !confirming && sheet.contains(el)) return sheet;
    const composer = area.closest('form, footer');
    if (composer && composer.contains(el)) return composer;
    return null;
  }
  function clearDropHighlight() {
    dragDepth = 0;
    document.querySelectorAll('.prism-drop-active').forEach(n => n.classList.remove('prism-drop-active'));
  }
  document.addEventListener('dragenter', e => {
    const zone = dropZoneFor(e.target);
    if (!zone || !Array.from(e.dataTransfer?.types || []).includes('Files')) return;
    e.preventDefault();
    dragDepth++;
    zone.classList.add('prism-drop-active');
  });
  document.addEventListener('dragover', e => {
    const zone = dropZoneFor(e.target);
    if (!zone || !Array.from(e.dataTransfer?.types || []).includes('Files')) return;
    e.preventDefault();
    if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy';
  });
  document.addEventListener('dragleave', e => {
    const zone = dropZoneFor(e.target);
    if (!zone) return;
    dragDepth = Math.max(0, dragDepth - 1);
    if (!dragDepth) zone.classList.remove('prism-drop-active');
  });
  document.addEventListener('drop', e => {
    const zone = dropZoneFor(e.target);
    clearDropHighlight();
    if (!zone) return;
    const files = Array.from(e.dataTransfer?.files || []).filter(f => /^image\/(png|jpeg|webp)$/.test(f.type));
    if (!files.length) return;
    e.preventDefault();
    e.stopPropagation();
    const target = (zone === sheet && !confirming) ? editor : area;
    stageImages(files, target);
  });
  // Same tab and same conversation share drafts. Do not persist images or credentials.
  const draftKey = 'prism.composer.' + key;
  const review = document.querySelector('#review,#preview-text');
  const chips = document.createElement('div');
  chips.className='prism-files';
  chips.setAttribute('role','status');
  function uploadState() {
    attachments();
    syncAction();
    window.dispatchEvent(new Event('prism-upload'));
  }
  area.parentElement.before(chips);
  const images = new Map();
  let draftData = {}, locked = false, stateLanguage='', checking=false;
  try { draftData = JSON.parse(sessionStorage.getItem(draftKey)||'{}') || {}; } catch {}
  function save() {
    try {
      if (!area.value) sessionStorage.removeItem(draftKey);
      else sessionStorage.setItem(draftKey, JSON.stringify(draftData));
    } catch { chips.title='草稿保存失败，请保留当前页面'; }
  }
  const metadata=new Map();
  let lastMarkers='';
  async function inspect(markers) {
    if(!markers)return;
    try{
      const {items}=await request('/api/image-info',{markers});
      if(markers!==lastMarkers || !Array.isArray(items))return;
      const ids=markers.match(/\[截图:[a-f0-9]{16}\]/g);
      items.forEach((v,i)=>metadata.set(ids[i],{...v,expiry:Date.now()+1000*(v.seconds||0)}));
      attachments();
    }catch{}
  }
  function attachments() {
    const matches=[...area.value.matchAll(/\[截图:([a-f0-9]{16})\]/g)];
    const markers=matches.map(m=>m[0]).join('');
    if(markers!==lastMarkers){
      for(const marker of metadata.keys())if(!markers.includes(marker))metadata.delete(marker);
      inspect(lastMarkers=markers);
    }
    chips.replaceChildren();
    if(pending) {
      const progress=document.createElement('span');
      progress.textContent='正在暂存 '+pending+' 张截图 · 完成前不会发送';
      chips.append(progress);
    }
    for(const [i,m] of matches.entries()) {
      const img=images.get(m[0]), btn=document.createElement('button');
      btn.type='button';
      const meta=metadata.get(m[0]), expiry=meta?.expiry??img?.expiry;
      const remaining=expiry?Math.ceil((expiry-Date.now())/60000):null;
      const details=(meta?.width?meta.width+'×'+meta.height+' · '+Math.ceil(meta.bytes/1024)+' KiB · ':'')+
        (remaining===null?'待核验':remaining>0?'剩余 '+remaining+' 分钟':'已过期');
      btn.textContent='截图 '+(i+1)+' · '+details+' ×';
      btn.title='点击移除截图 '+(i+1);
      const view=document.createElement('button');
      if(img) {
        const thumb=new Image();
        thumb.src=img.url; thumb.alt='';
        view.type='button';view.textContent='预览';view.prepend(thumb);
        view.onclick=()=>{
          zoom.querySelector('strong').textContent='截图 '+(i+1)+' · '+details;
          zoom.querySelector('img').src=img.url;zoom.showModal();
        };
        btn.title=img.name+' · '+Math.ceil(img.size/1024)+' KiB · 点击移除';
      }
      btn.onclick=()=>{
        area.setRangeText('',m.index,m.index+m[0].length,'end');
        area.dispatchEvent(new Event('input',{bubbles:true}));(sheet.open?editor:area).focus();
      };
      chips.append(btn);
      if(img)chips.append(view);
      if(i>0) {
        const move=document.createElement('button');
        move.type='button';move.title='将截图 '+(i+1)+' 前移';move.textContent='←';
        move.onclick=()=>{
          const tokens=matches.map(m=>m[0]);
          [tokens[i-1],tokens[i]]=[tokens[i],tokens[i-1]];
          area.value=area.value.replace(/\[截图:[a-f0-9]{16}\]/g,()=>tokens.shift());
          area.dispatchEvent(new Event('input',{bubbles:true}));
        };
        chips.append(move);
      }
    }
    for(const [marker,img] of images) if(!area.value.includes(marker)){
      URL.revokeObjectURL(img.url); images.delete(marker);
    }
  }
  function changed(){
    if(sheet.open && confirming)closeSheet();
    else if(sheet.open && editor.value!==area.value){
      editor.value=area.value;
      editor.setSelectionRange(area.selectionStart,area.selectionEnd);
      editor.focus();syncAction();
    }
    draftData={text:area.value};
    save(); attachments();
  }
  area.addEventListener('input',changed);
  review.addEventListener('input',()=>{
    draftData={text:area.value,translated:review.value,language:stateLanguage};
    save();
  });
  function reviewed(language) {
    stateLanguage=language;
    review.dispatchEvent(new Event('input'));
    expand(true);
  }
  function resume(language,show) {
    if(checking || !language) return;
    checking=true;
    const saved=draftData;
    if(!area.value && saved.text) {
      area.value=saved.text;
      area.dispatchEvent(new Event('input',{bubbles:true}));
      draftData=saved;
      if(saved.language===language && typeof saved.translated==='string'){
        stateLanguage=language;
        review.value=saved.translated;
        show();
        expand(true);
      } else if(saved.language && saved.language!==language) changed();
      save();
    }
  }
  // A retry of an unchanged composer draft uses its original receipt.
  async function deliver(body,post,standalone=false) {
    if (pending || locked) throw Error('正在处理前一条操作');
    locked=true;
    const signature=JSON.stringify(body);
    const fresh=()=>Array.from(crypto.getRandomValues(new Uint8Array(16)),v=>v.toString(16).padStart(2,'0')).join('');
    const id=(!standalone && draftData.signature===signature && draftData.id)||fresh();
    if(!standalone) {
      draftData={...draftData,text:area.value,id,signature};
      save();
    }
    try {return await post({...body,request_id:id});}
    finally {locked=false;}
  }

  function bindBackdropClose(dlg, onClose) {
    dlg.addEventListener('click', e => {
      if (e.target !== dlg) return;
      const rect = dlg.getBoundingClientRect();
      const inside = e.clientX >= rect.left && e.clientX <= rect.right &&
                     e.clientY >= rect.top && e.clientY <= rect.bottom;
      if (!inside) (onClose ? onClose() : dlg.close());
    });
  }
  const picker=document.createElement('dialog');
  picker.className='prism-picker';
  picker.innerHTML='<div><strong>会话列表</strong><button type="button" class="prism-close-btn">关闭 · Esc</button></div>'+
    '<input type="search" aria-label="搜索会话" placeholder="搜索会话名称或状态 · ↑ ↓ 选择，Enter 进入">'+
    '<section></section><div><button type="button" class="primary">＋ 新建会话</button><small>⌘/Ctrl+Shift+K 随时打开</small></div>';
  document.body.append(picker);
  bindBackdropClose(picker);
  const search=picker.querySelector('input'), list=picker.querySelector('section');
  let rows=[], pos=0;
  const open=document.createElement('button');
  open.type='button'; open.className='prism-switch'; open.textContent='☰';
  open.title='会话列表 · Ctrl / ⌘ + Shift + K';open.setAttribute('aria-label','打开会话列表');
  select.before(open);
  function sessionDotClass(s) {
    if (s.attention) return 'warn pulse';
    if (s.failed) return 'err';
    if (s.status === 'running') return 'ok';
    if (s.status === 'busy') return 'warn pulse';
    return 'muted';
  }
  function draw(){
    const q = search.value.trim().toLowerCase();
    const filtered=rows.filter(s=>{
      if (!q) return true;
      const statusText = (s.attention?'等待授权':s.failed?'翻译失败':labels[s.status]||'') + (s.unread?' 未读':'') + (s.pinned?' 置顶':'');
      return s.name.toLowerCase().includes(q) || statusText.toLowerCase().includes(q);
    }).sort((a,b)=>Number(!!b.pinned)-Number(!!a.pinned)||(b.last||0)-(a.last||0));
    pos=Math.max(0,Math.min(pos,filtered.length-1));
    list.replaceChildren();
    filtered.forEach((s,i)=>{
      const item=document.createElement('div'),btn=document.createElement('button'),pin=document.createElement('button');
      item.classList.toggle('active',pos===i);
      item.classList.toggle('is-current',s.id===key);
      const stamp=s.last ? new Date(1000*s.last).toLocaleString([], {month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit'}) : '暂无消息';
      const dot=document.createElement('span');
      dot.className='prism-dot '+sessionDotClass(s);
      dot.setAttribute('aria-hidden','true');
      btn.textContent=(s.id===key?'● ':'')+s.name+(s.protected?' 🔒':'');
      btn.prepend(dot);
      const sub=document.createElement('small');
      sub.textContent=(s.attention?'等待授权':s.failed?'翻译失败':labels[s.status])+' · '+stamp+(s.unread?' · '+s.unread+' 未读':'');
      btn.append(sub);
      btn.onclick=()=>{ picker.close(); select.value=s.id; select.onchange(); };
      item.onmouseenter=()=>{
        if (pos === i) return;
        list.children[pos]?.classList.remove('active');
        pos = i;
        item.classList.add('active');
      };
      pin.textContent=s.pinned?'★':'☆';pin.title=s.pinned?'取消置顶':'置顶';
      pin.className='prism-pin'+(s.pinned?' pinned':'');
      pin.onclick=async()=>{
        try {
          const response=await fetch('/api/sessions?session='+encodeURIComponent(s.id),{
            method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({op:'pin',pinned:!s.pinned})});
          if(!response.ok)throw Error();
          s.pinned=!s.pinned;draw();refresh();
        } catch {alert('置顶失败，请刷新后重试');}
      };
      item.append(btn,pin);list.append(item);
    });
    if (!filtered.length) {
      const empty = document.createElement('p');
      empty.className = 'prism-empty';
      empty.textContent = '没有匹配的会话';
      list.append(empty);
    }
    list.children[pos]?.scrollIntoView({block:'nearest'});
  }
  open.onclick=()=>{picker.showModal();pos=0;search.value='';draw();search.focus();refresh();};
  picker.querySelector('button').onclick=()=>picker.close();
  picker.lastElementChild.querySelector('button').onclick=()=>{picker.close();select.value='new';select.onchange();};
  search.oninput=()=>{pos=0;draw();};
  search.onkeydown=e=>{
    if (e.isComposing) return;
    if(e.key==='Enter'){e.preventDefault();if(!e.repeat)list.children[pos]?.querySelector('button')?.click();}
    if(['ArrowUp','ArrowDown'].includes(e.key)){e.preventDefault();pos+=e.key==='ArrowDown'?1:-1;draw();}
  };
  const byId=id=>document.getElementById(id);
  const styles=document.createElement('style');
  styles.textContent=`
    @keyframes prism-pop {
      from { opacity:0; transform:translateY(8px) scale(.985); }
      to { opacity:1; transform:translateY(0) scale(1); }
    }
    @keyframes prism-toast-in {
      from { opacity:0; transform:translate(-50%, 10px); }
      to { opacity:1; transform:translate(-50%, 0); }
    }
    @keyframes prism-dot-pulse {
      0%, 100% { opacity:1; transform:scale(1); }
      50% { opacity:.45; transform:scale(.85); }
    }
    dialog.prism-modal, dialog.prism-picker {
      box-sizing:border-box; margin:auto; padding:18px; max-width:96vw;
      width:min(560px,95vw); max-height:94dvh;
      background:var(--panel,var(--surface,var(--bg))); color:inherit;
      border-radius:14px; border:1px solid var(--edge,var(--border,var(--muted,#778397)));
      box-shadow:0 20px 64px rgba(0,0,0,.38), 0 0 0 1px rgba(255,255,255,.04) inset;
    }
    dialog.prism-picker { width:min(460px,94vw); }
    dialog.prism-modal[open], dialog.prism-picker[open] {
      animation:prism-pop .16s cubic-bezier(.2,.8,.2,1);
    }
    dialog.prism-modal::backdrop, dialog.prism-picker::backdrop {
      background:rgba(6,13,24,.58); backdrop-filter:blur(4px); -webkit-backdrop-filter:blur(4px);
    }
    .prism-modal .bar {display:flex;gap:8px;align-items:center;flex-wrap:wrap}
    .prism-modal strong {margin-right:auto}
    .prism-modal :is(textarea,input,pre), .prism-picker input {
      background:var(--bg); color:inherit;
      border:1px solid var(--input-edge,var(--border,#8895ab60)); padding:10px 12px;
      font:14px/1.6 ui-monospace,monospace; border-radius:8px; box-sizing:border-box;
      width:100%; white-space:pre-wrap; overflow-wrap:anywhere;
      transition:border-color .15s ease, box-shadow .15s ease;
    }
    .prism-modal :is(textarea,input):focus, .prism-picker input:focus {
      outline:none; border-color:var(--accent);
      box-shadow:0 0 0 3px color-mix(in srgb, var(--accent) 18%, transparent);
    }
    dialog.prism-sheet[open] {display:flex;flex-direction:column;gap:12px;width:96vw;height:94dvh}
    .prism-sheet .fields {display:grid;gap:12px;flex:1;min-height:0;grid-auto-columns:minmax(0,1fr);grid-auto-flow:column}
    .prism-sheet :is(textarea,pre) {overflow:auto;margin:0;min-height:0;height:100%;max-height:none;resize:none;font-size:15px}
    .prism-files {
      display:flex; flex-wrap:wrap; align-items:center; gap:6px;
      max-height:20dvh; min-width:0; overflow:auto; padding:2px 0;
    }
    .prism-files:empty { display:none; }
    .prism-files > span {
      color:var(--accent); font-size:12.5px; display:inline-flex; align-items:center; gap:6px;
      padding:4px 10px; border-radius:999px;
      background:color-mix(in srgb, var(--accent) 12%, transparent);
    }
    .prism-files button {
      display:inline-flex; align-items:center; gap:6px; margin-bottom:4px;
      font-size:12px; padding:4px 9px; border-radius:8px;
      transition:background .14s ease, border-color .14s ease, transform .08s ease;
    }
    .prism-files button:active { transform:scale(.97); }
    .prism-files img {height:28px;width:42px;object-fit:cover;border-radius:4px;border:1px solid var(--edge,var(--border))}
    .prism-sheet .prism-files {flex-shrink:0}
    .prism-drop-active {
      outline:2px dashed var(--accent) !important; outline-offset:-3px;
      background:color-mix(in srgb, var(--accent) 8%, var(--panel, var(--surface, var(--bg)))) !important;
      transition:background .15s ease, outline-color .15s ease;
    }
    .prism-picker section div {
      padding:4px 6px; border-radius:8px; transition:background .12s ease;
    }
    .prism-picker section div.active {
      background:color-mix(in srgb,var(--accent) 14%,transparent);
    }
    .prism-picker section button {
      border:0; background:transparent; font-size:14px; text-align:left;
      display:flex; flex-wrap:wrap; align-items:center; gap:6px;
    }
    .prism-picker section button:hover { background:transparent; border-color:transparent; }
    .prism-picker section button:first-child { flex:1; white-space:normal; overflow-wrap:anywhere; padding:6px 4px; }
    .prism-picker section button.prism-pin {
      font-size:18px; color:var(--muted); padding:6px 8px; border-radius:6px;
      transition:color .14s ease, transform .12s ease, background .14s ease;
    }
    .prism-picker section button.prism-pin.pinned { color:var(--accent); }
    .prism-picker section button.prism-pin:hover { background:color-mix(in srgb,var(--accent) 12%,transparent); transform:scale(1.1); }
    .prism-picker small { flex-basis:100%; display:block; color:var(--muted); font-size:12px; margin-top:1px; }
    .prism-dot {
      display:inline-block; width:8px; height:8px; border-radius:50%; flex:none;
      background:var(--muted);
    }
    .prism-dot.ok { background:var(--green, #34d399); box-shadow:0 0 0 2px color-mix(in srgb, var(--green, #34d399) 24%, transparent); }
    .prism-dot.warn { background:var(--amber, #f59e0b); box-shadow:0 0 0 2px color-mix(in srgb, var(--amber, #f59e0b) 24%, transparent); }
    .prism-dot.err { background:var(--red, #f87171); box-shadow:0 0 0 2px color-mix(in srgb, var(--red, #f87171) 24%, transparent); }
    .prism-dot.pulse { animation:prism-dot-pulse 1.5s ease-in-out infinite; }
    .prism-empty { text-align:center; color:var(--muted); padding:20px 10px; margin:0; font-size:13px; }
    .prism-modal .choices { max-height:48dvh; overflow:auto; margin-top:10px; display:flex; flex-direction:column; gap:2px; }
    .prism-modal .choices button {
      display:flex; align-items:center; justify-content:space-between; gap:12px;
      text-align:left; width:100%; padding:9px 12px; border-radius:8px;
      background:transparent; border:1px solid transparent; font-size:13.5px;
      transition:background .1s ease, color .1s ease;
    }
    .prism-modal .choices button:hover { border-color:transparent; }
    .prism-modal .choices .active {
      color:var(--accent); background:color-mix(in srgb,var(--accent) 14%,transparent);
    }
    .prism-modal .choices kbd {
      font:11.5px ui-monospace,monospace; padding:2px 6px; border-radius:5px;
      background:var(--key,var(--surface-2,rgba(128,128,128,.15)));
      color:var(--muted); border:1px solid var(--edge,var(--border,transparent));
      white-space:nowrap; flex:none;
    }
    .prism-modal .choices .active kbd { color:var(--accent); border-color:color-mix(in srgb,var(--accent) 35%,transparent); }
    .prism-modal img.zoomed {width:100%;max-height:72dvh;object-fit:contain;border-radius:8px}
    .prism-alert {
      position:fixed; z-index:999; bottom:12%; left:50%; transform:translateX(-50%);
      border-radius:10px; background:var(--panel,var(--surface,var(--bg)));
      border:1px solid var(--accent); color:inherit; padding:10px 16px;
      box-shadow:0 12px 32px rgba(0,0,0,.32); cursor:pointer;
      animation:prism-toast-in .18s cubic-bezier(.2,.8,.2,1);
    }
    @media(max-width:590px){
      dialog.prism-modal, dialog.prism-picker {padding:12px}
      .prism-sheet .bar {gap:4px;font-size:12px}
      .prism-sheet .bar strong {min-width:0;overflow-wrap:anywhere}
      .prism-alert {width:max-content;max-width:90vw;box-sizing:border-box}
    }
    @media(max-width:850px){.prism-sheet .fields {grid-auto-flow:row;grid-auto-rows:minmax(0,1fr)}}
    @media(prefers-reduced-motion:reduce){
      dialog.prism-modal[open], dialog.prism-picker[open], .prism-alert, .prism-dot.pulse { animation:none !important; }
    }
  `;
  document.head.append(styles);
  function modal(name,markup) {
    const el=document.createElement('dialog');
    el.className='prism-modal '+name;
    el.innerHTML=markup;
    document.body.append(el);
    return el;
  }
  const sheet=modal('prism-sheet',
    '<div class="bar"><strong></strong><button>返回 · Esc</button></div>'+
    '<div class="fields"><pre aria-label="原文"></pre><textarea aria-label="全屏编辑"></textarea></div>'+
    '<div class="bar"><strong></strong><button>修改原文</button><button class="primary"></button></div>');
  const editor=sheet.querySelector('textarea'), source=sheet.querySelector('pre');
  const [back,editSource,action]=sheet.querySelectorAll('button');
  const [heading,hint]=sheet.querySelectorAll('strong');
  const confirmButton=byId('send')||byId('btn-send-preview');
  const previewButton=byId('preview')||byId('btn-preview');
  let confirming=false;
  function syncAction() {
    action.disabled=pending>0 || !editor.value.trim() || (confirming ? confirmButton.disabled : previewButton.disabled);
    hint.textContent=confirming && confirmButton.disabled ? '请连接终端并返回实时画面' :
      editor.value.length+' 字 · Enter 换行 · ⌘/Ctrl + Enter '+(confirming?'确认发送':'预览');
  }
  new MutationObserver(syncAction).observe(confirmButton,{attributes:true,attributeFilter:['disabled']});
  function closeSheet() {
    if(!sheet.open)return;
    if(chips.parentElement===sheet) area.parentElement.before(chips);
    if(!confirming)area.setSelectionRange(editor.selectionStart,editor.selectionEnd);
    sheet.close();
    editor.value=source.textContent='';
    confirming=false;
    area.focus();
    window.dispatchEvent(new Event('prism-resume-layout'));
  }
  function expand(confirm=false) {
    if(locked || (pending && confirm))return flash('请稍候，操作正在进行');
    confirming=confirm;
    heading.textContent=confirm?'原文与待发送译文 · '+stateLanguage:'全屏编辑 · 原文';
    action.textContent=confirm?'确认发送':'预览译文';
    source.hidden=editSource.hidden=!confirm;
    source.textContent=confirm?area.value:'';
    editor.value=confirm?review.value:area.value;
    editor.setAttribute('aria-label',confirm?'修改译文':'全屏编辑');
    if(!confirm) sheet.lastChild.before(chips);
    if(!sheet.open) sheet.showModal();
    editor.focus();
    if(!confirm) editor.setSelectionRange(area.selectionStart,area.selectionEnd);
    editor.scrollTop=source.scrollTop=0;
    syncAction();
  }
  sheet.oncancel=e=>{e.preventDefault();closeSheet();};
  back.onclick=closeSheet;
  editSource.onclick=()=>expand(false);
  editor.oninput=()=>{
    const target=confirming?review:area;
    target.value=editor.value;
    target.dispatchEvent(new Event('input',{bubbles:true}));
    syncAction();
  };
  action.onclick=()=>{
    if(action.disabled)return;
    const button=confirming?confirmButton:previewButton;
    closeSheet();
    button.click();
  };
  editor.onkeydown=e=>{
    if(!e.isComposing && (e.ctrlKey||e.metaKey) && e.key==='Enter'){
      e.preventDefault();if(!e.repeat)action.click();
    }
  };
  function reopen(){
    if(typeof draftData.translated!=='string'||draftData.text!==area.value)return false;
    expand(true);return true;
  }

  const zoom=modal('prism-zoom','<div class="bar"><strong></strong><button>关闭 · Esc</button></div><img class="zoomed" alt="截图预览">');
  bindBackdropClose(zoom);
  zoom.querySelector('button').onclick=()=>zoom.close();
  zoom.onclose=()=>zoom.querySelector('img').removeAttribute('src');
  const notice=document.createElement('div');
  notice.className='prism-alert';notice.hidden=true;notice.setAttribute('role','status');
  notice.title='点击关闭提示';
  notice.onclick=()=>{clearTimeout(timer);notice.hidden=true;};
  document.body.append(notice);
  let timer,notify=false;
  try { notify=sessionStorage.getItem('prism.notify')==='on'; } catch {}
  function flash(text){
    notice.textContent=text;notice.hidden=false;clearTimeout(timer);timer=setTimeout(()=>notice.hidden=true,4500);
  }
  function activity(items){
    const old=new Map(rows.map(v=>[v.id,v]));
    const count=items.reduce((n,v)=>n+(v.id===key?0:v.unread||0),0);
    open.textContent=count?'☰ '+count:'☰';
    open.title='会话列表 · '+count+' 未读 · Ctrl / ⌘ + Shift + K';
    for(const item of items){
      const prev=old.get(item.id);
      if(!prev)continue;
      const done=item.reply && item.reply!==prev.reply;
      const label=item.attention&&!prev.attention?'等待授权':
        done&&item.failed?'翻译失败':done&&(item.id!==key||document.hidden)?'回复完成':'';
      if(!label)continue;
      const text=item.name+' · '+label;
      flash(text);
      if(notify && window.Notification?.permission==='granted'){
        try{new Notification('Prism 棱镜',{body:text,tag:'prism-'+item.id});}catch{}
      }
    }
  }
  async function allowNotifications(){
    try {
      if(window.Notification && (Notification.permission==='granted' ||
          (Notification.permission!=='denied' && await Notification.requestPermission()==='granted')))return true;
    } catch {}
    flash('浏览器未允许系统通知，请检查网站权限');
    return false;
  }
  async function testNotification(){
    if(!await allowNotifications())return;
    try {
      const test=new Notification('Prism 棱镜',{body:'测试通知',tag:'prism-test'});
      test.onshow=()=>flash('浏览器已显示测试通知');
      test.onerror=()=>flash('系统通知失败，请检查浏览器与系统权限');
      flash('已提交测试通知，横幅显示取决于系统设置');
    } catch { flash('此浏览器不支持直接显示系统通知'); }
  }
  async function notifications(){
    if(!notify && !await allowNotifications())return;
    notify=!notify;
    try { sessionStorage.setItem('prism.notify',notify?'on':'off'); } catch {}
    flash(notify?'系统通知已开启 · 仅会话名和状态':'系统通知已关闭');
  }
  const languages=modal('prism-languages','<div class="bar"><strong>会话语言</strong><button>取消</button></div>'+
    '<p>发送和回复语言 <select></select></p><p>阅读语言 <select></select></p><button class="primary">保存</button>');
  bindBackdropClose(languages);
  languages.querySelector('button').onclick=()=>languages.close();
  async function chooseLanguages(){
    const status=await request('/api/status');
    const [send,read]=languages.querySelectorAll('select');
    for(const [sel,value] of [[send,status.sandbox_language],[read,status.mirror_language]]){
      sel.replaceChildren(...[...new Set([value,'en-US','zh-CN','zh-TW','ja-JP','de-DE'])].filter(Boolean).map(v=>new Option(v,v)));
      sel.value=value;
    }
    languages.showModal();
    languages.lastChild.onclick=async()=>{
      try{
        const saved=await request('/api/config',{sandbox_language:send.value,mirror_language:read.value});
        languages.close();
        if(send.value!==status.sandbox_language)area.dispatchEvent(new Event('input'));
        window.dispatchEvent(new CustomEvent('prism-languages',{detail:saved}));
        flash('发送和回复 '+send.value+' · 阅读 '+read.value);
      }catch(e){alert(e.message);}
    };
  }
  const palette=modal('prism-commands','<input type="search" aria-label="搜索命令" placeholder="搜索命令（支持中英文关键词）· ↑ ↓ 选择，Enter 执行，Esc 退出"><div class="choices"></div>');
  bindBackdropClose(palette);
  const query=palette.firstChild,choices=palette.lastChild;
  let index=0;
  function commands(){
    const isLight = document.documentElement.dataset.theme === 'light';
    const items=[
      ['全屏编辑原文',()=>expand(),'⌘/Ctrl + E','fullscreen edit compose editor'],
      ['预览译文',()=>reopen()||previewButton.click(),'⌘/Ctrl + Enter','preview translate draft'],
      ['会话列表',()=>open.click(),'⌘/Ctrl + Shift + K','sessions switch list'],
      ['切换主题（当前：'+(isLight?'浅色':'深色')+'）',()=>toggle.click(),'','theme dark light color mode'],
      ['设置发送、回复和阅读语言',chooseLanguages,'','language lang translate'],
      [(notify?'关闭':'开启')+'系统通知',notifications,'','notify notification alert'],
      ['测试系统通知',testNotification,'','test notification'],
    ];
    for(const [id,title,kbd,alias] of [
      ['reading','双语阅读 / 返回终端','','read book bilingual'],
      ['reader','回复全文','F8','full reply reader'],
      ['history','历史回看 / 返回实时','F5','history scrollback live'],
      ['help','快捷键','F1','help shortcuts keys'],
    ]){
      if(byId(id))items.push([title,()=>byId(id).click(),kbd,alias]);
    }
    for(const [mode,title,alias] of [
      ['auto','自动','layout auto'],
      ['split','左右','layout split dual side'],
      ['stack','上下','layout stack vertical'],
      ['original','仅原文','layout original native'],
      ['mirror','仅译文','layout mirror translated'],
    ]){
      items.push(['布局 · '+title,()=>window.dispatchEvent(new CustomEvent('prism-layout',{detail:mode})),'',alias]);
    }
    const q = query.value.trim().toLowerCase();
    const matched=items.filter(([name,,kbd,alias])=>!q || (name+' '+kbd+' '+alias).toLowerCase().includes(q));
    index=Math.max(0,Math.min(index,matched.length-1));
    choices.replaceChildren();
    matched.forEach(([title,run,kbd],i)=>{
      const btn=document.createElement('button');
      btn.type='button';
      btn.classList.toggle('active',i===index);
      const label=document.createElement('span');
      label.textContent=title;
      btn.append(label);
      if(kbd){
        const tag=document.createElement('kbd');
        tag.textContent=kbd;
        btn.append(tag);
      }
      btn.onmouseenter=()=>{
        if (index === i) return;
        choices.children[index]?.classList.remove('active');
        index = i;
        btn.classList.add('active');
      };
      btn.onclick=async()=>{palette.close();try{await run();}catch(e){flash(e.message);}};
      choices.append(btn);
    });
    if(!matched.length){
      const empty=document.createElement('p');
      empty.className='prism-empty';
      empty.textContent='没有匹配的命令';
      choices.append(empty);
    }
    choices.children[index]?.scrollIntoView({block:'nearest'});
  }
  query.oninput=()=>{index=0;commands();};
  query.onkeydown=e=>{
    if(e.isComposing)return;
    if(e.key==='Enter'){e.preventDefault();if(!e.repeat)choices.children[index]?.click();}
    if(['ArrowUp','ArrowDown'].includes(e.key)){e.preventDefault();index+=e.key==='ArrowDown'?1:-1;commands();}
  };
  const launcher=document.createElement('button');
  launcher.type='button';launcher.textContent='命令';launcher.title='命令面板 · ⌘ / Ctrl + K';
  launcher.className='prism-launch';open.before(launcher);
  launcher.onclick=()=>{palette.showModal();query.value='';query.oninput();query.focus();};
  document.addEventListener('keydown',e=>{
    if(e.isComposing || !(e.ctrlKey||e.metaKey) || document.querySelector('dialog[open]') ||
       byId('terminal')?.contains(e.target))return;
    const k=e.key.toLowerCase();
    if(k!=='k' && k!=='e')return;
    e.preventDefault();
    if(e.repeat)return;
    if(k==='e')expand();else (e.shiftKey?open:launcher).click();
  });
  setInterval(()=>{if(lastMarkers)inspect(lastMarkers);},30000);
  function consume(record) {
    if (record.kind !== 'translation_progress') return false;
    progress.hidden = !record.translated_text;
    progress.textContent = record.translated_text ?
      '翻译中 · ' + record.target_lang + '\n' + record.translated_text : '';
    progress.scrollTop = progress.scrollHeight;
    return true;
  }
  refresh();
  return {key, scope, consume, busy: () => pending > 0, deliver, resume, reviewed, changed, reopen};
})();
