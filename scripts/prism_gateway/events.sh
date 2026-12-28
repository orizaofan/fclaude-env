set -eo pipefail
export PATH=$PWD/bin:$PATH
python3 -B - "${1:-prism-audit-trial}" <<'PY'
import sys,subprocess as sp,json,time,secrets
cmd=['docker','exec','-i',sys.argv[1],'/usr/local/bin/enter-dev','claude','-p','--model','gpt-6.3-astra','--tools','','--disable-slash-commands','--no-session-persistence','--input-format','stream-json','--output-format','stream-json','--verbose']
with sp.Popen(cmd,stdin=sp.PIPE,stdout=sp.PIPE,stderr=sp.DEVNULL) as p:
 code=secrets.token_hex(4)
 p.stdin.write((json.dumps({'type':'user','message':{'role':'user','content':'Reply only with '+code}})+'\n').encode());p.stdin.flush()
 time.sleep(36)
 out=p.communicate(timeout=55)[0]
 assert any((x.get('type')=='result' and x.get('result','').strip()==code) for x in map(json.loads,out.splitlines()))
 print('Claude Code to Astra passed')
PY
docker exec -i fclaude-gateway python3 -B - <<'PY'
import json,collections
log=list(map(json.loads,open('/state/audit.jsonl')))
print('counts',dict(collections.Counter(x['kind'] for x in log)))
events=[x for x in log if x['kind']=='result']
print('responses',dict(collections.Counter(x['status'] for x in events)))
print('parsed events',sum(x.get('events',0) for x in events),'fields',sorted({k for x in events for k in x.get('fields',[])}))
PY
