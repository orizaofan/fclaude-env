"""Offline Studio UI regressions. Set CHROME_BIN if Chrome is outside PATH."""

import html as html_lib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


UI = Path(__file__).resolve().parents[2] / "scripts" / "airlock_ui.html"
CHROME = os.getenv("CHROME_BIN") or shutil.which("chromium") or shutil.which("google-chrome")
if not CHROME and os.name == "posix":
    app = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    if app.is_file():
        CHROME = str(app)

# Block external assets and replace network APIs before Studio initializes.
FIXTURE = """
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'">
<script>
window.onerror = message => parent.document.body.textContent = "ERROR " + message;
window.EventSource = class {};
const sent = [];
let delay = false, release;
window.fetch = async (url, options) => {
  if (!options) return {ok: false};
  const request = JSON.parse(options.body);
  if (url === '/api/send') sent.push(request);
  if (url === '/api/translate' && delay) await new Promise(resolve => release = resolve);
  return {ok: true, json: async () => ({translated_text: 'translated ' + request.text})};
};
function check(condition, label) {
  if (!condition) throw new Error(label);
}
</script>
"""


@unittest.skipUnless(CHROME, "Chrome or Chromium required for Studio DOM tests")
class StudioWebTests(unittest.TestCase):
    def run_browser(self, scenario, width=1280, console=False):
        html = UI.read_text(encoding="utf-8").replace("<head>", "<head>" + FIXTURE, 1)
        if console:
            # Load the actual terminal and fit addon in an isolated frame.
            root = UI.parent
            html = (root / "console.html").read_text().replace("<head>", "<head>" + FIXTURE, 1)
            for name, local in [("xterm.css", "vendor/xterm-5.5.0/xterm.css"),
                                ("style.css", "console.css")]:
                html = html.replace(f'<link rel="stylesheet" href="/console/{name}">',
                                    "<style>" + (root / local).read_text() + "</style>")
            html = html.replace('<script defer src="/console/app.js"></script>', '')
        shared = '<script>' + (UI.parent / "prism.js").read_text() + '</script>'
        html = html.replace('<script src="/console/prism.js"></script>', shared)
        html = html.replace('<script defer src="/console/prism.js"></script>', '')
        if console:
            html = html.replace('</body>', shared + '</body>')
        test = """
        <script>
        (async () => {
        """ + scenario + """
        })().then(() => parent.document.body.textContent = 'PASS',
                  err => parent.document.body.textContent = 'FAIL ' + err.message);
        </script>
        """
        with tempfile.TemporaryDirectory() as tmp:
            page = Path(tmp) / "studio.html"
            if console:
                for name, local in [("xterm.js", "vendor/xterm-5.5.0/xterm.js"),
                                    ("fit.js", "vendor/addon-fit-0.10.0/addon-fit.js")]:
                    html = html.replace(f'<script defer src="/console/{name}"></script>', '')
                    js = (root / local).read_text()
                    self.assertNotIn('</script', js.lower())
                    html = html.replace('</body>', f'<script>{js}\n</script></body>')
                html = html.replace('</body>', '<script>' + (root / "console.js").read_text() + '</script></body>')
            # Chrome enforces a minimum window width. Size the app frame independently.
            src = html_lib.escape(html.replace("</body>", test + "</body>"))
            page.write_text(f'<body><iframe width="{width}" height="800" srcdoc="{src}"></iframe></body>',
                            encoding="utf-8")
            run = subprocess.run([
                CHROME, "--headless", "--window-size=1440,960", "--no-first-run", "--disable-background-networking",
                "--disable-sync", "--user-data-dir=" + tmp + "/profile", "--dump-dom", page.as_uri(),
            ], capture_output=True, text=True, timeout=25, check=True)
            body = run.stdout.partition("<body>")[2].partition("</body>")[0].strip()
            self.assertEqual(body[:150], "PASS")

    def test_prism_names_and_navigation(self):
        self.run_browser("""
          check(document.querySelector('.logo').innerText.includes('Prism 棱镜'), 'brand');
          for (const [tab, title] of [['ops','Prism Sandbox'], ['tui','Prism Terminal'], ['mirror','Prism Mirror']]) {
            document.querySelector('[data-tab="'+tab+'"]').click();
            check(document.title.includes(title) && document.title.includes('棱镜'), tab);
          }
          check(document.querySelector('a[href="/console"]'), 'console link');
        """)
        self.run_browser("""
          check(document.title==='棱镜控制台 · Prism Console', 'console title');
          check(document.querySelector('header a[href="/"]').innerText.includes('Prism 棱镜'), 'mirror link');
          check(document.body.scrollWidth<=innerWidth, 'mobile overflow');
        """, width=390, console=True)

    def test_session_actions_and_status_preserve_draft_in_both_views(self):
        for console in (False, True):
            self.run_browser("""
              const select=document.getElementById('sessions');
              const choice=value=>select.querySelector('option[value="'+value+'"]');
              const field=document.querySelector('#prompt, #input-text');
              field.value='不应发送';
              const current={id:'main',name:'测试',protected:true,status:'running'};
              const calls=[];
              window.fetch=async(url,opts)=>{
                if(opts) calls.push(JSON.parse(opts.body).op);
                return {ok:true,json:async()=>({items:[current],name:'测试',challenge:'fixture'})};
              };
              const tick=async()=>{for(let i=0;i<25;i++) await Promise.resolve()};
              async function refreshList(){
                await tick();window.dispatchEvent(new Event('focus'));await tick();
              }
              await refreshList();
              check(choice('main').text.includes('运行中')&&!choice('close')&&!choice('delete'),'primary lock');
              current.protected=false;current.status='busy';await refreshList();
              check(choice('close').disabled && choice('delete').disabled,'busy');
              current.status='running';await refreshList();
              window.confirm=()=>false;
              select.value='close';await select.onchange();
              check(!calls.length,'cancel close');
              current.status='closed';await refreshList();
              check(choice('restore') && !choice('delete').disabled,'closed actions');
              window.confirm=()=>true;window.prompt=()=>'wrong';window.alert=()=>{};
              select.value='delete';await select.onchange();
              check(calls.join()==='prepare_delete' && field.value==='不应发送','second confirmation');
            """, console=console)

    def test_theme_persists_and_updates_the_existing_terminal(self):
        for console in (False, True):
            self.run_browser("""
              const field=document.querySelector('#prompt, #input-text');
              const btn=document.getElementById('btn-theme');
              const root=document.documentElement;
              const native=document.getElementById('terminal');
              const previous=native && term;
              field.value='保留草稿';
              btn.click();
              check(root.dataset.theme==='light' && localStorage.getItem('fclaude_theme')==='light','save light');
              check(getComputedStyle(root).colorScheme==='light','native controls');
              check(document.body.scrollWidth<=innerWidth,'phone width');
              if(native) {
                check(term===previous && term.options.theme.background==='#ffffff','live light terminal');
                check(term.options.minimumContrastRatio>=4.5,'ANSI contrast');
              } else {
                check(getComputedStyle(document.querySelector('.tui-screen')).backgroundColor==='rgb(243, 245, 248)','terminal preview');
              }
              localStorage.setItem('fclaude_theme','dark');
              window.dispatchEvent(new StorageEvent('storage',{key:'fclaude_theme'}));
              check(root.dataset.theme==='dark' && field.value==='保留草稿' && !sent.length,'tab sync preserves draft');
              if(native) check(term===previous && term.options.theme.background==='#0d1015','live dark terminal');
            """, width=390, console=console)

    def test_prism_clipboard_stages_only_and_progress_is_ephemeral(self):
        for console in (True, False):
            self.run_browser(r"""
              const area=document.getElementById('prompt')||document.getElementById('input-text');
              const calls=[];
              window.fetch=async(url,opts)=>{
                if(url==='/api/image') {
                  calls.push(JSON.parse(opts.body).png);
                  return {ok:true,json:async()=>({marker:'[截图:1122334455667788]'})};
                }
                return {ok:false};
              };
              window.FileReader=class {
                readAsDataURL(file){
                  this.result='data:image/png;base64,cG5n';
                  queueMicrotask(()=>this.onload());
                }
              };
              const dt=new DataTransfer();
              dt.items.add(new File(['png'],'shot.png',{type:'image/png'}));
              const paste=new ClipboardEvent('paste',{clipboardData:dt,bubbles:true,cancelable:true});
              area.dispatchEvent(paste);
              check(paste.defaultPrevented && Prism.busy(),'staging');
              for(let i=0;i<30 && Prism.busy();i++) await Promise.resolve();
              check(calls.length===1 && area.value.includes('[截图:') && !sent.length,'unsent screenshot');
              const progress=document.getElementById('stream-text');
              const part={kind:'translation_progress',translated_text:'<b>draft</b>',target_lang:'en'};
              check(Prism.consume(part) && !progress.hidden && !progress.querySelector('b'),'escaped preview');
              Prism.consume({...part,translated_text:''});
              check(progress.hidden && !progress.textContent,'cleared');
              check(!Prism.consume({kind:'model_final'}),'final history');
              check(document.body.scrollWidth<=innerWidth,'compact layout');
            """, width=390, console=console)

    def test_console_paragraph_reflow_and_tool_boundaries(self):
        self.run_browser(r"""
          const body = 'An exact paragraph from the original response with several wrapped lines.';
          const record = {kind:'model_final',status:'ok',id:'a',
            original_text:'# Title\n\n' + body + '\n\nClosing remarks.',
            translated_text:'标题\n\n这是历史中的完整段落。\n\n结束语。'};
          const index = buildIndex([record]);
          const lines = ['  lost beginning', '', '  '+body.slice(0,38),body.slice(38),'','● Bash(cmd)',
            '  ⎿ output','','  '+body,'','❯ next'];
          const m = mirrorRows(lines,40,index);
          check(m.out.length === lines.length && m.out[2].includes('完整段落'), 'reflowed paragraph');
          check(m.replies[2]===record && m.out[8]===lines[8], 'tool attribution');
          check(m.out[0]===lines[0] && m.out[10]===lines[10], 'damaged neighbor');
          const full = mirrorRows(['● Title','','  '+body,'','  Closing remarks.'],90,index);
          check(full.out[0]==='● 标题' && full.out[2].includes('完整段落') && full.out[4]==='  结束语。','alignment');
          const other={...record,original_text:'Different\n\n'+body,translated_text:'不同\n\n冲突'};
          check(!mirrorRows(lines,40,buildIndex([record,other])).colors[2],'ambiguous');
          check(!mirrorRows(lines,40,buildIndex([{...record,translated_text:'缺少分段'}])).colors[2],'unpaired');
          check(!mirrorRows(['  '+body.slice(0,44)],80,index).colors[0],'partial text');
          check(!mirrorRows(['  '+body],80,buildIndex([{...record,status:'error'}])).colors[0],'failed translation');
        """, console=True)

    def test_rendered_link_labels_and_wrapped_japanese_emphasis(self):
        self.run_browser(r"""
          const labels=['Franceinfo','Al Jazeera','The Guardian','BBC Science & Environment'];
          const links=labels.map((x,i)=>'['+x+'](https://example.org/news_(asia)/'+i+')');
          const sources='**Additional sources consulted:** '+links.slice(0,3).join(', ')+', and '+links[3]+'.';
          const jp='**参照した追加の情報源：** '+links.join('、')+'。';
          const note='These items are based on retrieved publisher headlines and summaries.';
          const translated='これらの記事は、取得した各出版社の見出しと要約に基づいています。';
          const record={kind:'model_final',status:'ok',id:'links',
            original_text:['Intro','---',sources,'*'+note+'*'].join('\n\n'),
            translated_text:['冒頭','---',jp,'*'+translated+'*'].join('\n\n')};
          const lines=['  ---','','  Additional sources consulted: Franceinfo, Al Jazeera, The Guardian, and BBC Science &',
            '  Environment.','','  '+note.slice(0,48),'  '+note.slice(48),'','✻ Cogitated for 1m','❯ next'];
          const m=mirrorRows(lines,64,buildIndex([record]));
          check(m.out.length===lines.length && m.out[2].includes('参照した追加の情報源'),'translated source label');
          check(m.replies[2]===record && m.replies[5]===record,'record attribution');
          check(!/https:|\*|\]\(|… F8/.test(m.out.join('')) && m.out[9]===lines[9],'hidden markup, stable rows');
          check(m.styles[2].some(x=>x.tag==='strong') && m.styles[5][0].tag==='em' && m.styles[6][0].tag==='em','styled wraps');
          check(mirrorMarkup('Use `[x](https://example.org)` and a*b*c, a**b**c.').text==='Use [x](https://example.org) and a*b*c, a**b**c.','code and math');
          const other={...record,original_text:record.original_text.replaceAll('example.org','example.net'),
            translated_text:record.translated_text.replace('情報源','資料')};
          check(!mirrorRows(lines,64,buildIndex([record,other])).colors[2],'ambiguous labels');
          check(!mirrorRows(['● Bash(cmd)','  ⎿  output','',...lines.slice(2)],64,buildIndex([record])).colors[3],'protected tool');
          const raw=record.translated_text;
          remember(record);
          screenText.textContent=lines.join('\n');
          paintMirror();
          check(mirror.querySelector('strong')?.textContent==='参照した追加の情報源：','bold heading');
          check(mirror.querySelectorAll('.source-label').length>=4,'link labels');
          check(mirror.querySelector('em') && !mirror.querySelector('a') && record.translated_text===raw,'safe, original Markdown preserved');
        """,console=True)

    def test_quoted_translation_and_nested_news_links(self):
        self.run_browser(r"""
          const title='A long article about recent events in Asia';
          const link='[CNA](https://news.example/report)';
          const translated='**亚洲新闻**\n\n*详见 '+link+'。*';
          const source='**'+title+'**\n\n*See '+link+' for details.*';
          const record={id:'r',kind:'model_final',status:'ok',
            original_text:source,translated_text:JSON.stringify(translated)};
          remember(record);
          screenText.textContent='● '+title+'\n\n  See CNA for details.';
          paintMirror();
          check(mirror.textContent==='● 亚洲新闻\n\n  详见 CNA。','decoded paragraphs');
          check(mirror.querySelector('em.source-label')?.textContent==='CNA','link inside emphasis');
          check(entries.get('r').translated_text===translated,'reader keeps Markdown');
          check(record.translated_text===JSON.stringify(translated),'raw input remains unchanged');
        """,console=True)

    def test_cropped_news_paragraph_and_heading_alignment(self):
        self.run_browser(r"""
          const tail='part of the original paragraph.';
          const ref='Additional references: BBC News, NASA Science and UN News';
          const record={kind:'model_final',status:'ok',
            original_text:'# Report\n**Today**\n\nFirst '+tail+'\n\n**'+ref+'**',
            translated_text:'# 简报\n**今天**\n\n这是段落的末尾。\n\n**其他参考资料**'};
          const table=buildIndex([record]);
          const rows=['  '+tail,'','  '+ref];
          const m=mirrorRows(rows,80,table);
          check(m.out[0]==='  这是段落的末尾。'&&m.out[2]==='  其他参考资料','exact adjacent block');
          check(!mirrorRows(rows.slice(0,1),80,table).colors[0],'no isolated suffix');
          check(!mirrorRows(['  ⎿  output','',...rows],80,table).colors[2],'no tool translation');
          const other={...record,original_text:record.original_text.replace('First','Second')};
          check(!mirrorRows(rows,80,buildIndex([record,other])).colors[0],'ambiguous context');
          const all=mirrorRows(['● Report','','  Today','','  First '+tail,'','  '+ref],80,table);
          check(all.out[2]==='  今天' && all.out[6]==='  其他参考资料','heading spacing');
        """,console=True)

    def test_cropped_two_block_context(self):
        self.run_browser(r"""
          const anchor='Additional references from several independent publishers with full links';
          const sample={kind:'model_final',status:'ok',
            original_text:'重要的觀測依據。\n\n---\n\n參考來源\n\n檢索過程\n\n'+anchor,
            translated_text:'重要的观测依据。\n\n---\n\n参考来源\n\n检索过程\n\n参考资料'};
          const view=['  的觀測依據。','','  ---','','  參考來源','','  檢索過程','','  '+anchor];
          check(mirrorRows(view,80,buildIndex([sample])).out[0]==='  重要的观测依据。','cropped Chinese suffix');
          check(!mirrorRows(view.slice(0,-1),80,buildIndex([sample])).colors[0],'incomplete Chinese context');
          for (const middle of ['---','A short description of the verification limits.']) {
            const record={kind:'model_final',status:'ok',
              original_text:'News before the agreement expires\n\n'+middle+'\n\n'+anchor,
              translated_text:'停火协议到期\n\n'+(middle==='---'?'---':'核实范围')+'\n\n参考来源'};
            const first=middle==='---'?'  agreement expires':'  expires';
            const lines=[first,'','  '+middle,'','  '+anchor];
            const table=buildIndex([record]);
            const m=mirrorRows(lines,80,table);
            check(m.out[0]==='  停火协议到期','translated clipped paragraph');
            if (middle==='---') check(m.out[2]==='  ---','kept divider');
            check(!mirrorRows(lines.slice(0,-1),80,table).colors[0],'incomplete context');
            check(!mirrorRows([first,'','  ⎿  output','',lines[4]],80,table).colors[0],'tool boundary');
            const other={...record,original_text:record.original_text.replace('News','Report')};
            check(!mirrorRows(lines,80,buildIndex([record,other])).colors[0],'ambiguous context');
          }
        """,console=True)

    def test_repeated_heading_between_two_long_paragraphs(self):
        self.run_browser(r"""
          const src=['科學意義','This is the complete first paragraph for this specific news article.',
            '仍不確定之處','This is a separate paragraph describing remaining uncertainty.','科學意義','Other content.'];
          const dst=['科学意义','第一项研究','仍不确定之处','研究限制','科学意义','其他内容。'];
          const table=buildIndex([{kind:'model_final',status:'ok',original_text:src.join('\n\n'),
            translated_text:dst.join('\n\n')}]);
          const lines=src.slice(0,4).map(s=>'  '+s).join('\n\n').split('\n');
          check(mirrorRows(lines,90,table).out[0]==='  科学意义','repeated heading');
          check(!mirrorRows(lines.slice(0,-1),90,table).colors[0],'missing paragraph');
          lines[4]='  ⎿  tool result';
          check(!mirrorRows(lines,90,table).colors[0],'tool boundary');
        """,console=True)

    def test_console_reconnect_never_replays_input(self):
        self.run_browser(r"""
          const calls=[];
          const current={tmux_attached:true,tmux_session:'old',sandbox_running:true};
          let stream;
          window.fetch=async (url,options)=>{
            const body=options.body ? JSON.parse(options.body) : {};
            calls.push(body.op||url);
            if(body.op==='open'){
              const data=new ReadableStream({start(c){stream=c;
                c.enqueue(new TextEncoder().encode('{"id":"viewer","output":"T0s="}\n'));}});
              return new Response(data);
            }
            return {ok:true,json:async()=>current};
          };
          const flush=async()=>{for(let i=0;i<40;i++)await Promise.resolve();};
          status=current;
          input.value='unsent draft';
          attach(false);await flush();
          check(live(),'initial attach');
          enqueue({op:'input',text:'x'});
          enqueue({op:'input',text:'y'});
          lost(session, Error('offline'));
          check(retryTimer&&!live(),'not scheduled');
          clearTimeout(retryTimer);
          attach(true);await flush();
          check(live()&&input.value==='unsent draft','lost draft');
          check(calls.filter(x=>x==='input').length===1,'replayed key');
          check(!calls.includes('/api/send')&&!calls.includes('/api/tmux-ensure'),'sent or started');
          stream.close();await flush();
          check(retryTimer,'EOF did not retry');
          $('connect').click();
          check(!retryTimer&&!session,'manual stop ignored');
          recoverSession='old';current.tmux_session='other';
          attach(true);await flush();
          check(!retryTimer&&!session&&calls.filter(x=>x==='open').length===2,'wrong session');
          window.fetch=async()=>({ok:false,status:401});
          attach(true);await flush();
          check(!retryTimer&&!session,'retry after auth error');
        """, console=True)

    def test_scrollable_history_and_new_reply_while_reading(self):
        self.run_browser("""
          for (let i=0; i<30; i++) {
            appendEntry({id:String(i), kind:i%2?'model_final':'user_inbound',
              original_text:'question '+i, translated_text:'长回答 '.repeat(i%2?400:1)});
          }
          check(feedEl.scrollHeight > 3 * feedEl.clientHeight, 'history squeezed into viewport');
          for (const card of feedEl.querySelectorAll('.card')) {
            check(card.scrollHeight <= card.clientHeight + 1, 'message clipped');
          }
          check(isNearBottom(), 'initial history missed latest message');
          feedEl.scrollTop = 15;
          appendEntry({id:'last', kind:'model_final', original_text:'new', translated_text:'新回复'});
          check(feedEl.scrollTop === 15 && state.unreadCount === 1, 'lost reading position');
          $('btn-jump-bottom').click();
          check(isNearBottom() && !state.unreadCount, 'jump to latest failed');
          $('search-input').value = '新回复';
          $('search-input').dispatchEvent(new Event('input'));
          check(feedEl.querySelectorAll('.card:not(.hidden)').length === 1, 'wrong search results');
          const card = feedEl.querySelector('.card:not(.hidden)');
          card.querySelector('.btn-more').click();
          check(card.querySelector('.btn-retranslate').offsetHeight, 'actions inaccessible');
          card.querySelector('.btn-focus').click();
          check($('modal-body').textContent.trim() === '新回复', 'reader lost selected reply');
        """)

    def test_mobile_mirror_layout_and_original_fallback(self):
        self.run_browser("""
          appendEntry({id:'m',kind:'model_final', status:'error',
                       original_text:'source'.repeat(90), error:'translation offline'});
          check(innerWidth <= 480, 'mobile width not applied');
          const card = feedEl.querySelector('.card');
          check(feedEl.clientHeight > innerHeight * .45, 'too little reading space');
          check(document.body.scrollWidth <= innerWidth && feedEl.scrollWidth <= feedEl.clientWidth,
                'horizontal overflow');
          check($('btn-send').getBoundingClientRect().right <= innerWidth, 'send off screen');
          $('btn-layout').click();
          check(card.innerText.includes('source') && card.innerText.includes('translation offline'),
                'translation-only view lost original on error');
          $('btn-layout').click();
          check(card.innerText.split('source').length === 91, 'original duplicated');
          $('shortcuts').click();
          check(document.querySelector('footer [data-key]').offsetHeight, 'hidden shortcut');
        """, width=390)

    def test_preview_is_bound_to_draft_and_language(self):
        self.run_browser("""
          appendEntry({kind:'user_inbound', id:'fixture', original_text:'B', translated_text:'translated B'});
          inputEl.value = 'A';
          await doPreview();
          check(previewBox.classList.contains('active'), 'missing preview');
          document.querySelector('.btn-reuse').click();
          check(inputEl.value === 'B' && !previewText.value, 'reuse kept old preview');
          await $('btn-send-preview').onclick();
          check(!sent.length, 'stale preview submitted');

          delay = true;
          const slow = doPreview();
          inputEl.value = 'C';
          inputEl.dispatchEvent(new Event('input'));
          delay = false;
          await doPreview();
          release();
          await slow;
          check(previewText.value === 'translated C', 'late result overwrote newer preview');
          selSb.value = 'ja-JP';
          await selSb.onchange();
          check(!previewBox.classList.contains('active'), 'language change retained preview');
          await doPreview();
          previewText.value = 'edited C';
          await $('btn-send-preview').onclick();
          check(sent.length === 1 && sent[0].text === 'C' && sent[0].translated_text === 'edited C'
                && sent[0].sandbox_language === 'ja-JP', 'wrong confirmed pair');
        """)

    def test_reader_distinguishes_untranslated_and_translated_replies(self):
        self.run_browser("""
          const entry = {kind:'model_final', original_text:'original', target_lang:'zh-CN'};
          const toggle = $('btn-modal-toggle-lang');
          for (const status of ['error', 'unconfigured', 'ok']) {
            openReaderModal({...entry, status});
            check($('modal-title').textContent.includes('原文'), 'wrong fallback label');
            check($('modal-body').textContent.trim() === 'original', 'missing original');
            check(getComputedStyle(toggle).display === 'none', 'invalid toggle visible');
          }
          openReaderModal({...entry, status:'ok', translated_text:'translated'});
          check(getComputedStyle(toggle).display !== 'none', 'toggle still hidden');
          check($('modal-body').textContent.trim() === 'translated', 'missing translation');
          toggle.click();
          check($('modal-body').textContent.trim() === 'original', 'cannot switch back');
        """)

    def test_mirror_repeat_and_edited_submission(self):
        self.run_browser(r"""
          inputEl.value='draft';
          inputEl.dispatchEvent(new Event('input'));
          const enter=meta=>inputEl.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',metaKey:meta}));
          delay=true;
          const waiting=doPreview();
          enter(false);enter(true);
          check(!sent.length,'preview leaked');
          release();await waiting;
          previewText.value='manual edit';previewText.dispatchEvent(new Event('input'));
          enter(true);
          check(!sent.length,'preview shortcut sent');
          enter(false);enter(false);
          check(!sent.length,'plain Enter should only reopen preview');
          document.querySelector('.prism-sheet .primary').click();
          $('btn-send-preview').click();
          check(sent.length===1 && sent[0].translated_text==='manual edit','repeat or lost edits');
          check(/^[a-f0-9]{32}$/.test(sent[0].request_id),'missing receipt');
        """)

    def test_console_workbench_preserves_connection_and_draft(self):
        self.run_browser(r"""
          session={id:'demo',abort:new AbortController()};status={sandbox_language:'en-US'};
          input.value='unsent';input.oninput();
          const s=session;
          $('reading').click();
          check(reading && term.options.disableStdin,'terminal still accepting keys');
          remember({kind:'model_final',ts:10,id:'recent',original_text:'new answer',translated_text:'新的'});
          check(pages.innerText.includes('新的'),'live reading');
          $('find').value='hidden';$('find').oninput();
          check(pages.querySelector('article').hidden,'filter');
          $('reading').click();
          check(s===session && input.value==='unsent' && !reading,'lost connection or draft');
          setRatio(99);check(ratio===70,'invalid ratio');
          split.ondblclick();check(ratio===50,'reset ratio');
          session=null;
        """,console=True)

    def test_console_previews_and_focus(self):
        self.run_browser(r"""
          session={id:'demo',abort:new AbortController()};status={sandbox_language:'en-US'};
          input.value='test';input.oninput();delay=true;
          const waiting=$('preview').onclick();
          function enter(){input.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter'}));}
          enter();check(!sent.length,'sent during preview');
          release();await waiting;
          const sheet=document.querySelector('.prism-sheet');
          const edited=sheet.querySelector('textarea');
          edited.value='edited';edited.dispatchEvent(new Event('input'));
          enter();enter();
          check(!sent.length && sheet.open,'sent without confirmation');
          sheet.querySelector('.primary').click();
          $('send').click();
          check(sent.length===1 && sent[0].translated_text==='edited','repeat or stale');
          input.focus();
          await historyMode(true);
          await historyMode(false);
          check(document.activeElement===input,'focus stolen');
          session=null;
        """,console=True)

    def test_console_scroll_hold_and_append_older(self):
        self.run_browser(r"""
          let n=200;
          window.fetch=async()=>({ok:true,json:async()=>({attached:true,
            screen:Array.from({length:n},(_,i)=>'line '+i).join('\n')})});
          await snapshot();
          screenText.scrollTop=90;
          n++;await snapshot();
          check(Math.abs(screenText.scrollTop-90)<2,'jumped to bottom');
          remember({id:'second',kind:'model_final',ts:2,original_text:'second'});
          window.fetch=async()=>({ok:true,json:async()=>({items:[{id:'first',kind:'model_final',ts:1,original_text:'first'}]})});
          $('reading').click();await loadEarlier();
          check([...entries.keys()].join()==='first,second','order');
          check(pages.firstChild.textContent.includes('first'),'older reply missing');
        """,console=True)

    def test_session_picker_and_attachment_removal(self):
        for console in (True,False):
            self.run_browser(r"""
              const area=document.querySelector('#prompt,#input-text');
              const menu=document.querySelector('.prism-picker');
              window.fetch=async()=>({ok:true,json:async()=>({items:[
                {id:'main',name:'主会话',status:'running',protected:true},
                {id:'other',name:'翻译',unread:2,pinned:true,status:'closed'}]})});
              for(let i=0;i<20;i++)await Promise.resolve();
              document.querySelector('.prism-switch').click();
              for(let i=0;i<20;i++)await Promise.resolve();
              check(menu.querySelector('section').firstChild.innerText.includes('2 未读'),'unread');
              const query=menu.querySelector('input');
              query.value='主';query.oninput();
              check(menu.querySelectorAll('section div').length===1,'filter');
              menu.close();
              area.value='草稿 [截图:1122334455667788]';
              area.dispatchEvent(new Event('input'));
              document.querySelector('.prism-files button').click();
              check(area.value.trim()==='草稿' && !sent.length,'removal');
            """,console=console)

    def test_session_reply_language_is_updated_before_the_next_send(self):
        for console in (True,False):
            self.run_browser(r"""
              const original={sandbox_language:'en-US',mirror_language:'zh-CN'};
              let posted;
              window.fetch=async (url,opts)=>{
                if (url.startsWith('/api/config')) posted=JSON.parse(opts.body);
                return {ok:true,json:async()=>url.startsWith('/api/config')?posted:original};
              };
              document.querySelector('.prism-launch').click();
              await [...document.querySelectorAll('.choices button')].find(b=>b.textContent.includes('语言')).onclick();
              const dialog=document.querySelector('.prism-languages');
              check(dialog.open && dialog.innerText.includes('回复语言'),'missing language selection');
              dialog.querySelector('select').value='ja-JP';
              await dialog.querySelector('button.primary').onclick();
              check(posted.sandbox_language==='ja-JP' && posted.mirror_language==='zh-CN','wrong preference');
              const lang=document.querySelector('#sel-sb-lang')?.value || status.sandbox_language;
              check(lang==='ja-JP' && !dialog.open,'stale send language');
              check(!sent.length,'changed language by submitting a message');
            """,console=console)

    def test_commands_fullscreen_and_escape(self):
        for console in (True,False):
            self.run_browser(r"""
              const area=document.querySelector('#prompt,#input-text');
              const sheet=document.querySelector('.prism-sheet');
              const palette=document.querySelector('.prism-commands');
              const edit=sheet.querySelector('textarea'), q=palette.querySelector('input');
              document.querySelector('.prism-launch').click();
              q.value='无此命令';q.oninput();
              check(palette.innerText.includes('没有匹配'),'no empty state');
              q.value='全屏编辑';q.oninput();
              const enter=new KeyboardEvent('keydown',{key:'Enter',cancelable:true});
              q.dispatchEvent(enter);
              check(enter.defaultPrevented,'Enter can reopen the launcher');
              check(sheet.open && document.activeElement===edit,'no keyboard focus');
              edit.value='草稿\n下一行';edit.dispatchEvent(new Event('input'));
              sheet.dispatchEvent(new Event('cancel',{cancelable:true}));
              check(!sheet.open && area.value==='草稿\n下一行' && !edit.value && !sent.length,'draft lost');
              window.dispatchEvent(new CustomEvent('prism-layout',{detail:'original'}));
              check(document.body.dataset.layout==='original','original layout');
              window.dispatchEvent(new CustomEvent('prism-layout',{detail:'stack'}));
              check(document.body.dataset.layout==='stack','stack layout');
              check(document.body.scrollWidth<=innerWidth,'narrow overflow');
            """,width=390,console=console)

    def test_upload_queue_survives_sheet_changes_and_preserves_new_text(self):
        for console in (True,False):
            self.run_browser(r"""
              const area=document.querySelector('#prompt,#input-text');
              const sheet=document.querySelector('.prism-sheet'), edit=sheet.querySelector('textarea');
              let n=0, release;
              const ready=new Promise(ok=>release=ok);
              window.FileReader=class { readAsDataURL(){this.result='data:,YQ==';this.onload();} };
              window.fetch=async url=>{
                if(url!=='/api/image')return {ok:false};
                n++;
                await ready;
                return {ok:true,json:async()=>({marker:'[截图:'+String(n).repeat(16)+']'})};
              };
              function paste(target){
                const dt=new DataTransfer();
                dt.items.add(new File(['image'],'shot.png',{type:'image/png'}));
                target.dispatchEvent(new ClipboardEvent('paste',{clipboardData:dt,bubbles:true,cancelable:true}));
              }
              paste(area);
              document.querySelector('.prism-launch').click();
              document.querySelector('.prism-commands .choices button').click();
              check(sheet.open && sheet.querySelector('.prism-files').textContent.includes('正在暂存'),'no upload status');
              paste(edit);
              edit.value='test';edit.select();edit.dispatchEvent(new Event('input'));
              check(sheet.querySelector('.primary').disabled,'premature submission');
              sheet.dispatchEvent(new Event('cancel',{cancelable:true}));
              release();
              for(let i=0;i<60 && Prism.busy();i++)await Promise.resolve();
              check(!Prism.busy() && n===2 && area.value==='test[截图:1111111111111111] [截图:2222222222222222] ','lost or reordered');
              check(!edit.value && !sent.length && document.body.scrollWidth<=innerWidth,'stale or overflow');
            """,width=390,console=console)

    def test_notification_diagnostic_is_separate_from_preference(self):
        for console in (True,False):
            self.run_browser(r"""
              const calls=[];
              window.Notification=class {
                static permission='denied';
                constructor(title,opts){calls.push([title,opts.body]);}
              };
              async function test(){
                document.querySelector('.prism-launch').click();
                const q=document.querySelector('.prism-commands input');
                q.value='测试系统通知';q.oninput();
                document.querySelector('.prism-commands .choices button').click();
                for(let i=0;i<8;i++)await Promise.resolve();
              }
              await test();
              check(!calls.length && document.querySelector('.prism-alert').textContent.includes('未允许'),'denied');
              Notification.permission='granted';
              await test();
              check(calls.length===1 && calls[0][1]==='测试通知' && !sessionStorage.getItem('prism.notify'),'test only');
            """,width=390,console=console)

    def test_background_status_alerts(self):
        self.run_browser(r"""
           const items=[{name:'主会话',id:'main',status:'running'},{name:'研究',id:'other',status:'running'}];
           window.fetch=async()=>({ok:true,json:async()=>({items:structuredClone(items)})});
           async function load(){
             window.dispatchEvent(new Event('focus'));
             for(let i=0;i<20;i++)await Promise.resolve();
           }
           await load();await load();
           const notice=document.querySelector('.prism-alert');
           check(notice.hidden,'historical notification');
           items[1].reply='1';items[1].unread=2;
           await load();
           check(notice.textContent==='研究 · 回复完成','completion');
           check(document.querySelector('.prism-switch').textContent.includes('2'),'unread');
           items[1].attention=true;await load();
           check(notice.textContent==='研究 · 等待授权','attention');
           items[1].reply='2';items[1].failed=true;await load();
           check(notice.textContent==='研究 · 翻译失败','error');
        """,console=True)

    def test_reading_empty_search_and_hidden_keys(self):
        self.run_browser(r"""
          $('reading').click();$('find').value='not found';$('find').oninput();
          check($('keys').hidden && $('layout').hidden,'terminal actions');
          check(getComputedStyle(pages,'::after').content.includes('没有匹配'),'empty query');
          $('reading').click();check(!$('keys').hidden,'keys not restored');
        """,console=True)

    def test_mirror_reader_navigation_zoom_and_search_ergonomics(self):
        self.run_browser(r"""
          appendEntry({id:'r1',kind:'model_final',status:'ok',original_text:'alpha',translated_text:'第一条回复'});
          appendEntry({id:'r2',kind:'model_final',status:'ok',original_text:'beta',translated_text:'第二条回复'});
          $('search-input').value='第一条';
          $('search-input').dispatchEvent(new Event('input'));
          check($('search-count').textContent==='1 / 2','search count');
          $('search-input').dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true,cancelable:true}));
          check(!$('search-input').value && !$('search-count').textContent,'esc clears search');
          const firstFocus=feedEl.querySelector('.card .btn-focus');
          firstFocus.click();
          check($('modal-pos').textContent==='1 / 2' && $('btn-modal-prev').disabled && !$('btn-modal-next').disabled,'reader nav init');
          document.dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowRight',bubbles:true,cancelable:true}));
          check($('modal-body').textContent.trim()==='第二条回复' && $('modal-pos').textContent==='2 / 2','reader arrow next');
          $('btn-modal-prev').click();
          check($('modal-body').textContent.trim()==='第一条回复','reader prev button');
          const before=parseFloat(getComputedStyle($('modal-body')).getPropertyValue('--reader-size'));
          $('btn-modal-font-up').click();
          const after=parseFloat(getComputedStyle($('modal-body')).getPropertyValue('--reader-size'));
          check(after===before+1 && localStorage.getItem('fclaude_reader_font')===String(after),'reader font zoom');
        """)

    def test_session_picker_enter_on_no_match(self):
        for console in (True, False):
            self.run_browser("""
              document.querySelector('.prism-switch').click();
              const picker=document.querySelector('.prism-picker'), q=picker.querySelector('input');
              q.value='no-such-session';q.oninput();
              check(picker.querySelector('.prism-empty'),'missing empty state');
              const enter=new KeyboardEvent('keydown',{key:'Enter',cancelable:true});
              q.onkeydown(enter);
              check(enter.defaultPrevented && picker.open && document.activeElement===q,'empty search submitted');
            """, console=console)

    def test_drop_batch_selection_and_limit(self):
        for console in (True, False):
            self.run_browser(r"""
              const area=document.querySelector('#prompt,#input-text');
              const notices=[];
              let n=0;
              window.alert=msg=>notices.push(msg);
              const marker=i=>'[截图:'+String(i).repeat(16)+'] ';
              window.fetch=async url=>url==='/api/image'?{ok:true,json:async()=>({marker:marker(++n).trim()})}:{ok:false};
              window.FileReader=class { readAsDataURL(){this.result='data:,YQ==';this.onload();} };
              async function drop(target,count){
                const dt=new DataTransfer();
                for(let i=0;i<count;i++)dt.items.add(new File(['png'],i+'.png',{type:'image/png'}));
                const ev=new DragEvent('drop',{bubbles:true,cancelable:true,dataTransfer:dt});
                target.dispatchEvent(ev);
                check(ev.defaultPrevented,'default drop');
                for(let i=0;i<120 && Prism.busy();i++)await Promise.resolve();
                check(!Prism.busy() && !sent.length,'staging only');
              }
              area.value='甲选区乙';area.dispatchEvent(new Event('input'));area.setSelectionRange(1,3);
              await drop(area,2);
              check(area.value==='甲'+marker(1)+marker(2)+'乙' && !notices.length,'contiguous markers');
              document.querySelector('.prism-launch').click();
              document.querySelector('.prism-commands .choices button').click();
              const edit=document.querySelector('.prism-sheet textarea');
              const prior=area.value;edit.setSelectionRange(0,0);
              await drop(edit,3);
              check(notices.length===1 && n===4 && edit.value===marker(3)+marker(4)+prior
                    && edit.value===area.value && edit.value.endsWith('乙'),'remaining capacity');
              edit.value='甲乙';edit.dispatchEvent(new Event('input'));edit.setSelectionRange(1,1);
              await drop(edit,5);
              check(notices.length===2 && notices[1].includes('跳过 1 张') && n===8 && area.value==='甲'+[5,6,7,8].map(marker).join('')+'乙','five images');
            """, console=console)

    def test_reader_fallback_is_per_reply(self):
        self.run_browser("""
          appendEntry({id:'a',kind:'model_final',status:'ok',original_text:'alpha',translated_text:'一'});
          appendEntry({id:'b',kind:'model_final',status:'error',original_text:'beta'});
          appendEntry({id:'c',kind:'model_final',status:'ok',original_text:'gamma',translated_text:'三'});
          feedEl.querySelector('.btn-focus').click();
          const body=()=>$('modal-body').textContent.trim();
          const next=()=>$('btn-modal-next').click(), prev=()=>$('btn-modal-prev').click();
          next();
          check(body()==='beta' && $('btn-modal-toggle-lang').hidden,'fallback');
          let copied;
          Object.defineProperty(navigator,'clipboard',{value:{writeText:async text=>{copied=text;}}});
          $('btn-modal-copy').click();
          check(copied==='beta','copy fallback original');
          next();
          $('btn-modal-copy').click();
          check(body()==='三' && copied==='三','fallback changed preference');
          $('btn-modal-toggle-lang').click();prev();prev();
          check(body()==='alpha','explicit original preference lost');
          $('btn-modal-close').click();
          feedEl.querySelectorAll('.btn-focus')[1].click();next();
          check(body()==='三','opened on failed reply');
        """)

    def test_reader_live_navigation_preserves_scroll(self):
        self.run_browser("""
          appendEntry({id:'a',kind:'model_final',status:'ok',original_text:'start',translated_text:'长文 '.repeat(3000)});
          feedEl.querySelector('.btn-focus').click();
          const body=$('modal-body'), next=$('btn-modal-next');
          body.scrollTop=100;
          const top=body.scrollTop;
          check(top>0 && next.hidden,'single reply');
          appendEntry({id:'b',kind:'model_final',status:'ok',original_text:'end',translated_text:'第二条'});
          check(!next.hidden && !next.disabled && $('modal-pos').textContent==='1 / 2','stale navigation');
          check(body.scrollTop===top,'scroll reset');
          next.click();
          check(body.textContent.trim()==='第二条','cannot open new reply');
        """, width=390)

    def test_command_palette_aliases_and_drop_upload(self):
        for console in (True, False):
            self.run_browser(r"""
              document.querySelector('.prism-launch').click();
              const q=document.querySelector('.prism-commands input');
              q.value='THEME';q.oninput();
              check(document.querySelector('.prism-commands .choices button')?.textContent.includes('切换主题'),'english alias');
              document.querySelector('.prism-commands').close();
              const area=document.querySelector('#prompt,#input-text');
              const zone=area.closest('form, footer');
              window.fetch=async url=>url==='/api/image'?{ok:true,json:async()=>({marker:'[截图:aabbccddeeff0011]'})}:{ok:false};
              window.FileReader=class { readAsDataURL(){this.result='data:image/png;base64,cG5n';queueMicrotask(()=>this.onload());} };
              const dt=new DataTransfer();
              dt.items.add(new File(['png'],'drop.png',{type:'image/png'}));
              const ev=new Event('drop',{bubbles:true,cancelable:true});
              Object.defineProperty(ev,'dataTransfer',{value:dt});
              zone.dispatchEvent(ev);
              check(ev.defaultPrevented && Prism.busy(),'drop staging');
              for(let i=0;i<30 && Prism.busy();i++) await Promise.resolve();
              check(area.value.includes('[截图:aabbccddeeff0011]') && !sent.length,'dropped marker without sending');
            """, console=console)

    def test_console_reading_find_count_ratio_and_overlay_copy(self):
        self.run_browser(r"""
          remember({id:'u1',kind:'user_inbound',ts:1,original_text:'hello',translated_text:'你好'});
          remember({id:'a1',kind:'model_final',status:'ok',ts:2,original_text:'world',translated_text:'世界'});
          $('reading').click();
          $('find').value='世界';$('find').oninput();
          check($('find-count').textContent==='1 / 2','reading find count');
          $('find').dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',cancelable:true}));
          check(!$('find').value && !$('find-count').textContent,'reading esc clear');
          $('reading').click();
          setRatio(60);
          check(split.dataset.ratio==='60% | 40%','split ratio label');
          $('reader').click();
          check(!$('copy-detail').hidden,'reader overlay copyable');
          $('close').click();
          $('help').click();
          check($('copy-detail').hidden,'help overlay not copyable');
        """, console=True)


if __name__ == "__main__":
    unittest.main()
