# 雾屿 · Mist Isle

**让云端 AI 接管 Linux 桌面微信。** 雾屿在已登录的微信窗口中读取新消息，判断哪些消息需要回复，再把事件交给 Muse 或其他 AI 宿主。AI 生成回答后，雾屿核对会话和消息版本，操作微信发送，并过滤自己的发送回声。

[下载微信内核 ZIP](https://github.com/luocuiyu/mist-isle/releases/download/kernel-2026.12.27.1/wuyu-kernel-2026.12.27.1.zip) · [安装与使用](wuyu-desktop/README.md) · [接入 Muse](wuyu-desktop/HOOK.md) · [更新说明](https://github.com/luocuiyu/mist-isle/releases/tag/kernel-2026.12.27.1) · [反馈问题](https://github.com/luocuiyu/mist-isle/issues)

## 工作方式

```mermaid
flowchart LR
    A["Linux 桌面微信"] -->|会话预览| B["雾屿内核"]
    B -->|需要回复时发出 WAKE| C["Muse Hook"]
    C --> D["云端 AI 生成回复"]
    D -->|回复正文和事件版本| B
    B -->|核对会话后发送| A
```

没有新事件时，轮询返回 `SILENT`。桌面端无需安装本地大模型。下载包包含 Python 源码、点击组件、配置示例、Hook 模板和测试，不包含微信客户端、模型、登录会话或私人凭证。

## 新版解决了什么

| 场景 | 处理方式 |
| --- | --- |
| 想用一张表情包接话 | Muse 根据语境搜索微信原生表情，查看编号预览，选一张发送。内核重新核对图片和会话，结果不明时不重发。 |
| 修改微信人格或回复偏好 | 更新 [微信设定](wuyu-desktop/WECHAT_PERSONA.md)，配置好同步脚本后，Muse 按版本保存并回读核对。 |
| 多个会话同时来消息 | 每个会话独立记录待回复项。明确的 @ 和私聊可以先唤醒，慢速全文补读在另一个进程完成。 |
| 群里多人连续追问 | 合并短时间的消息，保留最近提问者。原提问人 15 秒内追问一次，可接续原问题。 |
| AI 还在生成，问题已经更新 | 发送前再次读取当前状态并检查事件版本。过期、已被替换或话题已经推进的回复会被拦截。 |
| 微信把自己的回复显示成新消息 | 在发送前登记意图，确认发送后立即回写，避免回声重复唤醒。 |

## 从哪里开始

1. 准备有图形桌面的 Linux 环境。推荐中文 Linux 微信、X11 和 Python 3.10 或更高版本。实测环境为 Ubuntu 22.04、微信 4.1.13.29。
2. 下载并解压 [完整内核包](https://github.com/luocuiyu/mist-isle/releases/download/kernel-2026.12.27.1/wuyu-kernel-2026.12.27.1.zip)。进入 `wuyu-desktop/`，按[快速开始](wuyu-desktop/README.md)安装依赖，填写唯一的测试群名。
3. 先运行只记录、不发送的验证模式。确认只看到预期会话后，再按 [Hook 接入指南](wuyu-desktop/HOOK.md)连接云端 AI。
4. 升级已有实例时保留 `config.json` 和 `service/state/`。同步更新发送命令，传入当前事件的 `trigger.fp`。

> **使用前请确认授权。** 本项目通过桌面辅助功能操作微信，可能切换前台窗口。请先用测试账号和专用群验证。启用云端处理后，所选会话的消息会传给 AI 宿主。不要公开个人配置、SSH 密钥、消息日志或状态目录。

## 代码和文档

| 目录 | 内容 |
| --- | --- |
| [service/](wuyu-desktop/service) | 消息判定、轮询、并发调度、版本校验和发送回写 |
| [adapter/](wuyu-desktop/adapter) | 微信窗口读写、UI 锁、文字与媒体操作 |
| [kernel/](wuyu-desktop/kernel) | Linux 点击组件 `wuyu-wxcal` 0.5.17，完整 ZIP 已包含 |
| [examples/](wuyu-desktop/examples) | SSH 配置、Hook 脚本、事件示例、回复工具 |
| [运行原理和排障](wuyu-desktop/OPERATIONS.md) | 延迟拆分、状态文件、常见错误、测试和限制 |

本仓库当前维护微信收发内核。原桌面控制台及 QQ 模块已停止发布。请使用上面的完整 ZIP，单独安装点击组件无法启用 AI 回复。
