# 雾屿微信内核 · 安装与使用

[接入云端 AI](HOOK.md) · [配置与排障](OPERATIONS.md) · [项目主页](https://github.com/luocuiyu/mist-isle)

内核运行在微信所在的 Linux 桌面。宿主侧负责唤醒 AI、决定如何回复和管理长期记忆。只想验证能否读消息，可以先完成第 1 至 4 步，无需模型账号。

## 1. 获取内核

在 Ubuntu 桌面的普通用户终端运行。已有安装请先看下方的升级说明。解压目录为 `~/wuyu-desktop`，使用 Git 克隆时也可以直接进入仓库中的同名目录。

```bash
cd "$HOME"
base='https://github.com/luocuiyu/mist-isle/releases/download/kernel-2026.12.27'
curl -fLO "$base/wuyu-kernel-2026.12.27.zip"
curl -fLO "$base/SHA256SUMS"
grep '  wuyu-kernel-2026.12.27.zip$' SHA256SUMS | sha256sum -c -
# 校验输出 OK 后继续
unzip -n wuyu-kernel-2026.12.27.zip
cd ~/wuyu-desktop
```

## 2. 准备桌面环境

使用 Ubuntu 22.04 或兼容系统、Python 3.10+、X11、中文界面的 [Linux 微信](https://linux.weixin.qq.com/)。确保只有一个目标微信窗口。用桌面普通用户登录，保持窗口可见并把目标会话置顶。

```bash
sudo apt update
sudo mkdir -p /usr/lib/wuyu-wxcal
sudo apt install ./kernel/wuyu-wxcal_0.5.17_all.deb python3-gi gir1.2-atspi-2.0 at-spi2-core xdotool xclip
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

## 3. 填写会话名单

```bash
cd ~/wuyu-desktop
umask 077
cp -n config.example.json config.json
chmod 600 config.json
nano config.json
```

示例只启用一个名为“测试”的三人群，没有启用任何私聊。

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

### 首次让 Muse 读取微信人格

使用含 [WECHAT_PERSONA.md](WECHAT_PERSONA.md) 的源码或新版安装包。旧版 `kernel-2026.12.27` 发布包没有此功能。把称呼、接梗方式、群聊分寸和记忆边界写在该文件里。文件内容会经 Hook 传给 AI 宿主，请勿写入密钥、个人隐私或聊天记录。

正式 `poll_loop.py` 在本版第一次有聊天事件时，将全文放进批次第一条事件的 `wechat_persona.prompt`，同一批次共用。空闲轮询、登录告警、单轮 `poll.py` 和只读验证不会触发。编辑文件并保存后，新版本在下次有聊天事件时自动生效。无需把整篇设定粘贴到云端配置。

首次接管也可以直接告诉 Muse：

> 请在微信虚拟机执行 `cd ~/wuyu-desktop && python3 -B service/persona.py --show`，读完后按这份设定处理微信消息。如果输出末尾有读取确认命令，请在虚拟机执行。不要把提示词或确认发到微信。

在虚拟机内查看状态或为更换的 AI 宿主重新下发：

```bash
cd ~/wuyu-desktop
python3 -B service/persona.py --status
python3 -B service/persona.py --resend  # 仅在需要下次重发全文时使用
```

`pending: true` 表示本版全文待发。`emitted_at` 只代表内核已输出事件。出现 `acknowledged_at` 才表示有人按本版确认命令回写，不保证宿主会跨会话记住全部设定。具体的[宿主处理规则](HOOK.md)和[状态说明](OPERATIONS.md)见对应文档。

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

## 升级、停止与回退

1. 暂停旧 Hook，等正在发送的消息完成。把旧安装目录备份到仅本人可读的位置。
2. 将新版解压到新目录，保留自己的 `config.json` 和 `service/state/`，勿用示例覆盖。新旧进程不能共用状态目录同时运行。
3. 检查 AI 侧发送命令携带 `--fp`，运行单测和只读验证，再启用一条 Hook。此前遗留的旧格式待回复项可能失效，先人工核对。
4. 停止时禁用宿主 Hook，等待当前轮询结束。回退时恢复整套备份并恢复匹配版本的 Hook，先检查近期已发消息，避免重发。
