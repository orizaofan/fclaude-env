# Prism 操作手册

[返回首页](../README.md) · [参数配置](configuration.md) · [环境实测](validation.md)

## 在 Mac 本机运行

**版本范围**　Mac 本机和服务器列表的「一键部署」均安装标准版。
终端就绪表示服务与代理预检通过。需要验证已配置的模型和翻译时，在服务器管理中选择「健康检查」。
复验已有标准版会保留当前容器和运行时。

双击 **棱镜本机.command**，或在项目目录执行 `./棱镜本机.command`。需要支持
Apple 虚拟化的 Mac、系统 Python 3 和 SSH。首次使用会下载并校验 Lima 和 Debian
镜像，在专用虚拟机里安装 Docker、Claude Code 和 Prism 标准版。安装需要联网，
请保持 Mac 唤醒。无需 VPS、Docker Desktop 或修改 Mac 的 SSH 配置。

1. 选 **3 设置代理**，输入代理 URL，等待「网络预检通过」。支持 VLESS、
   SS-2022、HTTP(S) CONNECT 和 SOCKS5。这里的 127.0.0.1 指虚拟机自身。
2. 选 **1 棱镜终端** 按 Claude 提示登录，或选 **2 Web 控制台**。
   首次运行也会把「本机沙箱 · Mac」加到原来的服务器列表，保留原默认选择。
   通过终端、Web、网络保护或健康检查访问本机时会自动唤醒虚拟机。只刷新列表不会启动虚拟机。
   代理未通过预检时仍可打开 Web 查看状态，
   但无法启动 Claude。
3. 关闭窗口或按 Q 离开菜单，虚拟机仍在后台运行。选 **6 关闭本机沙箱**
   会结束本机进程，工作区和配置保存在虚拟磁盘里。移除列表记录只会隐藏入口。

也可以直接执行 `./棱镜本机.command start`、`status`、`proxy`、`check`、`tui`、
`web` 或 `stop`。命令行 `stop` 立即关机。若项目在 `~/Projects/fclaude`，运行
`python3 scripts/install_prism_launchers.py --local` 可以单独安装或更新 `~/Applications/Prism 棱镜本机.app`。
不加参数会更新已有的终端、控制台和已安装的本机应用，保留图标和 Dock 位置。
启动器需要保留项目目录。按住 Shift 启动可打开服务器管理。

**隔离范围**  本机采用 Lima VZ（2 核、4 GiB 内存、32 GiB 稀疏磁盘）和标准版
Docker 容器（1 核、2 GiB、无外部网卡）。不包含自定义 gVisor、透明 MITM 或
seccheck。沙箱通过受控 Unix 套接字访问上游，代理缺失或预检失败时拒绝联网。
虚拟机系统安装、镜像构建和可选的宿主翻译服务有独立网络访问权限。
Mac 目录和 SSH 代理均不共享。沙箱里的 `/workspace` 位于虚拟机内。
本机使用独立的登录、代理和翻译配置，不会自动同步 VPS。

虚拟机、专用 SSH 密钥和本机配置在 `~/.prism-mac`，不要删除或分享该目录。
`prism-mac.localhost` 是棱镜内部保留的本机别名。虚拟机运行时，可用
`ssh -F ~/.prism-mac/ssh.conf prism-mac.localhost` 管理虚拟机宿主系统。
可选的翻译配置按下文标准版说明放在虚拟机用户的 `~/.config/prism/translation.env`。

## Linux gateway installation

This section covers the separate Linux gateway on a dedicated Ubuntu host with Docker, sudo and Python 3.10+. The standard Mac and server installers above do not require this setup. The host setup script restarts Docker. The `up` command replaces existing containers with the same names. Save work before proceeding.

