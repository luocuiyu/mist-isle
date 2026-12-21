# 雾屿 · Mist Isle

Linux 桌面微信与 QQ 消息控制台。沿用蓝鲸图标与原有消息引擎，用独立的用户目录、服务和控制台管理会话、模型、长期记忆及更新。

[下载最新版本](https://github.com/luocuiyu/mist-isle/releases/latest) · [反馈问题](https://github.com/luocuiyu/mist-isle/issues)

![雾屿 Linux 工作概览](docs/overview.png)

## 安装

适用于有图形会话、systemd 用户服务和 WebKitGTK 4.1 的 Ubuntu 24.04。下载 Release 的 .deb，在文件所在目录运行以下命令，APT 会安装系统依赖。

```bash
sudo apt install ./mist-isle_0.5.0_all.deb
mist-isle
```

使用普通桌面用户打开雾屿。无需 OpenMausBot、FishDesk、旧登录服务或导入原机器的数据。首次运行默认关闭消息通道，安装不会登录账号、发送消息、覆盖旧配置或启用自动回复。

## 首次接入

1. 在「模型与人设」填写 OpenAI 兼容接口的基础地址和模型名称。默认地址指向本机，模型本身需另行提供。测试按钮只发送一条测试提示。启用云端模型后，授权会话的内容会传给所选服务。
2. 打开「通道连接」。向导检测系统客户端和已有的用户级客户端。缺少客户端时，点击下载，雾屿从腾讯官方地址获取适合 amd64 或 arm64 的 deb，检查包名与架构后打开系统安装器。授权安装并扫码登录。没有图形包安装器时，可用 apt 安装下载目录中的文件。若下载或校验失败（包括 QQ 下载站返回 403），向导将打开官方页面。也可手动获取 [微信](https://linux.weixin.qq.com/) 或 [QQ](https://im.qq.com/linuxqq/index.shtml)。
3. 启用所需通道并保存。在「会话管理」添加允许的对象。每个通道只能设置一位主人。普通群仅在提及时响应，自由群按模型判断参与。
4. 停止其他自动回复程序，再在「工作概览」启动。勾选登录时启动可在下次登录时自动运行。关闭窗口不停止消息服务。使用「服务日志」检查连接。
5. 先使用自己的测试会话验证收发。微信发送结果不确定时请在手机核对。重发必须手动确认。

### 通道边界

- **微信桌面直连（实验）** 使用中文 Linux 微信的 AT-SPI 和 X11 / XWayland 接口。请通过向导打开微信，保持唯一备注、会话列表和窗口可见，建议将目标置顶。只处理启动后列表预览变化且能核对方向和正文的最新文本。启动时跳过旧消息。重复相同内容、长文本、密集消息、被遮挡的窗口或不同客户端布局可能漏读，群聊仅按填写的昵称匹配提及。发送可能切换前台窗口。屏幕边缘采样只在内存中判断方向。桌面回显不代表对方已读。
- **微信兼容桥接** 可选用本机的 weagent 与 ui_bridge 接口。需要有效的读取和发送令牌、真实会话 ID 及已配置好的桥接环境。已有路由需在桥接端维护。
- **QQ** 需要可用的 OneBot 11 正向 WebSocket（默认 `ws://127.0.0.1:3001`）。客户端和网关是独立组件。仅安装 QQ 客户端不提供 OneBot。网关需自行配置和登录，雾屿不修改 QQ 客户端。使用本机的访问令牌，不向公网开放端口。
- 安装包不含腾讯客户端、账号、第三方网关、私有模型或 Linux 任务执行器。

## 数据与升级

用户数据位于 `$XDG_DATA_HOME/mist-isle`，默认 `~/.local/share/mist-isle`。配置文件包含明文令牌，权限为 0600，请勿上传。长期记忆和投递记录存储在本机。控制端口仅监听 127.0.0.1:18732，使用随机令牌。旧版资料不会自动迁移。

控制台启动时和运行期间每六小时检查一次稳定版。可在「版本更新」关闭自动检查和下载，或手动检查。下载包须通过内置公钥的 Ed25519 验签及包名、版本、架构检查。用户确认并通过系统授权后，安装助手重新验证独立副本，再运行 APT。更新可保留配置。安装失败可从 Releases 下载上一版本手动回退。

```bash
mist-isle --version
mist-isle status
mist-isle probe
mist-isle check-update
systemctl --user status mist-isle
systemctl --user disable --now mist-isle
sudo apt remove mist-isle
```

## 开发

```bash
python3 -m unittest discover -s tests
bash packaging/build.sh
python3 -m mist_isle gui
```

测试使用模拟消息与模型，无需真实聊天账号。发布需附带同名 .deb.sig 签名文件，使用对应 Ed25519 私钥对完整 deb 原始字节签名。签名私钥不随仓库分发。
