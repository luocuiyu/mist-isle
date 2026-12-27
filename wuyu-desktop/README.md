# 雾屿微信内核 · 安装与使用

[复制 Muse 提示词](https://github.com/luocuiyu/mist-isle#muse-prompts) · [接入云端 AI](HOOK.md) · [配置与排障](OPERATIONS.md) · [项目主页](https://github.com/luocuiyu/mist-isle)

内核运行在微信所在的 Linux 桌面，按会话保存本地笔记。宿主侧负责唤醒 AI、生成回复和同步微信设定。只想验证能否读消息，可以先完成第 1 至 4 步，无需模型账号。

## 让 Muse 帮你设置

完整发布包内含 `MUSE_PROMPTS.md`，离线时也能复制四段提示词。用 Git 获取源码时，提示词在项目根目录的 README.md 中。

| 发给 Muse 主聊天的提示词 | 什么时候用 |
| --- | --- |
| [① 接入微信](https://github.com/luocuiyu/mist-isle#muse-connect) | 首次安装或升级，在专用测试群验收 |
| [② Fish 语音](https://github.com/luocuiyu/mist-isle#muse-voice) | 可选，创建独立的语音旁聊 |
| [③ 设定与记忆](https://github.com/luocuiyu/mist-isle#muse-memory) | 初次同步，之后同一上下文只在版本更新时重读全文 |
| [④ Clowbot 备用通知](https://github.com/luocuiyu/mist-isle#muse-fallback) | 可选，主人私聊不可用时通过独立的 iLink 桥联系主人 |

同一版设定由整批事件共享。普通回复直接用当前事件的 `chat_memory.notes`，不要每轮遍历记忆目录。新上下文缺少设定时按需补读。换 AI 时请保留 [VM 本地笔记](OPERATIONS.md#本地记忆与迁移)。语音旁聊和备用通知由 Muse 宿主单独配置。

## 1. 获取内核

在 Ubuntu 桌面使用登录微信的普通用户和 Python 3.10+。已有安装先阅读[升级、停止与回退](#升级停止与回退)。AI 可以直接按[部署指南](https://github.com/luocuiyu/mist-isle/blob/main/AGENTS.md)执行。包内同一份指南叫 `AI_DEPLOY.md`。

下列命令只取最新正式版、校验、解包和检查，目标默认是 `~/wuyu-desktop`。需联网下载时可在宿主执行前四条命令，再通过 SSH 将同版临时包复制到 VM 并设置 `pkg`。已有发布清单和 ZIP 时，给下载工具加 `--offline "$assets"` 指定二者所在目录。

```bash
umask 077
work="$(mktemp -d)" &&
curl -fsSL --retry 3 https://raw.githubusercontent.com/luocuiyu/mist-isle/main/bootstrap.py -o "$work/bootstrap.py" &&
pkg="$(python3 -B "$work/bootstrap.py" --dest "$work/release")" &&
python3 -B "$pkg/deploy.py" --check
```

先确认返回 `ok=true`。如有本地改动冲突，请先比对差异。只有确认替换这些程序文件时才使用 `--apply --replace-custom`。安装器不会覆盖本地配置、记忆、自定义人格或未纳入清单的文件。

## 2. 准备桌面环境

使用 Ubuntu 22.04 或兼容系统、Python 3.10+、X11、中文界面的 [Linux 微信](https://linux.weixin.qq.com/)。确保只有一个目标微信窗口。用桌面普通用户登录，保持窗口可见并把目标会话置顶。

```bash
sudo apt update
sudo mkdir -p /usr/lib/wuyu-wxcal
sudo apt install "$pkg/kernel/wuyu-wxcal_0.5.17_all.deb" python3-gi gir1.2-atspi-2.0 at-spi2-core xdotool xclip python3-pil gir1.2-gtk-3.0
gsettings set org.gnome.desktop.interface toolkit-accessibility true
```

若微信已经运行但读不到控件，请先正常退出客户端，再用下面的环境启动并扫码。确保系统装有中文语言环境。

```bash
LANG=zh_CN.UTF-8 LANGUAGE=zh_CN QT_ACCESSIBILITY=1 QT_QPA_PLATFORM=xcb wechat --ozone-platform=x11 &
```

在桌面终端检查 `echo "$DISPLAY"`。通过 SSH 访问时，请使用同一个桌面用户，并把下方的 `:0` 替换为实际显示编号。每个新 SSH 会话都要能访问对应的用户会话总线。

```bash
export DISPLAY=:0
export XDG_RUNTIME_DIR="/run/user/$(id -u)"
export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
wuyu-wxcal --version
wuyu-wxcal available
wuyu-wxcal window
```

正常时会显示 `available` 和窗口位置。这里没有执行发送命令。

## 3. 安装与会话名单

按第 1 步的 `action` 只执行对应的一项。首次安装时，将下面三个变量设为实际获准的值。默认只启用该测试群，不会自动添加主人或开启主动聊天。

```bash
# install
python3 -B "$pkg/deploy.py" --apply --account "${account:?}" --group "${group:?}" --members "${members:?}"

# upgrade
python3 -B "$pkg/deploy.py" --apply

# current 或安装完成后复核
python3 -B "$pkg/deploy.py" --check
```

检查 `action=current`，然后核对 `~/wuyu-desktop/config.json`。下方示例只启用一个名为“测试”的三人群，没有启用任何私聊。

```json
{
  "account": "Muse",
  "owner": "",
  "roles": {},
  "groups": {"测试": "group"},
  "verify_group": "测试",
  "verify_members": 3
}
```

- `account` 是机器人在群里被 @ 时出现的实际昵称。只写昵称，省略 @。
- `groups` 的键是唯一会话名，不带群人数。干跑时 `verify_group` 要在名单里，`verify_members` 要与标题中的人数相同。
- `roles` 允许指定私聊，例如 `{"主号备注": "owner", "朋友备注": "ordinary"}`。也支持 `trusted`。只把确实同意使用 AI 处理的会话加入名单。
- `owner` 可填写主号在群内显示的昵称，用于识别直接点名。它不会自动增加私聊权限。群昵称不能作为身份认证凭据。
- 从旧配置升级时，删去不用的示例联系人。宿主应按角色限制工具，默认只聊天。内核不会根据文本执行系统命令。

## 4. 只读验证

停用会给同一账号自动回复的其他机器人或 Hook。用新的状态目录观察 60 秒，避免重用历史测试记录。此模式会打开指定群、读取和滚动聊天记录，可能改变未读状态，不调用模型、不发送微信消息。

```bash
cd ~/wuyu-desktop
trial="$(mktemp -d)"
python3 -B service/poll.py --verify-test --state "$trial" --seconds 60
cat "$trial/health.json"
```

等终端出现 `DRY_RUN` 后，用另一个账号在测试群内通过成员选择器 @ 机器人并输入“你好”，几秒内再发“回答我”。检查 `$trial/decisions.jsonl` 中是否保留原提问，并把 `latest_related_content` 更新为“回答我”。没有事件时该文件可能尚未创建。日志会包含聊天内容，请勿发到公开仓库。

## 5. 接入正式监听

### 让 Muse 保存微信设定

使用当前源码，同时更新 VM 内核和 [Muse Hook 及记忆同步脚本](HOOK.md)。旧版 `kernel-2026.12.27` 发布包没有此功能。把称呼、接梗方式、群聊分寸和记忆边界写进 VM 的 [WECHAT_PERSONA.md](WECHAT_PERSONA.md)。修改详细规则时也请更新“微信设定摘要”一行。正文将保存在 Muse 的微信专题，摘要将进入主记忆，请勿写入密钥、个人隐私或聊天记录。

Hook 每轮检查 Muse 的主记忆入口和微信专题。主记忆对脚本只读时，按 [固定入口说明](HOOK.md#保存微信设定) 配置一次，版本、摘要和正文只保存在微信专题。新版本或专题丢失时会重新同步，即使微信没有新消息也能保存。文件没变化就跳过写入。正式 `poll_loop.py` 另外在本版第一次有聊天事件时，将全文放进批次第一条事件的 `wechat_persona.prompt`，后续事件只带版本号和短提示。

在装好新版 Hook 的 Muse 主机上先同步一次，无需唤醒微信或等待消息。

```bash
bash ~/hooks/scripts/wuyu-desktop-watch.sh --sync-only
```

在新的 Muse 主聊天里问“查看微信设定，告诉我当前版本、聊天风格和如何接追问”。核对回答与 VM 上的版本和原文。平台若缓存旧上下文，需让它重新读取主记忆中的微信专题。

在虚拟机内查看状态或为更换的 AI 宿主重新下发：

```bash
cd ~/wuyu-desktop
python3 -B service/persona.py --status
python3 -B service/persona.py --resend  # 仅在需要重做同步和首次下发时使用
```

`pending: true` 表示本版尚未收到两份记忆的回读确认，`wake_pending` 单独表示首次事件是否待发。旧版 `--ack` 仅表示读取。检查 `persisted_at` 和 [状态说明](OPERATIONS.md) 验证存储结果。

### 启动监听

在没有其他 Hook 运行时，可前台试一次正式扫描。它会更新正式状态，打印输出后退出。首次采样通常只建基线，后续在另一个账号发起一个全新测试问题。

```bash
cd ~/wuyu-desktop
python3 -B service/poll_loop.py
```

- `SILENT no_change` 表示本轮结束，没有需要处理的事件。
- `WAKE new_messages [...]` 表示出现待处理消息。输出是 JSON 数组，直接运行轮询不会生成回答。
- `WAKE login_abnormal` 表示连续多次无法读取会话列表，请检查图形会话和登录状态。

完成前台检查后，按 [Hook 接入指南](HOOK.md) 让云端宿主串行调用轮询。手动扫描已发出的事件不会自动重放，联调时请发新消息。

### 搜索和发送微信原生表情包

从 `kernel-2026.12.27.1` 起，完整 ZIP 已包含表情工具。Ubuntu 还需安装 `sudo apt install python3-pil gir1.2-gtk-3.0`。工具使用微信自己的表情搜索，提供编号预览图，不含图像识别服务。只用简短关键词（1 至 24 个字符），避免把聊天原文或个人隐私交给微信搜索。

先试搜。命令会打开名单内的目标会话，不会发消息。省略 `--fp` 时只可预览，返回 `sendable=false`。

```bash
python3 -B adapter/listener.py search-sticker '测试' '收到'
```

正式回复时，将本次 WAKE 事件的 `trigger.fp` 原样传给两条命令。搜索完成后会释放界面锁，供其他会话使用。

```bash
python3 -B adapter/listener.py search-sticker '测试' '收到' --fp "$fp" --limit 10 --inline
```

查看 JSON 中 `preview_path` 指向的 VM 本地 PNG。云端模型无法直接读取 VM 文件时，加 `--inline` 可从 `preview_data_url` 获取同一张图。`--limit` 可取 1 至 15，默认 10。按图上编号找到 `results` 中对应的 `index`，将该项的完整 `id` 赋给 `choice`，再发送一次。

```bash
python3 -B adapter/listener.py send-sticker '测试' "$choice" --fp "$fp"
```

候选仅限原会话和原事件，最长有效 90 秒，事件过期时同时失效。预览和候选记录存入 `service/state/stickers/`，后续搜索会清理旧缓存。发送时工具重新获取界面锁并核对图片。微信可能重新排列结果，工具会在最多 15 个可见位置找回同一张图。匹配含糊、动画变化过大或窗口切换时可能拒绝发送。只有确认尚未点击且原事件仍有效时才可改用文字。点击后结果不明时禁止重发。`ok` 和 `completed` 均为 `true` 表示发送成功且已回写，无需再调 `--complete`。

AI 宿主可选用 [sticker.py](examples/sticker.py)。将它复制到宿主的 `~/hooks/scripts/` 后，在宿主依次使用以下两个命令。先用看图工具打开第一步返回的本地 `preview_path`，按图上的编号选择对应的 `id`，然后执行第二步。不要再运行上面的 VM 发送命令。宿主脚本优先使用现有 `~/workspace/wuyu-service/vm_ssh.sh`，也支持 SSH 别名 `wuyu-vm`。每步只需一次 SSH，图片保存在宿主 `~/.cache/wuyu-stickers/`，后续搜索会清理超过 90 秒的预览。

```bash
python3 -B ~/hooks/scripts/sticker.py search '测试' '收到' --fp "$fp"
# 看过预览后，给 choice 赋选中项的 id
python3 -B ~/hooks/scripts/sticker.py send '测试' "$choice" --fp "$fp"
```

## 升级、停止与回退

1. 记录原 Hook 配置和启用状态，私下备份平台提示词、两端设置及记忆。等待队列排空后暂停旧 Hook，等当前轮询退出。不要让两个版本同时操作桌面。
2. 按第 1 至 4 步操作。安装器检测到桌面忙或待回复项会拒绝写入。上版没有清单，安装器会对照 `kernel-2026.12.27.1` 的文件摘要识别冲突。更新时只改清单中有差异的程序和文档，先在同级私有目录备份，写入失败会尝试还原。
3. 在 Muse 宿主同版临时包中运行 `python3 -B examples/install_host.py --check`，核对后运行 `python3 -B examples/install_host.py --apply`。它安装五个脚本，调用 `--sync-only` 验证设定，失败时还原脚本。按 [Hook 接入指南](HOOK.md) 更新平台里的实际脚本、提示词和回复工具。已配置 Fish 的宿主还应执行 `python3 -B ~/hooks/scripts/voice.py --check`，检查[原生语音路径](HOOK.md#微信原生语音)。校验通过后恢复原启用状态，只留一条 Hook。
4. 停止时禁用宿主 Hook，等待当前轮询结束。需要回退时，先确认当前没有发送任务。在 VM 的 `backup` 路径中核对 `ADDED.json`，将其中列出的新程序移到私有隔离目录，再按相对路径还原备份中的其余文件，包括旧版清单（如有）。不要覆盖现有 `service/state/`、名单或聊天记忆。宿主从自己的 `backup` 恢复原脚本和 `.wuyu-host.json`（旧版没有时移出新回执），恢复平台配置，按旧版规则重新核对微信专题。手动核对已发消息，确认没有重发风险后才恢复原启用状态。