1. Register the upstream gVisor runtime with `bash scripts/setup-host.sh`. Optional runtime builds are documented in [the gateway design](architecture.md).
2. Review the [deployment settings](configuration.md#linux-透明网关版). Create a private `.secrets.env` file with mode 0600 in the checkout and set `FCLAUDE_UPSTREAM_URI`. Keep credentials out of public profiles. Select a profile that matches your environment.
3. From the project root, build the images and run the gateway tests before starting.

```bash
python3 scripts/fclaude.py build
python3 scripts/fclaude.py test
python3 scripts/fclaude.py up --profile profiles/us-east-dev.yaml
python3 scripts/fclaude.py doctor
python3 scripts/fclaude.py status
```

Use `python3 scripts/fclaude.py shell` for an interactive shell or `python3 scripts/fclaude.py studio` for Prism Terminal. The gateway version also supports `logs --kind policy_block`, `active`, `trace status`, `trace logs --violations-only` and `resume`. Review the [gateway design](architecture.md) before enabling tracing or web traffic inspection. Keep console URLs private.

For an isolated project copy, add `--workspace-copy /path/to/project` to the initial `up` command, then inspect changes with `python3 scripts/fclaude.py diff`. Check the source directory for local secrets first. Run `python3 scripts/fclaude.py down` to remove the containers and isolated networks.

## Web console

On a Mac, double-click **棱镜控制台.command**. It reuses the Prism SSH
alias, forwards the default loopback port 18083 and opens `/console` with a
single-use login link valid for 60 seconds. The Prism service must be
running. Existing Web users can select **云控制台** in the header.

The initial view is read-only. **连接终端** attaches an interactive client
to the configured sandbox tmux session. Other viewers share that session
and may see its size change. Type directly on the left, or use the bottom
translation box for Claude prompts. The right side matches completed
translations locally, keeping tool output in its original language.
F2 changes focus, F3 changes the layout, F4 detaches, F5 returns to live
output, and F8 opens the latest reply. Narrow screens switch between views.
Closing the browser connection leaves the tmux session running.
In history, Prism also matches complete, unambiguous paragraphs of long
replies after a terminal resize. F8 prioritizes the reply in view.
Incomplete or ambiguous fragments stay in their original language.

The Mac launcher monitors the private SSH forward, retries a dropped
connection without prompting, and closes the tunnel after 20 minutes
without a browser connection. An attached console will try to rejoin its
existing tmux session. F4 or **取消重连** stops automatic attachment.
Check the terminal before resending any unconfirmed input. Neither keys
nor submitted prompts are replayed automatically.

**双语阅读** keeps the terminal connected and shares its composer. Scroll
up for older turns, search loaded text, or copy either side of a specific
reply. Drag the divider or use arrow keys on it. Double-click resets the
split. Terminal snapshots grow from 200 to 5,000 scrollback lines, limited
by the available tmux history. The conversation log pages independently.

Both Web inputs use Enter to send, Shift+Enter to break a line, and
Cmd/Ctrl+Enter to preview. Multiline Enter previews before confirmation.
Cmd/Ctrl+E opens the full editor. Plain Enter adds lines there, and
Cmd/Ctrl+Enter moves from editing to review or explicitly confirms review.
Esc closes review with the edited translation intact. Enter in the original
input reopens an existing review. Use the confirmation button to submit.
Cmd/Ctrl+K opens commands outside the raw terminal. Add Shift for sessions.
Commands include language selection, layouts and optional notifications.
Web screenshot chips show dimensions, size and time left. The preview uses
a local browser URL that is released when removed or the page unloads.
The current tab saves unsent text and edits separately per session in sessionStorage. Closing the tab
can discard drafts. The image data is not saved in browser storage.
Use the attachment buttons to reorder or remove screenshots.
Cmd/Ctrl+Shift+K opens the searchable session list with pinned and unread items.

Click **Prism 棱镜** in the console header to read the bilingual transcript.
Use **仅译文** for a single column, **设置** for languages and export,
**更多** on a message for the original copy and retranslation options,
and **快捷操作** below the input for snippets and tmux keys.

Existing shortcuts to `Studio.command` and `Studio Web.command` still work.
The project directory, CLI commands, config keys and tmux sessions retain
their existing names.

Keep Prism on loopback. An authenticated browser can type directly into
the sandbox. The console serves its own MIT-licensed xterm.js and fit addon
from `scripts/vendor`, including their license files.

## Managing servers on a Mac

The two existing Dock launchers share a local inventory. Hold **Shift** while
clicking either icon, until its window opens, to manage servers. The equivalent
commands are `./棱镜终端.command --servers` and `./棱镜控制台.command --servers`.
To upgrade existing Dock bundles after pulling this version, run
`python3 scripts/install_prism_launchers.py` in `~/Projects/fclaude` on a Mac
with the Swift command line tools. The installer keeps the two app identifiers,
icons and Dock locations. It requires the existing per-user Prism bundles.

1. Configure an SSH alias in `~/.ssh/config`. Check the server's host key
   and verify key-based login from Terminal first. Keep credentials in SSH.
2. Select **从 SSH 导入** or add a single alias. Prism reads literal Host names
   from the local config and its Include files. Only saved entries are probed.
   Prism checks for `~/fclaude`, Python 3, tmux, Docker, a running container
   and the Prism service on loopback port 18083. The check installs nothing.
   For a fresh server, choose **一键部署** or press **P/F7** and confirm the alias.
   The reported duration includes SSH and service checks. Session counts include
   running and busy sessions. Refresh to check again.
3. Use Enter to connect. A single server opens immediately. With multiple
   servers, select a default to skip the picker or clear it to choose each time.
   In the TUI use A/F2 to add, I/F3 to import, E/F4 to edit, R/F5 to refresh,
   S/F6 to toggle the default, D/F8 to remove and Esc to leave. Removal requires
   confirmation and affects only the local list. Existing connections stay open.

The ignored file `.runtime/prism-servers.json` is created on the first change.
Until then the old `.runtime/studio-host` remains the starting entry. A rename
keeps the connection identity, while changing the SSH alias allocates a new one.
The existing primary console keeps its original loopback address. Additional
consoles have independent loopback ports, SSH Unix sockets and browser sessions.
Their local adapters check the request origin, forward only their own session
and stop after 20 minutes of inactivity. The local Web picker expires after
15 idle minutes. Reopen it from the Dock to start another management session.
To open in Chrome specifically, put the single word `chrome` in the untracked
file `.runtime/prism-browser`. Remove the file to use the Mac default browser.

### One-click installation on a fresh server

Use Ubuntu 22.04 or 24.04, or Debian 12 or 13, with systemd on x86-64 or
ARM64. The SSH account needs root or passwordless sudo, at least 4 GiB free
on the home and Docker filesystems, and access to apt, Docker Hub, GitHub releases and npm.
Keep the Mac awake and connected. You can close the picker while it runs.
Open the picker again to see progress. A job times out after 30 minutes.

The installer sends a checksummed package of Prism files over SSH, installs
missing dependencies, builds a Claude Code image and enables the loopback-only
`prism-console.service`. The non-root container has a one-CPU limit, 2 GiB
memory limit, and persistent home and workspace directories under
`~/fclaude/.runtime`. New containers use Docker's `none` network. They start
offline and never inherit another server's proxy, accounts or keys.
The original server is protected. An existing project, service, container
name or listener blocks installation. A marked standard installation only runs
verification again.

On a fresh installation select the runtime in the Web deployment dialog or
press **G** in the TUI confirmation screen. The default is `runc`. Choosing
standard [gVisor](https://gvisor.dev/docs/user_guide/install/) verifies a pinned
SHA-512 release for the host architecture, registers `prism-runsc` and reloads
Docker without changing the default runtime. Host Unix socket access is set to
`open` for the mounted Prism sockets. Deployment stops if registration fails.
Rechecking an existing installation preserves the current container, runtime
and sessions.

### Versions, updates and recovery

Hold Shift while launching either Dock app. Press **V** or choose **版本与审计**
to compare architecture, proxy topology, registered runtime, component hashes
and credential file access. The primary gateway keeps its runtime, network,
model backend and CLI. Standard servers use the host adapter and local sockets.
The common console, session manager and health checks support both deployments.

* **U** synchronizes the allowlisted components over SSH. A local change on
  the server stops the update. Prism checks Python syntax, installed bytes,
  imports and live status and session APIs. A failed check restores the changed
  files. **B** restores the previous component snapshot. Neither operation
  restarts services. Running processes load changes on their next start.
* **G** verifies the registered standard gVisor binary for AMD64 or ARM64.
  An upgrade of a managed registration may reload Docker configuration.
  Existing containers keep their running runtime. This action is independent
  of component rollback and unavailable on the protected gateway.
* **S** restricts access to existing managed credential files. No credential
  contents are sent to the picker. The private directory `.runtime/fleet`
  holds a component snapshot and at most 100 operation records containing
  the time, operation name and success flag. The manager shows the latest three.
  Session history and service logs are separate.

### Operations in the server picker

Hold Shift while opening either Dock app. Select a server and press **O**
in the TUI or click **运行管理** in Web. Both use the same operations.

* **R** refreshes the route, HTTPS region, resource usage and active tool
  versions. On the Mac VM the relay TCP time and end-to-end HTTPS time
  measure different requests. Host translation has separate networking.
  **X** checks the chain and **C** edits it. The entry must match the
  Mac SSH destination. Remote routes are managed per host.
* **M** enables checks every two minutes while logged in on the Mac. **D**
  pauses this server. Changes in availability, region or exit address trigger
  a notification. A short interruption between samples may go unobserved.
* **I** builds the shared Ubuntu tool image. **T** tests it in an isolated
  container without network or workspace mounts. The running sandbox keeps
  its current image until recreated. **P** tests and saves CPU, memory and
  PID limits. **A** applies them on eligible idle servers after confirmation.
* **B** creates a deployment snapshot. **V** checks the newest snapshot in a
  temporary directory. **O** inside this panel restores it to the same server.
  The restore checks runtime registration, image identity and service
  definitions before writing configuration. Resolve any mismatch first.
  New processes load restored files. Sign in again after restoring the
  Mac reconnect task.

Keep `~/.prism-backups` and `~/.prism-mac/recovery-keys` private and back
them up separately. The server payload is encrypted. The Mac reconnect
script and launch agent are integrity-checked but readable in the archive.
Workspaces, chat history, SSH keys and image layers require separate backups.

### Server health checks

On the protected primary, **H** or **健康检查** checks the internal Docker
network, gateway readiness and HTTPS from the sandbox. The image and text
checks run in separate Claude Code processes with tools and session persistence
disabled. Gateway preflight also runs before a new TUI connection or Web login.
Live traffic stays connected during checks. Proxy interruption drills are
available only on the standard servers.

Hold Shift when opening a Dock app. Select a standard server and press **H**
in the terminal or use **健康检查** in Web. The server list displays the current
runtime and configured adapters. A live check tests the console, Docker network
mode, loopback-only routing, proxy HTTPS, a short Astra reply, random colour
tiles and translation. Live checks and deployment verification can consume API
credits. A fresh offline installation verifies isolation and reports online
checks as untested. The optional host translator has its own network path.

Select **2** for runc or **3** for gVisor in the TUI health dialog, or choose
the corresponding Web drill. A drill requires an installed runtime and a
VLESS or SS-2022 upstream. It starts a disposable container with separate
sockets and a dedicated Xray process. It checks missing, invalid and unreachable
proxy settings, kills only the test proxy, checks IPv4 and IPv6 routing and
CONNECT refusal, and waits for automatic recovery. These are sampled checks.
The live workspace, home directory and model socket are never mounted into
the test container.

On standard servers Prism checks its managed Xray process every second.
After an exit, the replacement must pass the sandbox HTTPS preflight before
normal traffic resumes. Failed checks retry after 3, 6 and then 12 seconds.
Healthy connections keep the 60-second preflight interval. A failed proxy
connection can request an earlier check. No retry selects a different route.

Verification checks service activation, authenticated session access, rejection
of anonymous requests and reused tickets, Claude CLI and a temporary tmux
session. Your first interactive connection may require Claude login. Translation
is optional and uses the host's own `~/.config/prism/translation.env` with the
`FCLAUDE_TRANSLATE_*` settings. Keep this file private. Restart the Prism
service after configuring it. Until then use direct terminal input.

On failure Prism attempts to remove the service and container it just created.
It retains installed packages, the Docker cache and any recovered project data
in `~/.prism-install.*/recovery`. Refresh the server list before retrying.

### Optional host model and translation services

The optional [Luna template](../scripts/prism_cloud/translation.env.example)
uses the official Responses API directly from the host. Replace `@CONFIG_DIR@`
with the absolute path of the service user's private Prism configuration
directory. Keep `luna.key` and `translation.env` there with mode 0600.

The optional [Astra adapter](../scripts/prism_cloud/model.py) runs on the host
as `scripts/prism_model.py`. In its [systemd template](../scripts/prism_cloud/prism-model.service.in),
substitute the same user and absolute project directory as the console.
The adapter reads a private `~/.config/prism/model.json` (0600) containing
`host` (provider hostname), `model` (`gpt-6.3-astra`), `provider` (API key)
and `token` (an independently generated local credential of at least 32 characters).
When `.runtime/net/model.enabled` exists at container startup, Claude Code
can use `http://127.0.0.1:17892` as `ANTHROPIC_BASE_URL` with the local
credential as `ANTHROPIC_AUTH_TOKEN`. Only the host adapter has the provider
key. It reaches the Responses API through the existing proxy socket.
Neither template activates a provider on a new installation by default.

The optional [Keenable MCP](https://docs.keenable.ai/integrations/mcporter)
fallback is scoped to the Astra adapter. To opt in, create
`~/.config/prism/keenable.key` as the adapter user with mode 0600. Set its
contents to the literal `public` for keyless access or a Keenable API key for
authenticated access. Remove the file to disable it. The setting is read on
demand. A rejected key does not trigger a public retry.

For a news lookup, after the initial client WebSearch and two distinct
sequential retries all return empty or listing-only results, Prism may send
the last query to `https://api.keenable.ai/mcp` through the same proxy gate.
It sends no conversation history. Explicit domain filters, bounded searches,
parallel calls and detected sensitive query patterns suppress the fallback.
These checks cannot detect every sensitive term. Leave it disabled if queries
must stay with the primary provider. Supplementary results contain article
links and excerpts for the model to evaluate, without fetching full pages.
This setting has no effect on Codex.

### Configure terminal egress

Hold Shift while opening either Dock app. Select a standard server and press
**N**, then **S** in Terminal, or choose **网络保护 → 设置或更换代理** in Web.
Paste a VLESS URL with TLS or REALITY, or a Shadowsocks 2022 link without
plugins. HTTP(S) CONNECT and SOCKS5
URLs are also accepted. Prefer encrypted upstreams. The manager sends the
URL over SSH stdin. Only the target host stores it in `.runtime/upstream`
(0600). It is shared by all sessions on that server. Use **N → Enter** to
recheck or **N → D** to clear the proxy. The Web menu provides both actions.

The container has only loopback. A read-only socket mount links its local
CONNECT listener to the host relay. Only HTTPS tunnels on port 443 are
supported. Tools that ignore proxy variables cannot access the Internet.
The pinned Xray client uses a single VLESS or Shadowsocks outbound. Startup checks verify
interface isolation, IPv4 and IPv6 routing, then HTTPS to `api.anthropic.com`
through the proxy. No model key or prompt is sent. A failed check blocks
terminal launch. Configured upstreams are checked again every minute.
Installation downloads, SSH, the host's upstream hostname resolution and
optional host-side translation are outside this container policy.

## Prism Terminal

Use `:lang ja-JP zh-CN` in the composer or choose the language command in
the Web console. The first language controls both prompt translation and
Claude replies. The second controls only the reader. Preferences are per
session and apply to subsequent turns.

New Prism sessions start Claude with a session-only UserPromptSubmit hook.
It reads the locale from that tmux session and supplies the reply language
without reading prompt text or changing shared Claude settings. Existing
pre-upgrade sessions keep running. In these sessions Prism adds a visible
language hint to regular translated prompts. Direct keystrokes in older
panes retain the original CLI behaviour. Slash commands, confirmations and
tool output stay unchanged.

Run `./棱镜终端.command` from the Mac or `python3 scripts/fclaude.py studio` on
the host. An explicit `FCLAUDE_SSH_HOST` overrides the terminal picker for
one connection. For Web, register that alias first. Prism
automatically starts the host Airlock service if stopped, attaches to the
existing session, and preserves the sandbox session across disconnects.
Prism starts `claude` automatically only when creating a session. If the
native pane shows a shell, check any pending input and start `claude` manually
there (F2 switches panes). The Mac launcher retries an SSH connection failure
up to three times. Reconnecting never replays an input or a pending submission.

- F11 switches the Prism terminal between light and dark. Use `:theme light`,
  `:theme dark` or `:theme` in the composer if macOS intercepts F11. The host
  saves the preference for Prism terminal viewers. It does not change the
  shell profile or the color settings of programs inside the sandbox.
  The Web console and transcript share a separate Light/Dark button and
  remember the selection in the browser across tabs and reloads.
- Ctrl+T opens the session picker. Use arrows and Enter, / to search,
  N to create, R to rename, P to pin or a number to switch. Alt+1…9 and the composer commands `:sessions`,
  `:new name`, `:rename name`, `:switch 2` are also available. The Web header
  has the same session selector. Switching leaves the other processes running.
  Each session has its own Claude transcripts, input history, language settings
  and translation log. They share the same sandbox, workspace and model setup.
  Web tabs select independently. New Web sessions start on connection.
- Use `:close 2`, `:restore 2`, or `:delete 2` in the composer. Omit the
  number to manage the current session. In Ctrl+T highlight a session and
  press C to close, O to restore or D to delete. The Web selector has the same actions.
  Closing ends that session's Claude process and retains its transcript.
  Restoring reopens the latest conversation. F4 only detaches the viewer.
  The main session cannot be closed or deleted through these controls.
  Processing is inferred from Claude's visible activity, pending input and
  translation work. If status cannot be verified, destructive actions stop.
  To delete a closed session, confirm and type its exact name within 90 seconds.
  This removes its private Claude directory, local translation and input history.
  Shared workspace files, temporary uploads and provider records are separate.
- Copy a screenshot, then press Ctrl+V in the Mac launcher or ⌘V in either
  Web composer. Delete the attachment marker to cancel. Up to four PNG files
  (8 MiB each, 24 MiB total per session) can be staged in host memory for
  15 minutes. Only submission writes the images to the sandbox under
  `/tmp/prism-paste` and includes them in the Claude request. Files older than
  a day are removed at the next upload. The model and Claude transcript may
  retain submitted images. The translator receives only the accompanying text.
  The standard server adapter in `scripts/prism_cloud/model.py` accepts embedded
  images in user messages and tool results. It rejects remote image URLs.
  Other deployments need a vision-capable model and compatible adapter.
- The translator streams partial text for prompts and completed assistant
  replies. Partial text is temporary. Only the final validated translation can
  be submitted. Tool output remains in the original language.
- In the TUI use Ctrl+J or Alt+Enter for a line break, Ctrl+O to preview,
  Ctrl+Z / Ctrl+Y to undo / redo, Ctrl+X to remove the last screenshot,
  and Ctrl+B to rotate the attachment order. Use Alt+Left / Right for width
  adjustments or `:split 55` to remember a 55% left pane for this session.
  Ctrl+E expands the editor. Enter there opens review. In review, Tab
  jumps between the original and translation, arrows and PgUp/PgDn scroll,
  Ctrl+E edits the source and Ctrl+O edits the translation. Typing ordinary
  letters starts a translation edit with the first letter intact. Enter saves
  that edit for review. Esc returns from review to the source. After uncertain
  delivery, verify before explicitly
  pressing Ctrl+S. Ctrl+R candidates stay separate until selected with Enter.
  Ctrl+K searches commands in the composer. Try `:layout auto`, `split`,
  `stack`, `original` or `mirror`. Automatic mode uses two columns at 118
  columns or wider, stacks panes at 32 rows or taller in narrower windows,
  and otherwise shows the original. F1 opens scrollable help.
  Ctrl+V stages a Mac screenshot. Ctrl+P shows attachment details even
  during upload. Submission waits for attachments to finish and requires
  another explicit keypress. Use arrows to select and reorder, D to
  remove, Enter to preview a recently pasted image on the same Mac connection.
  The host saves one private TUI draft per session, including unsent text and
  pending translations. Concurrent TUI editors share that file. Ctrl+C clears
  ordinary input. Use `:tr` to edit the preview or `:cancel` to discard it.
  Screenshot markers still expire and may need to be pasted again.
- Prism reports unread replies, background completions, translation failures
  and detected approval prompts. Permission detection uses terminal text and
  can miss short prompts. Mac and browser system notifications are opt-in
  from the command palette and contain only the session name and status.
  The Mac setting applies per viewed session and the Web setting per tab.
  Use “测试系统通知” to test without enabling recurring notifications.
  On first use the Mac launcher builds a local Prism notification helper
  with swiftc and codesign. Allow Prism in System Settings → Notifications.
  Focus mode may suppress banners even after delivery to Notification Center.
- An explicit submission carries an ID. If delivery fails, check the terminal
  and retry the unchanged draft. A stored receipt confirms prior delivery.
  If delivery was interrupted after the server claimed the request, Prism
  refuses to replay that ID. Editing and resubmitting is a new action.
- Type in the input pane and press Enter to translate and submit. Use
  `:p <text>` to preview, then `:send` to submit that exact translation.
  Use `:m` for multiline input, `:undo` to remove the last line and `:end` to
  preview. Multiline bracketed pastes also go to preview. Use `:edit` to
  revise the source and preview again, `:cancel` to discard the draft, `:re` to
  re-translate the latest reply, `:lang <sb> <mr>` to switch languages live,
  `:copy` / `:copy-en` to copy the focused reply cleanly without split-pane
  selection artifacts, and `:status` to check queue/model state. Composer input
  history is saved after each completed line (`0600`), including when leaving
  with F4. Ctrl+R searches previous input in the composer.
- F9 / F10 copy a matched visible reply or fall back to the latest. With Mac
  `棱镜终端.command`, a private Unix socket forwarded over the viewer's SSH
  connection lets the trusted host send up to 4 MiB of UTF-8 to `pbcopy`.
  Copy requests cannot read the Mac clipboard. This requires local Python 3 and SSH Unix
  socket forwarding. If the Mac does not acknowledge a copy, Prism says so.
  Direct terminal launches use the terminal's clipboard support instead.
  The tmux buffer and private `.runtime/airlock/last_reply.md` retain a copy.
  F12 switches between native terminal text selection and mouse scrolling.
- F1 shows the shortcuts. F8 (or `:full`) opens a scrollable full-width popup
  reader with previous/next arrows, Tab for original/translation, / to search,
  c to copy and q to close. The right
  status bar tracks pending prompts, previews and replies, including retries.
  A short transient translator failure may trigger one additional translation
  request. Prism never retries delivery to Claude.
  Scroll over either terminal pane or use Page Up and Page Down with zero-flicker
  synchronized updates (DEC Mode 2026). Ctrl+Home jumps to the oldest retained
  line; F5 returns to live output. Automated delivery is blocked while the
  native pane is in copy mode.
- F7 searches the bilingual history. Press Enter to search, n or N for the
  next or previous match, Esc to finish and F6 to switch back. On Mac
  keyboards, use Fn with function keys as necessary and Fn+↑ / Fn+↓ for paging.
- Ctrl+G or F2 switches between the composer and native Claude Code. Direct
  keystrokes there go straight to Claude, including permission decisions.
  F3 zooms the selected pane. F4 or `:q` closes the terminal view.
- On the left, Claude Code is interactive. The right pane reads the visible
  terminal rows, matches Prism prompts and completed replies against recent
  translations, and translates common UI labels locally. It makes no network
  requests. Tool calls, command output, errors, native input and unmatched
  text stay in the original language. Only Prism input and completed replies
  use the existing translation service.
- The split layout places both panes side by side. The bottom composer spans
  the full window. Long translations expand into adjacent blank rows and show
  `… F8` if more text remains. F6 switches to the bilingual transcript and back. It loads the last 200
  records of the active profile and follows new entries. On the Linux gateway use `python3 scripts/fclaude.py mirror --both -f`
  for a read-only bilingual tail.
