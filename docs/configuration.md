# 参数配置

[返回首页](../README.md) · [服务管理](guide.md) · [断网检测与实测](validation.md)

先确认你使用的安装方式。Mac 本机菜单和服务器「一键部署」都安装标准版。只有在 Linux 主机上直接从源码执行 `scripts/fclaude.py up --profile …` 时，才使用仓库根目录的网关 YAML。改动示例 YAML 不会更新标准版。

## 标准版

| 作用范围 | 入口 | 说明 |
| --- | --- | --- |
| 单次连接 | `FCLAUDE_SSH_HOST` | 执行 `FCLAUDE_SSH_HOST=my-server ./棱镜终端.command` 直达已配置的 SSH 别名。Web 需先从服务器列表导入。 |
| 当前会话 | `:lang ja-JP zh-CN` | 发送与回复用日语，阅读用简体中文。支持 `ko-KR` 等格式正确的语言代码。实际翻译能力取决于服务端。 |
| 终端布局 | `:layout auto`、`:split 55` | 可选 `auto`、`split`、`stack`、`original`、`mirror`。左栏宽度占比 30–70。 |
| 一台主机 | 「网络保护」 | 支持保存、更换、重新预检和清除代理。代理写在该机 `~/fclaude/.runtime/upstream`，文件权限 0600。通过 SSH 输入，不要写入 Git。 |
| 新装远程主机 | 「一键部署」 | 默认 runc，可选标准 gVisor。选用 gVisor 后安装失败会停止，复验已有安装保留原运行时。 |
| 工作容器 | 「运行管理」 | 先隔离试跑，确认无误再应用。只保存配额不会改变运行中的容器。 |
| Mac 虚拟机 | [mac.yaml](../scripts/prism_cloud/mac.yaml) | 创建前设置 `cpus`、`memory`、`disk`。已有虚拟机不会因修改模板而自动扩容。 |

资源示例为 2 核、3072 MiB、768 个进程。只有宿主资源足够且服务空闲时才应用。CPU 输入范围 0.25–32，步长 0.25，内存 512–131072 MiB，进程数 64–32768。宿主需预留至少 512 MiB。应用前还会检查容器当前用量和余量，详见 [prism_ops.py](../scripts/prism_ops.py)。

标准版只接受发往端口 443 的 HTTPS CONNECT。忽略代理变量的工具无法通过外部网卡联网。VLESS 和 SS-2022 由受管 Xray 处理。HTTP(S) CONNECT 及 SOCKS5 请显式填写端口，例如 `https://proxy.example.org:8443`。优先使用加密上游。健康检查周期、重试间隔和预检目标由 [Gate](../scripts/prism_network.py) 与 [容器自检](../scripts/prism_wire.py) 固定，界面没有关闭断网保护或回退直连的开关。

## 配置翻译

先启动标准版。Mac 本机用户从 Mac 终端进入专用虚拟机，远程部署则登录目标 Linux 主机。后续操作使用部署 Prism 的 Linux 账号。

```bash
ssh -F ~/.prism-mac/ssh.conf prism-mac.localhost
```

在 **Linux 宿主机** 上准备私有文件。已有配置时请先备份，保留仍需使用的设置。

```bash
umask 077
mkdir -p ~/.config/prism
touch ~/.config/prism/luna.key ~/.config/prism/translation.env
chmod 600 ~/.config/prism/luna.key ~/.config/prism/translation.env
echo "$HOME"
```

将翻译服务密钥单独写入 `luna.key`，只写一行。编辑 `translation.env`，将示例域名和模型名替换为服务商提供的值。密钥路径使用上一步查到的绝对路径，systemd 不会展开这里的 `~`。

```ini
FCLAUDE_TRANSLATE_BASE_URL=https://api.example.org/v1
FCLAUDE_TRANSLATE_WIRE_API=chat
FCLAUDE_TRANSLATE_MODEL=your-translation-model
FCLAUDE_TRANSLATE_API_KEY_FILE=/home/prism/.config/prism/luna.key
FCLAUDE_TRANSLATE_TIMEOUT=120
```

- `chat` 使用 `/chat/completions`，`responses` 使用 `/responses`。超时单位为秒。已有 `FCLAUDE_TRANSLATE_API_KEY` 时会优先使用它。
- 确认没有正在发送的内容后执行 `sudo systemctl restart prism-console.service`，重连并预览一句话。重启服务会短暂中断连接。
- 翻译运行在宿主机，服务商能看到请求文本和宿主出口。API 密钥文件不可使用符号链接。没有配置翻译时，请直接在原生终端操作。
- 翻译模型与编程模型分别配置。可选 [Astra 适配器](../scripts/prism_cloud/model.py) 和 [在线检查](../scripts/prism_health.py) 针对 `gpt-6.3-astra`，修改翻译模型不会改变编程模型。详见[适配器说明](guide.md#optional-host-model-and-translation-services)。

## Linux 透明网关版

选择 [us-east-dev.yaml](../profiles/us-east-dev.yaml) 或 [tw-res-dev.yaml](../profiles/tw-res-dev.yaml) 作为起点。按实际环境修改参数，代理凭据放在未跟踪的 `.secrets.env` 中，权限 0600。不要将真实代理链接写入公开 YAML。

| 字段 | 生效范围 |
| --- | --- |
| `region.expected_country`、`region.timezone`、`region.locale` | 预期出口地区、时区和容器语言环境。修改这些值不会改变实际网络出口。 |
| `region.strict_geo_check` | 为 `true` 时地区或时区不符就停止启动，为 `false` 时不匹配会警告。代理连通性验证失败在两种模式下都会停止。 |
| `resources.sandbox_cpus`、`sandbox_memory`、`sandbox_pids_limit` | 工作容器资源。网关独立使用同一节的 `gateway_cpus` 与 `gateway_memory`。 |
| `network_policy.mode` | `observe` 记录域名访问并执行禁止规则，`strict` 进一步限制在允许列表中。敏感请求另受 `sensitive_hosts` 约束。 |
| `telemetry`、`behavior_policy` | 分别管理遥测处理与运行时行为记录。请核对运行时支持和实际日志，网络预检无法证明审计在工作。 |

例如，使用 `us-east-dev` 时，可在该 Linux 主机上的 `.runtime/profiles/us-east-dev/profile.override.yaml` 写入下面的本地覆盖项。字典递归合并，列表追加去重，标量替换。要缩短允许列表，需调整基础配置，不能靠空列表清除。

```yaml
region:
  strict_geo_check: true
resources:
  sandbox_cpus: "2"
  sandbox_memory: "3072m"
  sandbox_pids_limit: 768
```

下次用相同配置名执行 `up` 时读取。该命令会替换同名容器，请先保存工作，并确认主机上没有需要保持运行的同名服务。[网关架构](architecture.md) · [部署手册](guide.md#linux-gateway-installation)
