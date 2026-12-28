'use strict';
const $ = id => document.getElementById(id);
const screenText = $('snapshot'), mirror = $('translated'), input = $('prompt');
function terminalColors() {
  const style = getComputedStyle(document.documentElement);
  const color = key => style.getPropertyValue('--'+key).trim();
  const light = document.documentElement.dataset.theme === 'light';
  // Some programs draw explicit dark backgrounds. Keep their white text
  // intact and use contrast correction for arbitrary ANSI and RGB pairs.
  return {
    background:color('bg'), foreground:color('text'), cursor:color('accent'),
    cursorAccent:color('bg'), selectionBackground:color('selection'),
    selectionForeground:color('text'),
    ...(light ? {black:'#172434',red:'#b32335',green:'#067154',yellow:'#905400',
      blue:'#215cb5',magenta:'#873c9c',cyan:'#046c84',white:'#f0f3f7',
      brightBlack:'#59687b',brightRed:'#c32a38',brightGreen:'#007256',brightYellow:'#985600',
      brightBlue:'#205fbd',brightMagenta:'#9046a3',brightCyan:'#006f89',brightWhite:'#ffffff'} : {})
  };
}
const term = new Terminal({
  theme:terminalColors(), minimumContrastRatio:4.5,
  fontFamily: getComputedStyle(document.body).getPropertyValue('--mono'), fontSize:14,
  lineHeight:1.3, cursorBlink:true, scrollback:2000, allowProposedApi:false,
  disableStdin:true, scrollOnUserInput:true, rightClickSelectsWord:true
});
const fit = new FitAddon.FitAddon();
term.loadAddon(fit);
term.open($('terminal'));
window.addEventListener('prism-theme', () => { term.options.theme = terminalColors(); });
let reading=false, historyLines=200, beforeHistory=null, previewing=false;
let session = null, status = {}, looking = false, sending = false, preview = null;
let retryTimer=null, attempts=0, recoverSession='', unconfirmed=false;
let noteTimeout, lastSnapshot = '', renderQueued = false, inspecting = false;
let preferredLayout='auto';
const single = () => document.body.classList.contains('single');
const live = () => Boolean(session?.id) && !looking;
const nativeVisible = () => document.body.dataset.layout!=='mirror';
function note(message) {
  clearTimeout(noteTimeout);
  $('note').textContent = message;
  noteTimeout = setTimeout(() => $('note').textContent = '', 6500);
}
async function request(url, body, options={}) {
  const response = await fetch(Prism.scope(url), body ? {method:'POST', headers:{'Content-Type':'application/json',
    'X-Studio-Console':'1'}, body:JSON.stringify(body), ...options} : options);
  if (!response.ok) {
    const message = response.status===401 ? '登录已过期，请双击「棱镜控制台.command」重新打开' :
      (await response.json().catch(() => ({}))).error || '连接失败';
    throw Object.assign(Error(message),{status:response.status});
  }
  return response;
}
async function api(url, body, options) { return (await request(url, body, options)).json(); }
function controls() {
  const ready = live();
  const nativeOnly = status.profile === 'prism-standard' && !status.translator_configured;
  const restoring=retryTimer || (session?.retrying && !session.id);
  $('status').textContent = restoring ? '重连中 · '+attempts : session ? (session.id ? '已连接' : '连接中…') :
    status.sandbox_paused ? '已暂停' : status.tmux_attached ? '只读预览' : '未连接';
  $('status').classList.toggle('live', ready);
  $('status').classList.toggle('retrying', Boolean(restoring));
  $('connect').textContent = restoring ? '取消重连' : session ? '断开' : status.tmux_attached ? '连接终端' : '启动并连接';
  $('connect').disabled = !restoring && !session && (!status.sandbox_running || status.sandbox_paused);
  $('history').textContent = looking ? '返回实时' : '回看';
  $('history').disabled = !session?.id;
  $('terminal').style.visibility = ready ? 'visible' : 'hidden';
  screenText.hidden = ready;
  term.options.disableStdin = reading || !ready || !nativeVisible();
  $('preview').disabled=nativeOnly || previewing || Prism.busy();
  $('preview').textContent=previewing ? '翻译中…' : '预览';
  $('send').disabled = nativeOnly || Prism.busy() || sending || previewing || !ready || !input.value.trim();
  if(nativeOnly)input.placeholder='翻译未配置，请连接后点击原文终端直接输入';
  $('send').textContent = sending ? '发送中…' : preview ? '确认发送' : '翻译并发送';
  $('mode').textContent = looking ? '历史回看' : !ready ? '只读预览' :
    $('terminal').contains(document.activeElement) ? '原生直输' : '翻译输入';
  $('mode').dataset.direct=String(ready && !reading && nativeVisible() && $('terminal').contains(document.activeElement));
  $('keys').hidden=reading || !nativeVisible();
  if(reading)$('mode').textContent='双语阅读';
  for (const button of $('keys').children) button.disabled = reading || !ready || !nativeVisible();
  $('more-lines').hidden=ready || historyLines>=5000;
}
function resize() {
  fit.fit();
  const row = $('terminal').querySelector('.xterm-screen').clientHeight / term.rows;
  document.body.style.setProperty('--row', (row || 19) + 'px');
  document.body.style.setProperty('--size', term.options.fontSize + 'px');
  $('size').textContent = term.cols + ' × ' + term.rows;
  queueRender();
}
const layouts={auto:'自动',split:'左右',stack:'上下',original:'原文',mirror:'译文'};
function layout(mode) {
  preferredLayout=mode;
  const actual=mode!=='auto'?mode:innerWidth>=1100?'split':
    innerHeight>=760 && innerWidth>=640?'stack':'original';
  document.body.dataset.layout=actual;
  document.body.classList.toggle('single',actual==='original');
  $('layout').textContent=(mode==='auto'?'自动 · ':'')+layouts[actual];
  $('layout').title='切换布局 · F3 或命令面板';
  if (!nativeVisible()) term.blur();
  controls();
  resize();
}
term.onResize(({cols,rows}) => {
  if (session?.id) enqueue({op:'resize',cols,rows});
});
new ResizeObserver(resize).observe($('screen'));
try { term.options.fontSize=Math.max(11,Math.min(22,Number(localStorage.getItem('prism-font'))||14)); } catch {}
layout('auto');
window.addEventListener('resize',()=>{if(preferredLayout==='auto')layout('auto');});
window.addEventListener('prism-upload',controls);
window.addEventListener('prism-resume-layout',()=>requestAnimationFrame(()=>layout(preferredLayout)));
window.addEventListener('prism-layout',e=>layout(e.detail));
$('layout').onclick=()=>{
  const modes=Object.keys(layouts);
  layout(modes[(modes.indexOf(document.body.dataset.layout)+1)%modes.length]);
};
for (const [name,n] of [['font-up',1],['font-down',-1]]) {
  $(name).onclick = () => {term.options.fontSize = Math.min(22,Math.max(11,term.options.fontSize+n)); resize(); try{localStorage.setItem("prism-font",term.options.fontSize);}catch{}};
}
$('full').onclick = async () => {
  try { if (document.fullscreenElement) await document.exitFullscreen(); else await document.documentElement.requestFullscreen(); }
  catch { note('浏览器不支持全屏'); }
};
document.onfullscreenchange = () => $('full').textContent = document.fullscreenElement ? '恢复' : '全屏';

