set -euo pipefail
export PATH=$PWD/bin:$PATH
box=${1:-prism-audit-trial}
docker inspect -f '{{.HostConfig.Runtime}} {{.HostConfig.NetworkMode}} {{.State.Status}}' "$box"
docker exec "$box" sh -ec '
test "$(locale charmap)" = UTF-8
test "$(date +%z)" = +0800
test "$LANG" = zh_TW.UTF-8
test "$(cat /etc/timezone)" = Asia/Taipei
test "$(env -u TZ date +%z)" = +0800
test "$(env -u TZ node -p "Intl.DateTimeFormat().resolvedOptions().timeZone")" = Asia/Taipei
test "$(python3 -IB /opt/prism_wire.py isolation)" = isolated
tmux -L prism-audit-test new-session -d -s test "sleep 5"
tmux -L prism-audit-test has-session -t test
tmux -L prism-audit-test kill-server
test "$(curl -sS --max-time 12 -o /dev/null -w "%{http_code}" -X POST -d synthetic https://prism-check.invalid/test)" = 403
echo "locale, network isolation, tmux and upload guard passed"'
python3 -B - "$box" <<'PY'
import sys,subprocess,json,secrets
sys.path.insert(0,'scripts')
import prism_health as h
from fclaude import _airlock_api_request as api
h.CONTAINER=sys.argv[1]
s=api("GET","/api/status")
print('UI',s['sandbox_language'],s['mirror_language'],'Luna',s.get('translator_model')=='gpt-6-luna',flush=True)
assert s['translator_configured']
tr=api('POST','/api/translate',{'text':'这台电脑的网络连接正常，软件可以使用。','sandbox_language':'zh-TW'})
assert not tr.get('passthrough') and any(w in tr['translated_text'] for w in ['電腦','網路','連線','軟體'])
print('Simplified to Traditional passed',flush=True)
code=secrets.token_hex(4)
assert h.client('Reply only with '+code)==code
print('Astra text passed',flush=True)
answer,png=h.challenge()
got=h.client([{'type':'image','source':{'type':'base64','media_type':'image/png','data':png}},{'type':'text','text':'Read the four tiles left to right. R red, G green, B blue, Y yellow. Repeats possible. Reply with exactly four letters.'}])
assert got.upper()==answer
print('Astra image passed',flush=True)
PY
