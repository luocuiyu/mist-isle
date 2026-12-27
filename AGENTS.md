# 给接手雾屿部署的 AI

用户发来 https://github.com/luocuiyu/mist-isle 要求接入、部署或更新时，请直接在已授权的环境执行下列流程，直到验证完毕。只给了链接且看不出是否要安装时，先确认用途。只要求阅读或审查时不要改设备。不要把操作清单转交用户逐条执行。

微信所在的 Linux 桌面称为 **VM**，运行 Muse Hook 的 Linux 账户称为 **宿主**。两者可以是不同的机器。命令按 Bash、Python 3.10+ 编写。使用各自的普通用户，只有安装缺失的系统依赖时才需要管理员权限。默认安装到 VM 的 `~/wuyu-desktop`。不要直接将仓库克隆或解压到运行目录。

## 1. 定位已有实例

- 先查现有 `wuyu-desktop-watch`、宿主 `~/hooks/scripts/`、可执行的 `~/workspace/wuyu-service/vm_ssh.sh` 或 SSH 别名 `wuyu-vm`，并通过同一连接检查 VM 的用户、目录和桌面。沿用现有通道，不改密钥。首次接入按包内 `HOOK.md` 第 1 节用公钥配置 SSH，核实设备和主机指纹。无权限或缺连接入口时只向用户索取缺失的授权或设备信息。
- 先记录原 Hook 是否启用、调度和提示词，做私有备份。检查在途任务，等队列排空后暂停原 Hook，等本轮退出再执行安装。若还有待回复或正在发送，让旧版处理完再试。不要删除状态或强杀任务。若是非默认目录、独立状态路径或自定义连接方式，先核对实际路径和差异，不要另起一套。
- 保留 VM 的 `config.json`、`service/state/`（含按会话保存的记忆）、自定义 `WECHAT_PERSONA.md` 和宿主原有记忆。不要把私聊、密钥或日志发到仓库。此任务不授权注册 Fish、接入备用 Bot、扩大名单或向任意会话发测试消息。

## 2. 只取一次最新正式版

在有 GitHub 访问能力的一端执行。若已取得本仓库，从根目录用 `python3 -B bootstrap.py --dest "$work/release"` 也可以。下载工具只解包到空目录。它先读最新 `release.json`，按固定标签取 ZIP，再校验包、版本、提交和每个文件。

```bash
set -eu
umask 077
work="$(mktemp -d)"
curl -fsSL --retry 3 https://raw.githubusercontent.com/luocuiyu/mist-isle/main/bootstrap.py -o "$work/bootstrap.py"
pkg="$(python3 -B "$work/bootstrap.py" --dest "$work/release")"
printf '%s\n' "$pkg"
```