// tmux reflows old rows on resize. A capture may start halfway through a
// reply or contain fragments of several redraws. Never send terminal text out.
const entries = new Map();
const normalize = str => str.replace(/^[ \t]*#{1,6}[ \t]+/gm,'').replace(/[\s`*]/g,'');
const blocks = text => text.trim().split(/\n[ \t]*\n(?:[ \t]*\n)*/);
let index = null, rowReplies = [];
function remember(record) {
  if (!record.id || entries.has(record.id)) return;
  record=readableReply(record);
  entries.set(record.id,record);
  if(reading) appendPage(record);
  if (entries.size > 5000 && !reading) entries.delete(entries.keys().next().value);
  index=null;
  queueRender();
}
let events;
function subscribe() {
  if (events && events.readyState!==EventSource.CLOSED) return;
  events=new EventSource(Prism.scope('/api/events'));
  events.onmessage=event=>{const record=JSON.parse(event.data); if(!Prism.consume(record)) remember(record);};
}
subscribe();
function selectedReply() {
  if(reading){
    const bounds=pages.getBoundingClientRect(),mid=(bounds.top+bounds.bottom)/2;
    const rows=[...pages.querySelectorAll('article:not([hidden])')].filter(a=>a.dataset.reply);
    const distance=a=>{const r=a.getBoundingClientRect();return Math.max(0,r.top-mid,mid-r.bottom);};
    const closest=rows.sort((a,b)=>distance(a)-distance(b))[0];
    if(closest)return entries.get(closest.dataset.reply);
    return;
  }
  if (!live() && !single() && rowReplies.length && mirror.scrollHeight) {
    const row = mirror.scrollHeight / Math.max(1,rowReplies.length);
    const center = Math.floor((mirror.scrollTop+mirror.clientHeight/2)/row);
    for (let i=0; i<=Math.ceil(mirror.clientHeight/row/2); i++) {
      const record=rowReplies[center+i]||rowReplies[center-i];
      if (record) return record;
    }
  }
  return [...entries.values()].reverse().find(r=>r.kind==='model_final');
}
function queueRender() {
  if (renderQueued) return;
  renderQueued = true;
  requestAnimationFrame(() => {renderQueued=false; if (!single()) paintMirror();});
}
// The terminal shows link labels and styled text. Keep the stored Markdown intact
// for reading/copying, and match its visible form in the row-aligned mirror.
function headingBlocks(text) {
  // Claude gives headings their own block even without a Markdown blank line.
  return text.replace(/^([ \t]{0,3}#{1,6}[ \t]+[^\n]+)\n(?=\S)/gm,'$1\n\n');
}
// Some translators return an entire multi-paragraph reply as a JSON string.
// Only unwrap one valid string when its paragraph structure agrees with the source.
function readableReply(record) {
  const raw=record.translated_text;
  if (record.kind!=='model_final' || !record.original_text?.includes('\n\n') ||
      !raw?.startsWith('"') || !raw.includes('\\n\\n') || raw.includes('\n')) return record;
  try {
    const text=JSON.parse(raw);
    if (typeof text==='string' && blocks(text).length===blocks(record.original_text).length &&
        !/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/.test(text)) return {...record,translated_text:text};
  } catch {}
  return record;
}
function mirrorMarkup(markdown) {
  if (/```|~~~/u.test(markdown)) return {text:markdown,styles:[]};
  const source=headingBlocks(markdown).replace(/^[ \t]{0,3}#{1,6}[ \t]+/gm,'');
  const inline=/`[^`\n]+`|\[([^\]\n]+)\]\(https?:\/\/(?:[^()\s\\]|\\.|\([^()\s]*\))+(?:[ \t]+"[^"\n]*")?\)/gu;
  const emphasis=/(?<![\w*\\])\*\*(?!\s)([^*\n]+)\*\*(?![\w*])|(?<![\w*\\])\*(?!\s)([^*\n]*?[^*\s])\*(?![\w*])/u;
  const token=new RegExp(inline.source+'|'+emphasis.source,'gu');
  const styles=[];
  let text='', offset=0;
  function append(value,tag,link=false) {
    if (tag && value) styles.push({start:text.length,end:text.length+value.length,tag,link});
    text+=value;
  }
  for (const m of source.matchAll(token)) {
    text+=source.slice(offset,m.index);
    const value=m[1]??m[2]??m[3]??m[0].slice(1,-1);
    const tag=m[1]?'span':m[2]?'strong':m[3]?'em':null;
    if ((tag==='em'||tag==='strong') && value.includes('](')) {
      let at=0;
      for (const inner of value.matchAll(inline)) {
        append(value.slice(at,inner.index),tag);
        append(inner[1]??inner[0].slice(1,-1),tag,Boolean(inner[1]));
        at=inner.index+inner[0].length;
      }
      append(value.slice(at),tag);
    } else append(value,tag);
    offset=m.index+m[0].length;
  }
  return {text:text+source.slice(offset),styles};
}
function addUnique(map,key,entry) {
  if (map.has(key) && map.get(key)?.target!==entry.target) map.set(key,null);
  else map.set(key,entry);
}
function buildIndex(records) {
  const turns=new Map(), paragraphs=new Map(), rendered=new Map(), previous=new Map();
  function rememberPrior(anchor,prior) {
    previous.set(anchor,previous.has(anchor) && previous.get(anchor)!==prior ? null : prior);
  }
  for (const record of records) {
    const user=record.kind==='user_inbound';
    if (user ? (record.passthrough || record.dispatch?.mode!=='tmux') :
        (record.kind!=='model_final'||record.status!=='ok')) continue;
    const source=user?(record.dispatch.reply_prefix||'')+(record.translated_text||''):record.original_text;
    const target=user?record.original_text:readableReply(record).translated_text;
    if (!source || !target) continue;
    turns.set((user?'u':'a')+normalize(source),{record,target});
  }
  for (const [key,entry] of turns) {
    if (key[0]!=='a' || /```|~~~/u.test(entry.record.original_text)) continue;
    const source=entry.record.original_text;
    const visible=mirrorMarkup(source).text;
    addUnique(rendered,'a'+normalize(visible),entry);
    const src=blocks(headingBlocks(source)), dst=blocks(headingBlocks(entry.target));
    if (src.length<2 || src.length!==dst.length) continue;
    const labels=src.map(text=>normalize(mirrorMarkup(text).text));
    src.forEach((text,i)=>{
      const label=labels[i];
      if (i && label.length>=24) {
        rememberPrior(label,labels[i-1]);
        if (i>1) rememberPrior(labels[i-1]+'\n'+label,labels[i-2]);
        if (i>3 && labels[i-3]==='---') rememberPrior(labels.slice(i-3,i+1).join('\n'),labels[i-4]);
        // Allow a full paragraph, another short heading, then a second paragraph.
        if (i>2 && (labels[i-2]==='---' ||
            (labels[i-2].length>=32 && labels[i-1].length>=4 && labels[i-1].length<24))) {
          rememberPrior(labels.slice(i-2,i+1).join('\n'),labels[i-3]);
        }
      }
      for (const part of new Set([normalize(text),label])) {
        if (part) addUnique(paragraphs,part,{record:entry.record,target:dst[i]});
      }
    });
  }
  for (const [key,entry] of rendered) turns.set(key,entry);
  return {turns,paragraphs,previous};
}
function wrapText(text,width) {
  const rows=[''];
  let used=0;
  for (const char of text.replace(/^#{1,6} +/gm,'')) {
    const cells = /[\u1100-\u115f\u2e80-\ua4cf\uac00-\ud7a3\uf900-\ufaff\ufe10-\ufe6f\uff01-\uff60\u{1f300}-\u{1faff}]/u.test(char)?2:1;
    if (char==='\n'||used+cells>width) {rows.push(''); used=0;}
    if (char!=='\n') {rows[rows.length-1]+=char; used+=cells;}
  }
  return rows;
}
function fitRows(source,target,width) {
  const parts=blocks(target);
  const spans=[];
  for (let n=0;n<source.length;n++) {
    if (!source[n].trim()) continue;
    if (!n||!source[n-1].trim()) spans.push([n,n]);
    spans[spans.length-1][1]=n;
  }
  if (parts.length===spans.length && parts.length>1) {
    const rows=source.map(()=>'');
    let fits=true;
    for (const [i,[start]] of spans.entries()) {
      const part=wrapText(parts[i],width);
      const limit=spans[i+1]?.[0]??source.length;
      if (part.length>limit-start) {fits=false;break;}
      rows.splice(start,part.length,...part);
    }
    if (fits) return rows;
  }
  const rows=wrapText(target,width);
  return rows.length>source.length && parts.length>1 ? wrapText(parts.join('\n'),width) : rows;
}
// The viewport may start mid-paragraph. A short suffix or a divider needs
// two complete following blocks from the same reply, in their original order.
function precedingParagraph(lines,start,end,key,paragraphs,previous) {
  if (key.length<4) return;
  const following=[];
  let i=end+1;
  for (let count=1;count<=4;count++) {
    if (count>=3 && following[0]!=='---' &&
        (count===4 || following[0].length<32 || following[1].length<4 || following[1].length>=24)) break;
    if (lines[i]?.trim() || !/^  +\S/.test(lines[i+1]||'')) return;
    let next='';
    for (i++;i<lines.length && lines[i].trim();i++) {
      if (!lines[i].startsWith('  ') || /^\s*[⎿❯●⏺⏵⚠]/.test(lines[i])) return;
      next+=normalize(lines[i]);
    }
    following.push(next);
    const anchor=following.join('\n');
    if (key.length<8 && (count<2 || anchor.length<64)) continue;
    if (key.length+anchor.length<48 || !paragraphs.get(next)) continue;
    const prior=previous.get(anchor);
    if (prior && (prior===key || (start===0 && prior.endsWith(key)))) {
      return {entry:paragraphs.get(prior), cropped:prior!==key};
    }
  }
}
function mirrorRows(lines,cols,{turns,paragraphs,previous}) {
  const out=lines.slice(), colors=[], styles=[], replies=Array(lines.length);
  let tools=false;
  for (let i=0;i<lines.length;i++) {
    const text=lines[i], head=text.match(/^( *)([❯●⏺])\s+(.*)/);
    if (/^\s*⎿/.test(text) || (head && head[2]!=='❯' && /^(?:[\w.:/-]+\s*\(|(?:Called|Ran|Read|Searched|Wrote|Edited|Updated)\s)/.test(head[3]))) {
      tools=true; continue;
    }
    if (tools && (!text.trim() || text.startsWith('  '))) continue;
    tools=false;
    // Only accept a detached paragraph from a paragraph boundary, with
    // exact, unique, substantial text. Never translate a loose substring.
    if (!head && (!/^  +\S/.test(text) || (i && lines[i-1].trim()))) continue;
    const user=head?.[2]==='❯', prefix=head?head[1]+head[2]+' ':'  ';
    let key='', match=null, end=i, gap=false, cropped=false;
    for (let j=i;j<lines.length;j++) {
      const line=lines[j];
      if (j>i && !line.trim()) {gap=true;if(!head)break;continue;}
      if (j>i && (/^\s*(?:[⎿❯●⏺⏵⚠✻✽✶✢✳]|[─━═]{3})/.test(line) ||
          (!line.startsWith('  ') && (gap || lines[j-1].length<cols-2)))) break;
      key+=normalize(j===i&&head?head[3]:line);
      const turn=head && turns.get((user?'u':'a')+key);
      if (turn) {match=turn;end=j;}
      else if (!user && !gap && !lines[j+1]?.trim()) {
        let part=(head||key.length>=32) && paragraphs.get(key);
        if (!part && !head) {
          const context=precedingParagraph(lines,i,j,key,paragraphs,previous);
          part=context?.entry;
          cropped=context?.cropped;
        }
        if (part) {match=part;end=j;}
      }
    }
    if (!match) continue;
    const display=user?{text:match.target,styles:[]}:mirrorMarkup(match.target);
    let wrapped=fitRows(lines.slice(i,end+1),display.text,Math.max(4,cols-prefix.length-1));
    let cursor=0, style=0;
    if (cropped && wrapped.length>end-i+1) {
      const hidden=wrapped.splice(0,wrapped.length-(end-i+1));
      cursor=hidden.join('').length;
    }
    while (end+1<lines.length && !lines[end+1].trim() && wrapped.length>end-i+1) end++;
    for (let j=i;j<=end;j++) {
      const value=wrapped[j-i]||'';
      out[j]=(j===i ? prefix : value ? ' '.repeat(prefix.length):'') + value;
      if (j===end && wrapped.length>end-i+1) out[j]=Array.from(out[j]).slice(0,-4).join('')+'… F8';
      // Preserve emphasis across wraps, including paragraphs that start offscreen.
      if (value && display.styles.length) {
        const pos=display.text.indexOf(value,cursor);
        if (pos>=0) {
          cursor=pos+value.length;
          while (display.styles[style]?.end<=pos) style++;
          for (let k=style;k<display.styles.length && display.styles[k].start<cursor;k++) {
            const {start,end:stop,tag,link}=display.styles[k];
            (styles[j]??=[]).push({start:prefix.length+Math.max(0,start-pos),
              end:Math.min(out[j].length,prefix.length+Math.min(cursor,stop)-pos),tag,link});
          }
        }
      }
      colors[j]=user?'question':'reply';
      if (!user) replies[j]=match.record;
    }
    i=end;
  }
  return {out,colors,replies,styles};
}
function paintMirror() {
  const buf = term.buffer.active;
  const lines = live() ? Array.from({length:term.rows}, (_,i) =>
    buf.getLine(buf.viewportY+i)?.translateToString(true) || '') : screenText.textContent.split('\n');
  if (!index) index=buildIndex(entries.values());
  const {out,colors,replies,styles}=mirrorRows(lines,term.cols,index);
  rowReplies=replies;
  const fragment=document.createDocumentFragment();
  out.forEach((line,i)=>{
    const span=document.createElement('span');
    if (colors[i]) span.className=colors[i];
    let at=0;
    for (const {start,end,tag,link} of styles[i]||[]) {
      if (end<=start) continue;
      const node=document.createElement(tag);
      if (tag==='span'||link) node.className='source-label';
      node.textContent=line.slice(start,end);
      span.append(line.slice(at,start),node);
      at=end;
    }
    span.append(line.slice(at)+(i+1<out.length?'\n':''));
    fragment.appendChild(span);
  });
  mirror.replaceChildren(fragment);
  mirror.scrollTop=live()?0:screenText.scrollTop;
}
term.onRender(queueRender);
term.onScroll(queueRender);
screenText.onscroll=()=>{if (!live()) mirror.scrollTop=screenText.scrollTop;};
mirror.onscroll=()=>{if (!live()) screenText.scrollTop=mirror.scrollTop;};
async function snapshot(grow=false) {
  if (live() || inspecting) return;
  inspecting=true;
  try {
    const result=await api('/api/tmux-screen?lines='+historyLines);
    if (live()) return;
    const text=result.attached ? result.screen || '等待终端输出…' : '会话未启动。点击「启动并连接」打开沙箱终端。';
    if (lastSnapshot!==text || !screenText.textContent) {
      const {scrollTop,clientHeight,scrollHeight}=screenText;
      const stick=!lastSnapshot || scrollHeight-clientHeight-scrollTop<24;
      const prev=lastSnapshot;
      lastSnapshot=text;
      screenText.textContent=text;
      const shift=text.indexOf(prev);
      if(grow) screenText.scrollTop=scrollTop+Math.max(0,screenText.scrollHeight-scrollHeight);
      else if(stick) screenText.scrollTop=screenText.scrollHeight;
      else {
        const old=prev.split('\n'), row=scrollHeight/old.length;
        const n=Math.floor(scrollTop/row);
        const marker=old.slice(n,n+3).join('\n');
        const at=text.indexOf(marker);
        screenText.scrollTop=shift===0 || !marker || at<0 || at!==text.lastIndexOf(marker) ?
          scrollTop : scrollTop+(text.slice(0,at).split('\n').length-1-n)*row;
      }
      queueRender();
    }
  } catch(e) {note(e.message);}
  finally {inspecting=false;}
}
async function historyMode(on, delta=0) {
  if (!session?.id || looking===on) return;
  if(on && document.activeElement!==$('history')) beforeHistory=document.activeElement;
  looking=on; controls();
  if (on) {
    lastSnapshot=''; await snapshot();
    screenText.scrollTop+=delta;
  } else {
    if(beforeHistory?.matches('textarea:not(.xterm-helper-textarea)')) beforeHistory.focus();
    else if(beforeHistory?.classList.contains('xterm-helper-textarea')) term.focus();
    else input.focus();
    queueRender();
  }
}
$('history').onpointerdown=()=>{beforeHistory=document.activeElement;};
$('history').onclick=()=>historyMode(!looking);
$('more-lines').onclick=async()=>{
  if(inspecting || live())return;
  historyLines=Math.min(5000,historyLines+400);
  await snapshot(true);controls();
};
screenText.addEventListener('scroll',()=>{
  if(!live() && screenText.scrollTop<25 && screenText.scrollHeight>screenText.clientHeight &&
     historyLines<5000 && !inspecting) $('more-lines').click();
});
document.querySelector('main').addEventListener('wheel',event=>{
  if (!reading && live() && event.deltaY<0 && !event.ctrlKey) {
    event.preventDefault(); historyMode(true,event.deltaY);
  }
},{capture:true,passive:false});

let languageRevision=0;
async function refresh(saved) {
  const version=languageRevision;
  try {
    const next=saved || await api('/api/status');
    if (version!==languageRevision) return;
    status=next;
    subscribe();
    $('progress').textContent=status.network_message || (status.translating_now?'翻译中 '+status.translating_elapsed_sec+'s':
      (status.mirror_language||'')+' · 工具原文');
    $('progress').classList.toggle('busy',status.translating_now);
    Prism.resume(status.sandbox_language,()=>{
      preview={text:input.value.trim(),language:status.sandbox_language};
      $('draft-label').textContent='已恢复译文 · 请核对';
      $('draft').hidden=false;
    });
    if (preview && preview.language!==status.sandbox_language) invalidate();
    controls();
    if (!session && !retryTimer && !looking) await snapshot();
  } catch(e) {if (!session && !retryTimer) note(e.message);}
}
window.addEventListener('prism-languages',e=>{languageRevision++;refresh(e.detail);});
refresh();
setInterval(()=>{if(!document.hidden) refresh();},3000);

// One in-flight write keeps keystrokes ordered. Pending keys belong exclusively
// to the current connection, and are discarded on disconnect or failure.
function enqueue(action) {
  const s=session;
  if (!s?.id) return;
  const tail=s.pending[s.pending.length-1];
  if (tail && tail.op===action.op && action.op==='input' && tail.text.length+action.text.length<=65536) {
    tail.text+=action.text;
  } else s.pending.push(action);
  if (!s.writing) drain(s);
}
async function drain(s) {
  s.writing=true;
  try {
    while (session===s && s.pending.length) {
      const action=s.pending.shift();
      s.inputInFlight=action.op==='input';
      await api('/api/console',{id:s.id,...action},{signal:s.abort.signal});
      s.inputInFlight=false;
    }
  } catch(e) {lost(s,e);}
  finally {s.writing=false;}
}
term.onData(text=>{
  if (!live() || !nativeVisible()) return;
  if (text.length>65536) return note('粘贴过长，请分段输入');
  enqueue({op:'input',text});
});
// Retries only attach a fresh viewer to an existing session. A successful
// frame, not merely an HTTP response, proves the new stream is usable.
const retryLimit=16;
function releaseViewer(s) {
  session=null;
  clearTimeout(s.watch);
  s.pending.length=0;
  s.abort.abort();
  if (s.id) request('/api/console',{id:s.id,op:'detach'},{keepalive:true}).catch(()=>{});
}
function disconnect(reason) {
  clearTimeout(retryTimer);
  retryTimer=null;
  attempts=0; recoverSession=''; looking=false;
  if (session) releaseViewer(session);
  controls(); queueRender();
  if (reason) {note(reason);refresh();}
}
function lost(s, error) {
  if (session!==s) return;
  unconfirmed ||= sending || s.inputInFlight || s.pending.some(a=>a.op==='input');
  releaseViewer(s);
  if (error?.status===401 || error?.status===403 || error?.stopped || attempts>=retryLimit) {
    disconnect(attempts>=retryLimit?'重连超时，请重新打开棱镜控制台':error.message);
    return;
  }
  const delay=Math.min(1000*2**attempts,10000);
  attempts++;
  retryTimer=setTimeout(()=>attach(true),delay);
  controls();
  note(unconfirmed?'输入未确认，恢复后请核对，不会自动重发':'连接中断，正在恢复原会话');
}
async function attach(retrying) {
  retryTimer=null;
  const s={abort:new AbortController(),pending:[],retrying};
  session=s; controls();
  function watch(ms) {
    clearTimeout(s.watch);
    s.watch=setTimeout(()=>lost(s),ms);
  }
  const options={signal:s.abort.signal};
  try {
    watch(25000);
    if(status.profile==='prism-standard'){
      note('正在预检终端网络…');
      const check=await api('/api/network',{},options);
      if(check.network!=='passed'){
        disconnect('网络预检未通过，请在服务器管理中配置代理');
        await refresh();
        return;
      }
    }
    if (retrying) {
      const current=await api('/api/status',null,options);
      if (session!==s) return;
      if (!current.tmux_attached || !current.sandbox_running || current.sandbox_paused ||
          current.tmux_session!==recoverSession) {
        lost(s,{stopped:true,message:'原会话不可用，已停止重连'});
        return;
      }
      status=current;
    } else {
      recoverSession=status.tmux_session;
      if (!status.tmux_attached) await api('/api/tmux-ensure',{launch_claude:true},options);
    }
    if (session!==s) return;
    resize();
    const response=await request('/api/console',{op:'open',cols:term.cols,rows:term.rows},options);
    const reader=response.body.pipeThrough(new TextDecoderStream()).getReader();
    let buffer='';
    while (session===s) {
      const {value,done}=await reader.read();
      if (session!==s) return;
      if (done) break;
      watch(15000); // Server sends a heartbeat every second even when idle.
      buffer+=value;
      const frames=buffer.split('\n');
      buffer=frames.pop();
      for (const frame of frames) {
        const packet=JSON.parse(frame);
        if (packet.id) {
          term.reset(); s.id=packet.id;
          controls(); resize();
          if (!reading && nativeVisible() && !looking && !document.activeElement.closest('textarea,dialog')) term.focus();
          enqueue({op:'resize',cols:term.cols,rows:term.rows});
          note(unconfirmed?'输入未确认，请核对原会话，未自动重发':
            retrying?'原会话已恢复':'左侧直接输入 · 底栏翻译发送');
          unconfirmed=false;
        }
        if (packet.output) {
          attempts=0;
          term.write(Uint8Array.from(atob(packet.output),c=>c.charCodeAt(0)));
        }
      }
    }
    lost(s);
  } catch(e) {lost(s,e);}
}
$('connect').onclick=()=>{
  if (session||retryTimer) disconnect('已断开，沙箱会话保留');
  else attach(false);
};
window.addEventListener('prism-closed', () => {
  status.tmux_attached = false;
  disconnect('会话已关闭');
});
window.addEventListener('prism-restored', async () => {
  await refresh();
  if (!session && !retryTimer && status.tmux_attached) attach(false);
});
window.addEventListener('pagehide',()=>disconnect());
window.addEventListener('pageshow',e=>{if(e.persisted) refresh();});
const keys={escape:'\x1b',tab:'\t',up:'\x1b[A',down:'\x1b[B',enter:'\r',interrupt:'\x03'};
for (const btn of $('keys').children) btn.onclick=()=>{
  if(live()) {term.focus();enqueue({op:'input',text:keys[btn.dataset.key]});}
};
document.addEventListener('focusin',controls);

function invalidate() {
  if(preview) Prism.changed();
  preview=null; $('draft').hidden=true; $('review').value='';
  controls();
}
input.oninput=()=>{
  invalidate();
  input.style.height='auto'; input.style.height=input.scrollHeight+'px';
};
$('cancel').onclick=()=>{invalidate(); input.focus();};
let generation=0;
$('preview').onclick=async()=>{
  const text=input.value.trim();
  if (Prism.busy()) return note('正在暂存截图');
  if(preview)return Prism.reopen();
  if (!text || sending || previewing || !status.sandbox_language) return;
  invalidate();
  const stamp=++generation, language=status.sandbox_language;
  $('preview').disabled=previewing=true;controls();
  try {
    const result=await api('/api/translate',{text,sandbox_language:language},{signal:session?.abort.signal});
    if (stamp!==generation || input.value.trim()!==text || language!==status.sandbox_language) return;
    preview={text,language};
    $('draft-label').textContent=result.passthrough?'原文直通':'译文预览 · '+language;
    $('review').value=result.translated_text;Prism.reviewed(language);
    $('draft').hidden=false;
    controls();
  } catch(e) {note(e.message);}
  finally {$('preview').disabled=previewing=false;controls();}
};
$('composer').onsubmit=async event=>{
  event.preventDefault();
  if (status.profile==='prism-standard' && !status.translator_configured)
    return note('翻译未配置，请在原文终端直接输入');
  const text=input.value.trim(), draft=preview, s=session;
  if (Prism.busy()) return note('正在暂存截图');
  if (!live() || !text || sending || previewing) return;
  const body={text,mode:'tmux',sandbox_language:status.sandbox_language};
  if (draft) {
    if(draft.text!==text || draft.language!==status.sandbox_language) return invalidate();
    body.translated_text=$('review').value.trim();
    if(!body.translated_text) return note('译文为空');
  }
  generation++;
  sending=true; controls();
  try {
    const result=await Prism.deliver(body,data=>api('/api/send',data,{signal:s.abort.signal}));
    if (input.value.trim()===text && preview===draft && session===s && (!draft || $('review').value.trim()===body.translated_text)) {
      input.value='';input.oninput();
    }
    note(result.duplicate?'此前已投递，未重复发送':'已发送到 Claude');
  } catch(e) {note(e.message+' · 未自动重发');}
  finally {sending=false;controls();}
};
input.onkeydown=e=>{
  if (e.isComposing || e.keyCode===229) return;
  if (e.key==='Enter'&&!e.shiftKey) {
    e.preventDefault();
    if (!live()) return note('请先连接并返回实时画面');
    if (e.repeat || previewing) return;
    if (preview || e.ctrlKey || e.metaKey || input.value.includes('\n')) $('preview').click();
    else $('composer').requestSubmit();
  } else if(e.key==='Escape') invalidate();
};
function flashCopied(btn, label) {
  if (!btn) return;
  const prev = btn.dataset.prevLabel || btn.textContent;
  btn.dataset.prevLabel = prev;
  btn.textContent = label || '已复制 ✓';
  btn.classList.add('copied');
  clearTimeout(btn._copyTimer);
  btn._copyTimer = setTimeout(() => {
    btn.textContent = prev;
    btn.classList.remove('copied');
  }, 1400);
}
let overlayText = '';
function show(title,text,copyable=false) {
  overlayText = copyable ? text : '';
  $('title').textContent=title; $('detail').textContent=text;
  $('copy-detail').hidden = !copyable;
  $('overlay').showModal(); $('detail').scrollTop=0;
}
$('copy-detail').onclick=async()=>{
  if (!overlayText) return;
  try {await navigator.clipboard.writeText(overlayText);flashCopied($('copy-detail'));note('已复制回复');}
  catch {note('请手动选中复制');}
};
$('close').onclick=()=>$('overlay').close();
$('overlay').addEventListener('click', e => {
  if (e.target !== $('overlay')) return;
  const rect = $('overlay').getBoundingClientRect();
  if (e.clientX < rect.left || e.clientX > rect.right || e.clientY < rect.top || e.clientY > rect.bottom) {
    $('overlay').close();
  }
});
$('reader').onclick=()=>{
  const r=selectedReply();
  if (!r) return note('暂无已完成的回复');
  const ok=r.status==='ok' && r.translated_text;
  show(ok?'完整译文':'暂无译文 · 原文',ok?r.translated_text:r.original_text,true);
};
for (const type of ['original','translation']) $('copy-'+type).onclick=async()=>{
  const r=selectedReply(), text=type==='original'?r?.original_text:r?.status==='ok'&&r.translated_text;
  if (!text) return note('暂无可复制内容');
  try {await navigator.clipboard.writeText(text);flashCopied($('copy-'+type));note('已复制回复');}
  catch {show('请手动复制',text,false);}
};
$('help').onclick=()=>show('棱镜控制台 · 快捷键',[
  '左侧终端直接操作沙箱，底部输入框翻译后发送。','',
  'F2         在终端和翻译输入之间切换','F3         切换布局', '⌘ / Ctrl + K  命令面板    + E  全屏编辑    + Shift + K  会话列表',
  'F4         断开，保留沙箱会话','F5         结束回看，返回实时',
  'F8         回复全文（回看时优先当前段落）','F9 / F10   复制对应译文 / 原文','',
  '回看时上滚加载更早的终端记录，双语阅读可搜索对话。Ctrl/⌘+K 切换会话。','',
  '翻译输入框','Enter         发送，含换行时先预览',
  'Shift+Enter   换行','Ctrl/⌘+Enter  预览','Esc           取消预览',
].join('\n'));
const shortcuts={F1:'help', F3:'layout',F8:'reader',F9:'copy-translation',F10:'copy-original'};
window.addEventListener('keydown',e=>{
  if (e.isComposing || document.querySelector('dialog[open]') || e.ctrlKey || e.metaKey || e.altKey || e.shiftKey) return;
  if (!(shortcuts[e.key] || ['F2','F4','F5'].includes(e.key))) return;
  e.preventDefault(); e.stopPropagation();
  if (e.repeat) return;
  if (e.key==='F2') document.activeElement===input && live() && !reading && nativeVisible()?term.focus():input.focus();
  else if (e.key==='F4') disconnect('已断开，沙箱会话保留');
  else if (e.key==='F5') historyMode(false);
  else $(shortcuts[e.key]).click();
},true);
controls();

// Reading is an overlay on the running PTY. It never reconnects or changes sessions.
const pages=$('pages'), main=document.querySelector('main'), split=$('split');
let unread=0, loadingPage=false, oldest=false, ratio=50;
function setRatio(n){
  ratio=Math.max(30,Math.min(70,n || 50));
  main.style.setProperty('--split',ratio+'%');
  split.setAttribute('aria-valuenow',String(ratio));
  split.dataset.ratio=ratio+'% | '+(100-ratio)+'%';
  try {localStorage.setItem('prism-split',ratio);} catch {}
}
try {setRatio(Number(localStorage.getItem('prism-split')));} catch {}
split.onpointerdown=e=>{
  split.setPointerCapture(e.pointerId);
  document.body.classList.add('resizing');
};
split.onpointermove=e=>{
  if(split.hasPointerCapture(e.pointerId))setRatio(Math.round(100*e.clientX/main.clientWidth));
};
const endResize=()=>document.body.classList.remove('resizing');
split.onpointerup=endResize;
split.onpointercancel=endResize;
split.ondblclick=()=>setRatio(50);
split.onkeydown=e=>{
  if(e.key==='ArrowLeft'||e.key==='ArrowRight'){
    e.preventDefault();setRatio(ratio+(e.key==='ArrowLeft'?-2:2));
  }
};
function updateFindCount(){
  const q = $('find').value.trim();
  const el = $('find-count');
  if (!el) return;
  if (!q) { el.textContent = ''; return; }
  const all = pages.querySelectorAll('article').length;
  const shown = pages.querySelectorAll('article:not([hidden])').length;
  el.textContent = shown + ' / ' + all;
}
function pageRow(r){
  const a=document.createElement('article'), meta=document.createElement('small'), pair=document.createElement('div');
  const isReply = r.kind==='model_final';
  a.dataset.role = isReply ? 'assistant' : 'user';
  if(isReply)a.dataset.reply=r.id;
  const roleTag=document.createElement('span');
  roleTag.className='role-tag';
  roleTag.textContent=isReply?'Claude 回复':'我 提问';
  meta.append(roleTag, ' · '+new Date(r.ts*1000).toLocaleTimeString());
  for (const [name,value] of [['原文',r.original_text],['译文',r.translated_text]]){
    const pre=document.createElement('pre'), copy=document.createElement('button');
    pre.textContent=value || '暂无'+name;pair.append(pre);
    copy.textContent='复制'+name;copy.disabled=!value;
    copy.onclick=async()=>{try{await navigator.clipboard.writeText(value);flashCopied(copy);note('已复制'+name);}catch{show('手动复制',value,false);}};
    meta.append(copy);
  }
  a.append(meta,pair);
  a.hidden=!pair.textContent.toLowerCase().includes($('find').value.trim().toLowerCase());
  return a;
}
function appendPage(r){
  const bottom=pages.scrollHeight-pages.clientHeight-pages.scrollTop<40;
  pages.append(pageRow(r));
  updateFindCount();
  if(bottom) pages.scrollTop=pages.scrollHeight;
  else $('latest').textContent='↓ '+(++unread)+' 条新消息';
}
function redraw(){
  pages.replaceChildren(...Array.from(entries.values(),pageRow));
  updateFindCount();
}
async function loadEarlier(){
  const first=entries.keys().next().value;
  if(!first || loadingPage || oldest) return;
  loadingPage=$('older').disabled=true;
  try {
    const {items}=await api('/api/history?before='+encodeURIComponent(first));
    const more=items.filter(r=>!entries.has(r.id));
    if(!more.length){oldest=true;$('older').textContent='已到最早';return;}
    const height=pages.scrollHeight, top=pages.scrollTop;
    const prior=Array.from(entries);
    entries.clear();
    for(const r of more)entries.set(r.id,readableReply(r));
    for(const [id,r] of prior)entries.set(id,r);
    pages.prepend(...more.map(pageRow));
    updateFindCount();
    pages.scrollTop=top+pages.scrollHeight-height;
    index=null;queueRender();
  } catch(e){note(e.message);}
  finally {loadingPage=false;$('older').disabled=oldest;}
}
$('older').onclick=loadEarlier;
pages.onscroll=()=>{
  if(reading && pages.scrollTop<30 && pages.scrollHeight>pages.clientHeight) loadEarlier();
  if(pages.scrollHeight-pages.scrollTop-pages.clientHeight<30){
    $('latest').textContent='到最新';unread=0;
  }
};
$('latest').onclick=()=>{pages.scrollTop=pages.scrollHeight;};
$('find').oninput=redraw;
$('find').onkeydown=e=>{
  if (e.key==='Escape' && $('find').value) {
    e.preventDefault();
    $('find').value='';
    redraw();
  }
};
window.addEventListener('keydown', e => {
  if (reading && !e.isComposing && (e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'f' && !document.querySelector('dialog[open]')) {
    e.preventDefault();
    $('find').focus();
    $('find').select();
  }
});
$('reading').onclick=()=>{
  reading=!reading;
  $('book').hidden=!reading;
  $('layout').hidden=reading;
  $('reading').textContent=reading?'返回终端':'双语阅读';
  $('reading').setAttribute('aria-pressed',String(reading));
  $('native').inert=$('mirror').inert=reading;
  if(reading) {
    if(looking) historyMode(false);
    term.blur();redraw();pages.scrollTop=pages.scrollHeight;pages.focus();
  } else input.focus();
  controls();
};
