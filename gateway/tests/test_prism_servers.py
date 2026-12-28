"""Offline coverage of the local Prism server inventory and both launch modes."""
from pathlib import Path
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch, Mock

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/"scripts"))
import prism_hosts as hosts
import prism_picker as picker
import prism_web_link as link


class ServerTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory=Path(tmp.name)
        storage=patch.object(hosts,"STORE",self.directory)
        storage.start()
        self.addCleanup(storage.stop)

    def legacy(self):
        (self.directory/"studio-host").write_text("first\n")
        return hosts.snapshot()

    def test_single_multiple_default_and_delete(self):
        self.assertIsNone(hosts.quick(hosts.snapshot()))
        state=self.legacy()
        self.assertEqual(hosts.quick(state)["port"],18083)
        state=hosts.change("add",0,alias="second",name="开发")
        self.assertIsNone(hosts.quick(state))
        row=state["servers"][1]
        self.assertNotEqual(row["port"],18083)
        state=hosts.change("default",1,row["id"])
        self.assertEqual(hosts.quick(state),row)
        state=hosts.change("edit",2,row["id"],"second","备用")
        self.assertEqual(hosts.quick(state)["port"],row["port"])
        self.assertEqual(hosts.quick(state)["label"],"备用")
        state=hosts.change("default",3)
        self.assertIsNone(hosts.quick(state))
        state=hosts.change("remove",4,row["id"])
        self.assertEqual(hosts.quick(state)["alias"],"first")
        hosts.change("remove",5,"legacy")
        self.assertEqual(hosts.snapshot()["servers"],[])
        self.assertEqual((self.directory/"prism-servers.json").stat().st_mode&0o777,0o600)

    def test_change_target_rotates_tunnel_and_stale_views_fail(self):
        self.legacy()
        state=hosts.change("edit",0,"legacy","other","主")
        self.assertNotEqual(hosts.quick(state)["id"],"legacy")
        with self.assertRaises(ValueError):
            hosts.change("add",0,alias="raced")
        with self.assertRaises(ValueError):
            hosts.change("add",1,alias="OTHER")
        self.assertEqual(hosts.snapshot(),state)

    def test_ssh_config_includes_ignores_wildcards_and_cycles(self):
        folder=self.directory/".ssh"
        folder.mkdir()
        (folder/"config").write_text('Host alpha Beta !exclude * bad? "unsafe name"\nInclude conf.*\nHost=last\n')
        (folder/"conf.extra").write_text("Include config\nHost ALPHA dev-2\nHostName example.invalid\n")
        with patch.object(Path,"home",return_value=self.directory),patch.object(subprocess,"run") as run:
            self.assertEqual(hosts.aliases(),["alpha","Beta","dev-2","last"])
            run.assert_not_called()

    def test_input_validation(self):
        for alias in ("-oProxyCommand=bad","a\nb","user@host","../host","a;id","*","",None):
            with self.assertRaises(ValueError):
                hosts.change("add",0,alias=alias)
        with self.assertRaises(ValueError):
            hosts.change("add",0,alias="ok",name="\033]0;title")

    def test_probe_returns_only_readiness(self):
        flags=dict(docker=True,tmux=True,cli=True,sandbox=True,service=True,
                   translation=True,count=3,other="sensitive")
        with patch.object(subprocess,"run") as run:
            run.return_value=Mock(returncode=0,stdout=json.dumps(flags).encode())
            info=hosts.probe("example")
            self.assertTrue(info["ready"])
            self.assertEqual(info["count"],3)
            self.assertNotIn("sensitive",str(info))
            self.assertIn("BatchMode=yes",run.call_args.args[0])
            for body,reason in [(b"NO_PROJECT","未部署"),(b"NO_PYTHON","Python"),
                                (b'{"cli":true}',"服务未就绪")]:
                run.return_value.stdout=body
                self.assertIn(reason,hosts.probe("example")["status"])
            run.return_value=Mock(returncode=255,stderr=b"Permission denied")
            self.assertFalse(hosts.probe("example")["online"])
            run.side_effect=subprocess.TimeoutExpired("test",14)
            self.assertIn("超时",hosts.probe("example")["status"])

    def test_audit_container_identity_and_service_are_required(self):
        flags=dict(docker=True,tmux=True,cli=True,sandbox=True,service=True,standard=True,
                   network="passed",translation=True,count=0,runtime="prism-runsc")
        with patch.object(subprocess,"run") as run:
            def probe(**extra):
                raw=json.dumps(dict(flags,**extra)).encode()
                run.return_value=Mock(returncode=0,stdout=raw)
                return hosts.probe("example")
            self.assertIn("无内置 MITM",probe()["status"])
            self.assertFalse(probe(audit="unverified")["ready"])
            self.assertFalse(probe(audit="running",behavior=False)["ready"])
            result=probe(audit="running",behavior=True)
            self.assertTrue(result["ready"])
            self.assertIn("MITM 运行中",result["status"])
            self.assertFalse(probe(audit="running",behavior=True,network="blocked")["ready"])

    def test_gateway_profile_on_a_saved_secondary_host(self):
        state=hosts.change("add",0,alias="secondary")
        row=state["servers"][0]
        flags=dict(docker=True,tmux=True,cli=True,sandbox=True,service=True,standard=False,
                   runtime="runsc-stealth",translation=True,count=0,health=True)
        with patch.object(subprocess,"run",return_value=Mock(returncode=0,stdout=json.dumps(flags).encode())):
            result=hosts.probe(row["alias"])
        self.assertTrue(result["gateway"])
        self.assertIn("旗舰版",result["status"])
        with patch.object(hosts,"probe",return_value=result), patch.object(subprocess,"run") as run:
            with self.assertRaises(ValueError):
                hosts.fleet_action(row["id"],state["revision"],"runtime")
            with self.assertRaises(ValueError):
                hosts.health_action(row["id"],state["revision"],"runc")
            run.assert_not_called()
            run.return_value=Mock(returncode=0,stdout=b"{}")
            with patch("prism_health.summary",return_value=["ok"]):
                self.assertEqual(hosts.health_action(row["id"],state["revision"]),["ok"])
            self.assertIn("prism_health.py gateway",run.call_args.args[0][-1])

    def test_fast_and_forced_selection(self):
        self.legacy()
        with patch.object(hosts,"connect") as connect,patch.object(picker,"terminal",return_value=None) as tui,patch.object(picker,"launch") as web:
            for mode in ("tui","web"):
                hosts.main(mode)
                hosts.main(mode,True)
            self.assertEqual(connect.call_count,2)
            state=hosts.change("add",0,alias="other")
            for mode in ("tui","web"):
                hosts.main(mode)
            self.assertEqual((tui.call_count,web.call_count),(2,2))
            hosts.change("default",1,state["servers"][1]["id"])
            hosts.main("web")
            self.assertEqual(connect.call_args.args[1]["alias"],"other")

    def test_terminal_management_keyboard(self):
        self.legacy()
        keys=iter([picker.curses.KEY_F3,*"\n\x15开发\ns",picker.curses.KEY_F4,*"\n\x15测试\n\n"])
        win=Mock()
        win.getmaxyx.return_value=(24,80)
        win.get_wch.side_effect=lambda:next(keys)
        with patch.object(picker.curses,"curs_set"),patch.object(hosts,"probe",return_value=dict(online=False,status="off")),patch.object(hosts,"aliases",return_value=["beta"]):
            row=picker.picker(win)
            self.assertEqual(row["label"],"测试")
            self.assertEqual(row,hosts.quick(hosts.snapshot()))
            keys=iter("jdno\ndyes\nq")
            self.assertIsNone(picker.picker(win))
            self.assertEqual(hosts.quick(hosts.snapshot())["alias"],"first")

    def start_server(self,server):
        thread=threading.Thread(target=server.serve_forever,kwargs={"poll_interval":.05},daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def test_local_manager_locks_host_origin_and_capability(self):
        server=self.start_server(picker.Manager())
        def post(origin,secret,host):
            c=http.client.HTTPConnection("127.0.0.1",server.server_port)
            c.request("POST","/manage",json.dumps(dict(op="add",revision=0,alias="one")),{
                "Origin":origin,"X-Prism-Manager":secret,"Content-Type":"application/json","Host":host})
            r=c.getresponse()
            r.read()
            c.close()
            return r.status
        host=server.origin.split("//")[1]
        self.assertEqual(post("https://example.invalid",server.secret,host),403)
        self.assertEqual(post(server.origin,"bad",host),403)
        self.assertEqual(post(server.origin,server.secret,"example.invalid"),403)
        self.assertEqual(post(server.origin,server.secret,host),200)
        self.assertEqual(post(server.origin,server.secret,host),400)
        self.assertEqual(hosts.quick(hosts.snapshot())["alias"],"one")

    def test_second_web_origin_filters_cookies_and_checks_post(self):
        server=self.start_server(link.Bridge(dict(port=0,id="secondary")))
        server.upstream="private"
        def send(origin,session):
            c=http.client.HTTPConnection("localhost",server.server_port)
            c.request("POST","/api/status",b"{}",{"Cookie":session,"Origin":origin,
                "Content-Type":"application/json","X-Studio-Console":"1"})
            r=c.getresponse()
            r.read()
            c.close()
            return r.status
        with patch.object(link,"LocalConnection") as client:
            response=client.return_value.getresponse.return_value
            response.status=200
            response.getheaders.return_value=[]
            response.read1.return_value=b""
            self.assertEqual(send("http://localhost:1",""),403)
            client.assert_not_called()
            origin="http://"+server.authority
            self.assertEqual(send(origin,"prism_other=wrong; fclaude_airlock=unrelated"),200)
            self.assertNotIn("Cookie",client.return_value.request.call_args.kwargs["headers"])
            self.assertEqual(send(origin,server.cookie+"="+server.handle),200)
            headers=client.return_value.request.call_args.kwargs["headers"]
            self.assertEqual(headers["Cookie"],"fclaude_airlock=private")
            self.assertEqual(headers["Origin"],"http://"+link.UPSTREAM)
            self.assertEqual(headers["X-Studio-Console"],"1")

    def test_failed_bridge_never_opens_ticket(self):
        row=hosts.change("add",0,alias="other")["servers"][0]
        with patch.object(link,"ensure",side_effect=OSError),patch.object(link,"ticket") as issue:
            with self.assertRaises(OSError):
                link.open_console(row)
            issue.assert_not_called()

    def test_browser_manager(self):
        chrome=os.getenv("CHROME_BIN") or shutil.which("chromium") or shutil.which("google-chrome") or "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
        if not Path(chrome).exists():
            self.skipTest("Chrome not available")
        html=(ROOT/"scripts/prism_servers.html").read_text().replace('<script src="/app.js" defer></script>','')
        src=(ROOT/"scripts/prism_servers.js").read_text()
        stub="""
        history.replaceState=()=>{};
        let items=[],choice='',calls=[],job;
        window.fetch=async(_,options)=>{
          const q=JSON.parse(options.body);
          calls.push(q.op);
          if(q.op==='probe'&&calls.filter(c=>c==='probe').length===1)
            return {ok:true,json:async()=>({online:false,status:'检测超时'})};
          if(q.op==='add') items.push({id:q.alias,label:q.name,alias:q.alias});
          if(q.op==='default')choice=q.id;
          if(q.op==='edit')items[0].label=q.name;
          if(q.op==='deploy'){
            if(q.alias||q.id!=='example'||q.revision!==1)throw Error('invalid target');
            job={active:true,text:'构建镜像'};
          }
          if(q.op==='deployment')job={active:false,ok:true,text:'验收通过'};
          if(q.op==='ops'){
            if(q.revision!==1||q.id!=='example')throw Error('ops target');
            if(q.action==='trial'&&q.params.values.join()!=='1,1536,256')throw Error('limits');
            return {ok:true,json:async()=>({items:[q.action,'<i>escaped</i>']})};
          }
          if(q.op==='fleet'){
            if(q.id!=='example'||q.revision!==1||!['inspect','update'].includes(q.action))throw Error('fleet target');
            return {ok:true,json:async()=>({items:[q.action==='inspect'?'ARM64':'已升级','<b>safe</b>']})};
          }
          if(q.op==='health'){
            if(q.mode!=='prism-runsc'||q.id!=='example')throw Error('trial target');
            return {ok:true,json:async()=>({items:['自动恢复 HTTPS 通过']})};
          }
          if(q.op==='network')return {ok:true,json:async()=>({message:'已断网'})};
          if(q.op==='remove')items=[];
          return {ok:true,json:async()=>q.op==='probe'?{online:true,standard:true,health:true,environment:'runc · 容器',network:'missing',ready:false,count:2,ms:11,status:'已断网'}:
            q.op==='deployment'?job:{revision:1,default:choice,servers:items,aliases:['example'],jobs:{example:job}}};
        };
        """
        steps="""
        async function checkUI(){
          const wait=async()=>{for(let i=0;i<25;i++)await Promise.resolve()};
          await wait();
          $('#import').click();$('#name').value='Example';$('#save').click();await wait();
          if(!$('.probe button')||!$('.probe').textContent.includes('检测超时'))throw Error('missing retry');
          $('.probe button').click();await wait();
          if(!$('.probe').textContent.includes('2 个会话'))throw Error('status');
          if(!$('.probe').textContent.includes('runc')||$('.health').hidden)throw Error('environment');
          $('.ops').click();await wait();
          if($('#detail i')||!$('#detail').textContent.includes('overview')||$('#copy-detail').hidden)throw Error('operations');
          if(!$('#operation option[value=chain]').disabled)throw Error('VPS route lock');
          $('#operation').value='trial';$('#operation').onchange();
          $('#memory').value='1536';$('#pids').value='256';$('#save').click();await wait();
          if(!$('#detail').textContent.includes('trial')||$('#operation').value!=='overview')throw Error('trial');
          $('#cancel').click();
          if(!$('#copy-detail').hidden)throw Error('copy button leaked');
          $('.fleet').click();await wait();
          if(!$('#detail').textContent.includes('ARM64')||$('#detail b'))throw Error('fleet inspect');
          $('#fleet-action').value='update';$('#fleet-action').onchange();
          if($('#save').textContent!=='确认执行')throw Error('fleet confirmation');
          $('#save').click();await wait();
          if(!$('#detail').textContent.includes('已升级')||$('#fleet-action').value!=='inspect')throw Error('fleet update');
          $('#cancel').click();
          $('.health').click();$('#check-mode').value='prism-runsc';$('#save').click();await wait();
          if(!$('#detail').textContent.includes('恢复'))throw Error('trial result');
          $('#cancel').click();
          $('.network').click();
          if($('#network').hidden||$('#proxy').type!=='password')throw Error('network form');
          $('[data-for=proxy]').click();
          if($('#proxy').type!=='text')throw Error('secret toggle');
          $('#proxy').value='sample';
          $('#action').value='check';$('#action').onchange();
          $('#action').value='set';$('#action').onchange();
          if($('#proxy').value || $('#proxy').type!=='password' || $('[data-for=proxy]').textContent!=='显示')
            throw Error('secret visible after action change');
          $('[data-for=proxy]').click();
          $('#proxy').value='http://user:test@example.invalid:8080';
          $('#save').click();await wait();
          if($('#proxy').value||!calls.includes('network')||!$('#msg').textContent.includes('断网'))throw Error('proxy');
          $('.network').click();
          if($('#proxy').type!=='password')throw Error('secret reset');
          $('#cancel').click();
          $('#theme-toggle').click();
          const t1=document.documentElement.dataset.theme;
          $('#theme-toggle').click();
          if(!t1||document.documentElement.dataset.theme===t1)throw Error('theme toggle');
          $('.deploy').click();
          if(!$('#detail').textContent.includes('example')||!$('#fields').hidden)throw Error('confirm');
          $('#cancel').click();if(calls.includes('deploy'))throw Error('cancel');
          const timer=window.setTimeout;
          let tick;
          window.setTimeout=fn=>{tick=fn};
          $('.deploy').click();$('#save').click();await wait();
          if(!$('.connect').disabled||!$('.job').textContent.includes('构建'))throw Error('progress');
          window.setTimeout=timer;tick();await wait();
          if(!$('.job').textContent.includes('验收通过')||$('.connect').disabled)throw Error('result');
          $('.star').click();await wait();if(!$('.star').textContent.includes('取消'))throw Error('default');
          $('.edit').click();$('#name').value='<b>safe</b>';$('#save').click();await wait();
          if($('article strong').innerHTML.includes('<b>'))throw Error('escaping');
          $('.connect').click();await wait();
          $('.remove').click();$('#save').click();await wait();
          if($('article')||!calls.includes('connect'))throw Error('remove/connect');
          $('#add').click();if(!$('#available').hidden||$('#alias').hidden)throw Error('form');
          document.body.textContent='PASS';
        }
        checkUI().catch(e=>document.body.textContent='FAIL '+e.message);
        """
        page=self.directory/"test.html"
        page.write_text(html.replace("</body>","<script>"+stub+src+"\n"+steps+"</script></body>"))
        result=subprocess.run([chrome,"--headless","--disable-sync","--no-first-run","--disable-background-networking",
                "--user-data-dir="+str(self.directory/"profile"),"--dump-dom",page.as_uri()+"#fixture"],
                capture_output=True,text=True,timeout=25,check=True)
        self.assertEqual("PASS",result.stdout.partition("<body>")[2].partition("</body>")[0].strip()[:80])


if __name__=="__main__":
    unittest.main()
