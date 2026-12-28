# Prism 独立审计网关

这是已部署 Prism 的迁移组件。首次安装的标准版仍走原有安装流程。迁移适用于已注册 prism-runsc、具备 Ubuntu 24.04 工具镜像、已配置 Unix 套接字代理、Astra 和 Luna 的 Linux 主机。ARM64 运行于 Lima 虚拟机。

## 运行结构

- 工作容器运行官方 gVisor。工作容器和独立网关都使用 Docker 的 none 网络。客户端只能挂载网关前端套接字和公有 CA，原始代理套接字和 CA 私钥不在工作容器内。CA 的信任范围限于该容器。
- HTTPS CONNECT 经 mitmproxy 的 upstream 模式交给原代理。复用 OutboundGuard、PolicyGuard、TelemetryAudit，策略取自 tw-res-dev 的 network_policy 和 telemetry 段。允许的第一方遥测使用 audit 模式。结果统计覆盖 api.anthropic.com 的 /api/event_logging 前缀，字段名单见 audit.py。未解析的内容不视为已脱敏。
- Astra 的本机授权由原独立适配器处理，模型请求经原代理发送。Luna 沿用宿主翻译服务。二者的业务正文不纳入遥测字段检查。没有为网关打开抓包控制台。
- prism-behavior 服务连接 gVisor 的 seccheck。复用 seccheck_sink.py，日志只保留事件类别、时间、丢弃数量和违规分类。服务依赖已安装的 20261226.0 版运行时。更换运行时后需要复查服务和事件增长。
- 管理接口保留 prism-standard 协议以支持现有启动器。列表按新容器 ID、网络模式和服务状态识别迁移。网络预检和容器运行状态无法单独证明遥测审计有效。

## 从源码准备迁移文件

在仓库根目录用 Bash 准备独立构建目录。只复制列出的文件，避免把宿主配置、密钥和工作区传入 Docker 构建上下文。目标机需要预先构建 `scripts/prism_cloud/Dockerfile`，镜像标签应与 `Sandbox.Dockerfile` 的 `FROM` 一致。

```bash
set -eu
umask 077
ctx=$(mktemp -d)
cp gateway/addons/{common,outbound,policy_guard,telemetry_audit}.py scripts/prism_wire.py "$ctx/"
cp scripts/prism_gateway/{Gateway.Dockerfile,Sandbox.Dockerfile,audit.py,profile.yaml} "$ctx/"
for name in Gateway Sandbox; do
    docker build -t "prism-adapted:$name" -f "$ctx/$name.Dockerfile" "$ctx"
done
```

仅在首次迁移时，从目标机的 `~/fclaude` 执行 `bash scripts/prism_gateway/stage.sh`。该步骤会创建私有备份并启动独立网关。成功后将辅助脚本放入刚创建的目录，再启动演练容器。

```bash
install -m 0700 scripts/prism_gateway/{sandbox,rollback,activate,test,events,outage}.sh .runtime/prism-audit/
bash .runtime/prism-audit/sandbox.sh trial
bash .runtime/prism-audit/test.sh
bash .runtime/prism-audit/events.sh
```

切换前应核对演练结果和备份，保存所有会话工作。手动运行 `bash .runtime/prism-audit/activate.sh` 会停止旧容器并启动新容器。此操作不会安装行为审计服务。

行为审计由宿主单独管理。`prism-behavior.service` 从 `/usr/local/lib/prism-behavior/` 加载 `behavior.py`、仓库中的 `scripts/seccheck_sink.py` 和 `behavior.json`。JSON 文件只包含 `profiles/tw-res-dev.yaml` 中的 `behavior_policy` 对象。由管理员安装并确认该服务和事件记录正常后，仅当这次迁移新安装了服务，才在 `.runtime/prism-audit/` 创建空文件 `behavior-installed`，供回退脚本识别。

## 复验和回退

在对应 Linux 主机的 ~/fclaude 下执行。test.sh 和 events.sh 会调用已配置的模型。

```bash
bash .runtime/prism-audit/test.sh fclaude-sandbox
bash .runtime/prism-audit/events.sh fclaude-sandbox
```

events.sh 末尾为当前网关日志累计统计。对照测试前后增量判断本轮流量。网关内的 /state/audit.jsonl 与宿主的 /var/lib/prism-behavior/behavior.jsonl 分别记录网关和内核事件。outage.sh 仅用于切换前的演练容器。

回退会中断正在运行的会话。保存工作后，在同一目录执行 `bash .runtime/prism-audit/rollback.sh`，恢复旧容器、停用本次网关和行为审计。旧容器复用当前工作区和用户目录。原机私有备份 .runtime/prism-audit/backup.tgz 含凭据，不要上传。回退脚本不会自动解压或覆盖文件。