若无法直连，在能联网的一端从 [最新发布](https://github.com/luocuiyu/mist-isle/releases/latest) 同一标签下载 `release.json` 和其中指定的 ZIP，使用 `--offline "$assets" --dest "$work/release"`。校验失败即停。把同一个解包目录通过已授权的 SSH/SFTP 复制到另一端新建的私有临时目录。两端核对 `RELEASE.json` 的 version 和 commit 一致。执行后续命令时，`pkg` 均指该端临时包的绝对路径。跨工具调用时保存路径或重新赋值。不要在两端各取一次 latest。

例如在宿主使用已核实的 SSH 别名时可直接执行以下命令。只有封装脚本时使用其对应的文件传输通道。

```bash
remote="$(ssh -o BatchMode=yes wuyu-vm 'umask 077 && mktemp -d')"
[[ "$remote" =~ ^/tmp/[A-Za-z0-9._-]+$ ]] && [[ "$remote" != /tmp/.. && "$remote" != /tmp/. ]] || exit 1
scp -rq "$pkg" "wuyu-vm:$remote/"
printf 'VM pkg=%s/wuyu-desktop\n' "$remote"
```

## 3. 在 VM 安装或更新

先执行 `python3 -B "$pkg/deploy.py" --check`。查看 JSON 的 `ok`、`action`、`changes`、`missing_commands`。预检不写配置。按包内 `README.md` 第 2 节补齐缺少的桌面依赖，使用包内 deb。确认微信已登录、普通用户 X11、中文界面、AT-SPI、用户总线和窗口可用。在真实 SSH 环境核实 DISPLAY。默认 :0，其他编号要在轮询、回复和表情远程命令中保持一致。需要本人扫码时让用户完成这一步。

- `install` 表示新装。从授权信息确认机器人被 @ 的昵称、唯一专用测试群名和实际人数，缺少才一次性询问。设置对应变量后执行 `python3 -B "$pkg/deploy.py" --apply --account "$account" --group "$group" --members "$members"`。默认只开该测试群。不要猜主人身份。
- `upgrade` 表示已有安装。执行 `python3 -B "$pkg/deploy.py" --apply`，记录返回的私有备份路径。`previous=legacy` 表示没有版本清单，先检查差异，特别留意私改的程序。保留原配置，不再传初装参数。
- `current` 表示程序已是目标版，继续核验宿主、依赖与 Hook。任何未解决的本地程序冲突先比对差异，禁止默认使用 `--replace-custom`。保留自定义人格，向用户说明需要合并的差异。遇忙等待并重试，无进展时报告具体阻塞。
- 重跑 `--check` 应得到 `current`。在 VM 运行下列检查。以实际显示编号代替示例。旧配置缺少 `verify_group` 或 `verify_members` 时先核实，必要时用只包含已授权测试群的临时配置设置 `WUYU_CONFIG`，不要改生产名单或默认认定群名为“测试”。

```bash
cd "$HOME/wuyu-desktop"
export DISPLAY=:0
export XDG_RUNTIME_DIR="/run/user/$(id -u)"
export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
python3 -B -c 'import gi; gi.require_version("Atspi", "2.0"); from gi.repository import Atspi'
wuyu-wxcal --version
wuyu-wxcal available
wuyu-wxcal window
trial="$(mktemp -d)"
python3 -B service/poll.py --verify-test --state "$trial" --seconds 60
cat "$trial/health.json"
```

只读验证可能切换会话或改变未读状态，使用授权测试群。检查 completed、扫描次数和失败数。没有新消息只能证明监听健康。不要把真实轮询当干跑。

## 4. 在 Muse 宿主更新并接管

1. 使用运行 Hook 的账户，确认 `$HOME` 指向实际记忆目录。执行 `python3 -B "$pkg/examples/install_host.py" --check`。遇到自定义脚本先私下比对并保留必要适配，明确允许替换后才可加 `--replace-custom`。
2. 执行 `python3 -B "$pkg/examples/install_host.py" --apply`。它安装或更新五个脚本，并调用 `--sync-only` 回读验证。核对 `ok=true`、`persona_version` 和 VM 上 `python3 -B service/persona.py --status` 的版本。主记忆只读时按 `HOOK.md` 的“保存微信设定”用平台记忆工具添加固定索引，再重试。每个新上下文只读一次同版设定，后续按版本更新。聊天笔记继续从 VM 按会话读取。
   对已使用 Fish 的实例，按 `HOOK.md` 第 5 节配置原生语音，执行 `python3 -B ~/hooks/scripts/voice.py --check`，核对脚本位置、ffprobe、SSH 二进制输入和 VM 依赖。同步第 3 至 5 节的实际 Worker 规则。不得为验收创建新账号或向未授权的会话发送消息。
3. `platform_hook=unmanaged` 表示还需要你使用 **Muse 平台的 Hook 管理工具**。按 `examples/hook-config.example.json` 查找并更新原 Hook，首次才创建。若平台保存脚本正文，必须同步新版正文。按 `HOOK.md` 第 3、4 节更新实际 Worker 提示词和工具入口，保留权限边界，移除旧版分开发送和 `--complete` 的指令。核实运行环境提供 `HATCH_HOOK_RUNTIME`、`wake`、`silent`。保留单条串行监听，间隔 5 秒，脚本超时 60 秒。
4. 仅当检查通过且用户授权启用时启用。升级时恢复原启用状态。确认平台回读到正确脚本、提示词及调度，检查实际运行记录。只有明确授权实发测试时才用指定测试群验证新的一次原生 @，核对同一 fp 的唤醒、发送确认和实际接收，确认只回复一次。未授权时等待自然事件或标注实发未验证。不能以 pending 清空代替送达证明。

## 5. 失败回退与交付

安装器出错先检查非零退出码及 JSON。写入异常会尝试恢复原程序。若后续检查失败，在 Hook 暂停期间按 `README.md` 的“升级、停止与回退”恢复与原版本匹配的 VM 文件、宿主脚本和平台提示词，核对设定后恢复原状态。不要回滚聊天记忆和发送回执。首次安装失败保持监听关闭。不要重复发送结果未知的消息。

最后简报安装或升级、旧版和新版、提交、配置与记忆是否保留、备份位置、只读扫描结果、宿主设定版本、Hook 条数及运行状态、是否有实发回执。缺少执行终端、设备访问或平台权限时，明确已完成哪一端和还缺哪一项。下载成功、脚本安装成功和真实接管分别报告。
