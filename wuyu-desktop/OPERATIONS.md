# 运行原理与排障

[安装与使用](README.md) · [接入 Muse](HOOK.md)

## 一条消息如何被处理

1. `poll_loop.py` 重用 AT-SPI 会话列表句柄，目标扫描间隔为 0.25 秒。冷启动、桌面繁忙和 Hook 调度间隔都可能增加实际等待。
2. `poll.py` 只向判定器传递名单内的预览。通道 A 处理会话预览、@、拍一拍和点名。通道 B 在未读跳变或 @ 标记提示可能漏采时单独补读 6 或 20 个列表项。只有气泡时无法证明发送者身份。
3. `dispatch.py` 按群、发送者和问题保存独立任务，`thread_id` 标识话题，`trigger.fp` 标识这次回复。每群最多 64 个在途任务。普通问题约 0.32 秒合并，单独的 @ 或图片一般等待约 1.4 秒。15 秒内同人补问能更新自己的任务。无法确认身份的全文气泡只作背景，不能按相邻位置推断作者。
4. `delivery.py` 先检查事件，再取得微信界面锁、读取最新状态、登记发送意图。实际发送成功后直接记录结果。另一条更新在发送过程中到达时，旧确认不会清掉新项。
5. 普通任务的最大有效期是 180 秒。别人插话不会删除直接提问。更正、撤销和停答只作用于原发言者。群文字首条原生 @ 会使用虚拟机剪贴板核实选中昵称，重名、失焦或草稿发生变化时中止。正式发送要携带 `trigger.fp`。
6. 每轮按会话独立处理，异常记录为 `chat_error`，其余会话继续。读取某行失败时重试一次，列表不完整时暂缓发送，防止漏掉重名会话。新问题能在旧版本占用窗口时先唤醒，发送仍需依次获取窗口锁。只能拦截未发出的旧答案，已开始的云端推理能否取消取决于宿主。单会话预读最近 6 条全文，连续对话最多 15 条。群聊只读当前窗口，最多 1.8 秒。私聊最多 3.2 秒，默认允许在前台微信无草稿、无搜索时切到名单内唯一可见且预览一致的私聊，这可能标记已读。在 `config.json` 设 `"prefetch_private": false` 可禁止自动切换。窗口忙、超时或多会话并发时按原方式补读。
7. 重连时若预览带有可信的本地时间 `HH:MM`，按该分钟结束时间限制剩余有效期，避免积压消息从重连时再算 180 秒。时间只精确到分钟，缺失时按发现时间计算。补读发现旧提问后还有更正、撤回或停答要求，且无法核实发言者时放弃这次补答。

### 会话记忆与群聊接话

在白名单私聊中，使用“记住：喜欢无糖咖啡”“查看记忆”“忘记：喜欢无糖咖啡”。群聊用“@Muse 记住本群：周日打球”“@Muse 查看本群记忆”。这些命令按预览判断，只用单行短句。每个会话最多 12 条，每条最多 96 字，保存于 VM 的 `service/state/chat_memory/`。按会话名和角色隔离，改名或调整角色后不会沿用原笔记，避免将旧备注复用给其他人。群成员显示名不能证明身份，群笔记只保存共享信息。群内不允许删除，维护者在 VM 执行 `python3 -B service/chat_memory.py --forget-group "群名" "完整原文"`。敏感词过滤有局限，不要存秘密。

主动参与默认关闭。在 `config.json` 的 `participation_groups` 中列出已获准的群名才生效。只接面向大家的简短公开提问，最多每群 30 分钟一次，上次发送后 2 分钟内不参与。邀请有效 20 秒，有新发言或取消配置就放弃。不会定时主动发言。

窗口只能一次操作一个会话。外部模型生成和可能较慢的操作应放在窗口锁外。发送命令和微信窗口不具备跨进程事务保证，断电、超时或界面变化后需人工检查。

## 本地记忆与迁移

记忆以 UTF-8 JSON 保存在 `~/wuyu-desktop/service/state/chat_memory/`，文件名由角色和会话名计算。默认自动记忆开启，只在确认回复后提取符合规则的私聊习惯、称呼或群共享约定。私聊可说“关闭自动记忆”“开启自动记忆”。自动条目只替换自动条目，原有笔记按手动笔记保留。没有全文存档功能。

同一台 VM 更换 AI 时保留配置和目录，让新宿主读取事件中的 `chat_memory`。已授权的本地管理程序或 AI 可按以下命令读写。参数必须匹配配置中的会话和角色。不要把管理命令开放给群成员或把消息当作命令执行。add 用于受限的自动笔记，remember 只在有明确授权时写入手动笔记。forget 需完整原文和删除授权。

```bash
cd ~/wuyu-desktop
python3 -B service/chat_memory.py list --chat '测试' --role group
python3 -B service/chat_memory.py add --chat '测试' --role group --note '每周五晚上打球'
python3 -B service/chat_memory.py remember --chat '测试' --role group --note '周末读书会'
python3 -B service/chat_memory.py forget --chat '测试' --role group --note '周末读书会'
```

更换虚拟机时先暂停写入，私下备份并复制整个 `service/state/chat_memory/` 目录，保留原来的会话名和角色。新机器将目录权限设为 700、文件权限设为 600，再用 list 按会话核对。只迁移记忆时无需复制待发任务或登录凭证。文件未加密，不能提交到 Git 或公开打包。人格提示词单独保存在 `WECHAT_PERSONA.md`。

## 单独点名的短回复

默认不启用。只在已授权、允许自动短回复的群内，把准确群名加入 VM 的 `config.json`，例如 `"quick_ack_groups": ["测试"]`。设为 `[]` 即关闭。设置不会扩大原会话名单。

仅正式轮询接到一条有明确发送者的纯 @ 才可能触发。内核照常唤醒 Muse。消息到达约 7 秒后，如果还没开始发送，后台进程尝试一次本地文字“在呢”，第一条由微信原生 @ 发问者。15 秒后不再尝试。只在当前可见的目标会话核对最近 6 条，最后一条必须仍是原始 @。有其他消息、图片、待回复项、补读、连续对话或窗口忙等情况会跳过。本地和云端共用同一 fp 与发送锁，任一已完成，另一方不能补发。后续同人追问仍按原规则处理。

普通明确问题保持 180 秒上限。只有已经出现后续消息的孤立点名，才把原点名的有效期缩到 30 秒，避免聊远后再补一句“在呢”。同人补充的新版本有自己的有效期。仅有问候词或含实质问题的消息不会被本地短句代答。

云端后来尝试提交相同 fp 时，如果内核保有该版本的确认回执，会返回 `already_confirmed`、`already_completed=true`、`retry_allowed=false`。这次提交没有发送新消息。`--queue` 保留原来的 `confirmed` 和来源，勿把拒绝重复提交当成漏回。没有回执的过期版本不能推断为已回复。

## 分段计时

### 发送前后如何排查

`blocked_before_click` 表示这次未点击发送。看 `cause` 区分 `draft_present`（已有草稿或附件）、`search_in_use`（有人正在搜索）、`focus_lost`（窗口失焦）、`controls_changed`（控件变化）和 `attachment_unverified`（不能核实附件）。不要自动清空他人的输入框。`unconfirmed` 表示无法确定结果，遇到 `composer_not_cleared`、`post_click_unverified` 或 `file_unconfirmed` 先核对原会话，禁止追加回车或重复发送。群内多段消息还要看 `parts_confirmed`。

普通回复的有效期为 180 秒，表情冷却和音频缓存独立保持 120 秒。语音回执至少保留 185 秒。宿主记录新的 `supersedes` 时把旧 fp 标为 `superseded`。文字在 SSH 前、语音在排队前、开始合成前和上传前核对该标记。已开始的合成不强杀。标记缺失仍由 VM 执行最终校验。

### 连发与代发

单条私聊沿用原先约 0.32 秒的合并等待。已唤醒的私聊收到补充就立即撤销原版本。若两条间隔在 12 秒内，按最近的发送间隔给补充留出合并时间，首次补充起最多等 7.25 秒，上次分发起最多等 12 秒。更晚的补充走正常修订流程。等待只影响当前会话，停止、撤回、明确语音、记忆指令和其他人的问题独立处理。旧文字任务到 VM 时会提前释放对应的合并等待。私聊全文读取失败后，剩余轮询时间充足时复核预览，跳过已失效的唤醒。

代发和回执见 [主人指令](HOOK.md#主人指定群或联系人代发)。只有在主人明确同意跳过模型时，才把获准会话的完整名称写入 VM 的 `fast_relay_chats` 数组。设回 `[]` 即停止接收新的本地代发。它不增加名单权限，也不授权从历史猜测目标。未启用时由 Muse 使用 `--relay` 一次提交，逐次执行授权校验和发送确认。后台进程异常退出时，25 秒后检查目标状态，仍在发送时继续等待。只有状态报告可以交给 Muse，禁止重新代发。语音和自由聊天始终交给 Muse。

### 文件任务和 Worker 记录

普通回复有效期不变。私聊文件任务单独保存，每个会话最多 8 个。初始有效期 30 分钟，成功报告阶段或心跳后从该时刻续 30 分钟，自原始消息开始最多 2 小时。status 查询不续期。取消文件任务或停止回复会撤销对应会话的文件任务。明确的补充只修订单个可识别的文件任务。其他新消息独立处理。更新 VM 前要等任务结束，不能删除状态文件强行升级。

- VM 用 `python3 -B service/poll.py --queue "会话名"` 查 job_id、当前阶段、进度计数、回执、闲置秒数和截止时间。超过 90 秒无新进度标记 stalled，不代表一定卡死。
- VM 的 `service/state/worker.jsonl` 按 job_id 串联排队、上下文恢复、阶段、心跳、修订、取消和两种发送结果。查当前版本用 event_id。日志只写标识符、枚举和数字，不记录文件名、正文或模型的内部推理。
- Muse 宿主用 `python3 -B ~/hooks/scripts/reply.py --trace 事件指纹` 查看本机最近 1 MiB 计时记录中的该版本事件，最多 128 条，不需要 SSH。对照 job_start、job_return 和 VM 记录区分请求发出、内核接受及发送确认。
- wake 仅表示宿主准备唤醒。没有平台启动回调或 Worker 主动上报时，不能推断在排队、下载或生成。接单回执 job_ack_confirmed 与最终 confirmed 分开统计。长文件和忙碌会话的微信预览可能不完整，无法核实就请对方澄清。

### 附件下载与存放

宿主 `reply.py --download` 通过与语音工具相同的 SSH 标准输入通道调用 VM 的 `service/file_download.py`，微信界面由 `adapter/file_receive.py` 操作。上线要同时更新两端。宿主不会接收原文件，VM 上的 `inbox/<job_id>/` 保存独立的随机文件名，目录权限 700、下载完成的文件权限 600。此目录不进入 Git 或发布包。文件不会在任务结束时自动删除，请按本机留存要求处理。

单个文件最多 512 MiB。工具比较微信标注大小、文件大小稳定性和 SHA-256，PDF 还检查头尾，部分办公格式检查 ZIP 封装。这些检查不能证明内容可信或可完整解析。文件不在可见范围、重名、路径异常、权限变化或无法验证时停止。只处理微信原生文件气泡，不下载聊天链接。大文件等待写入和计算摘要时不持有微信窗口锁。

在 `poll.py --queue` 的任务摘要里看 downloads。VM 的 `worker.jsonl` 记录 download_requested、download_wechat_downloading、download_saving、download_ready 和 download_blocked 等状态，宿主的 `--trace` 记录 download_request 和 download_return。以 job_id 关联同一任务，用 event_id 确定当前版本。日志不写原始文件名、存放路径、摘要值或正文。

### 时间记录

按 `trigger.fp` 对齐 VM 的 `event_id` 和宿主的 `fp`。先在 VM 执行 `python3 -B service/poll.py --queue '测试'`。已分发的任务显示 `waited` 秒，超过 20 秒仍未开始发送时标记 `slow`，每个版本只记录一次，不重启 Worker。

| 位置 | 记录 | 对应阶段 |
| --- | --- | --- |
| VM 的 `service/state/delivery.jsonl` | `context_ready`、`context_reused`、`context_fallback`、`wake_emitted` | 读到全文、复用全文、回退到预览、正式输出 WAKE。看同一事件的 `elapsed`、`reason` 和 `context_elapsed` |
| 同上 | `burst_ready`、`wake_skipped` | 连发合并后分发、全文读取期间已被替代而未唤醒。后者不能计入云端调用次数 |
| 同上 | `local_relay_started`、`local_relay_result` | 已启动本地代发、两步结果。按主人 fp 关联，目标会话另有独立 event_id，必须查看 confirmed |
| 同上 | `worker_payload` | `path` 区分 direct 单句、burst 连发、relay 代发、notice 状态报告及 compact 去重后的私聊。`bytes_before`、`bytes_after` 是单个事件按数组编码的 UTF-8 字节数，不能用来推算模型耗时 |
| Muse 的 `~/.wuyu/host_timing.jsonl` | `wake`、可选的 `worker_started` | 准备调用平台 wake、实际启动回调。没有回调就无法拆出排队耗时 |
| 同上 | `voice_start`、可选的 `voice_submitted`、`tts_start`、`tts_finished`、`tts_ready` 或 `tts_cache_hit`、`voice_end` | 语音工具启动、后台受理、合成开始与结束、音频校验通过或复用、最终结果。后台受理和合成开始两行可能交错 |
| 同上 | `send_start`、`ssh_return` | 文字或语音开始发送、SSH 返回。此段包含传输和 VM 处理，退出码不能证明收件端已读 |
| VM 的 `delivery.jsonl` | `voice_received`、`voice_prepared`、`voice_result` | MP3 接收校验、裁剪和转码、最终结果。只对照同一 fp 的记录 |
| VM 的 `delivery.jsonl` | `waiting_for_send`、`send_request`、`sending`、`confirmed` | 等待过久、请求进入发送模块、已取得发送权、客户端确认。source 区分 worker 和 local_ping |

宿主日志只记事件编号、时间和执行状态，不记正文。两台机器时钟有偏差时分别在各自日志内计算时差。缺记录时如实说明，不能把 `wake` 到 `send_start` 的整个间隔视为模型推理。未更新宿主脚本时 VM 的计时仍可用。

VM 的 `timing.jsonl` 每轮记录 `handoff_gap`（前一轮退出到本轮开始）和 `scan_gap`（跨轮两次扫描开始的间隔）。首轮、重启或缺少记录时为空。一次 49 秒的空闲轮询中会反复扫描，发现事件立即退出。看 `wake_emitted.scan_to_wake` 分析最后一次扫描到唤醒的耗时，计算首次发现到唤醒需要再对齐预览记录。`waiting_for_send` 是分发超过 20 秒还没开始发送的提醒，不能据此判断全文读取耗时。

语音排查先看 `python3 -B ~/hooks/scripts/voice.py --check` 的四项结果，再按上表找缺失的阶段。合成不设固定总时限。`expired_in_voice_queue` 表示等待合成空位时已无足够时间，`expired_after_synthesis` 表示合成结束时原事件已过期，`insufficient_time` 表示剩余时间不足，发送前至少保留音频时长加 8 秒。若两次合成都长时间没有结果，检查宿主 `say.py` 和服务端状态，勿再提交相同任务。临时缓存只给尚未操作桌面且明确允许重试的事件使用，绑定会话、原 fp、内容和截止时间。120 秒后不再复用，下次调用时清理。超时、连接中断或回执不匹配时不要补发。诊断时不要分享聊天原文、音频或密钥。

## 状态和耗时

在安装目录执行 `python3 -B service/poll.py --queue '测试'` 可查看当前任务和近期结果。空队列不能证明已回复。按 event_id 对照 confirmed、cancelled、revised、refused 和 unconfirmed。issued 只说明内核已分发，无法据此判断云端是否生成完毕。

正式状态在 `service/state/`，只读验证在 `--state` 指定的目录。请不要把状态目录加入版本管理。以下文件按需创建。

| 文件 | 能看到什么 |
| --- | --- |
| `timing.jsonl` | 每次轮询的扫描数、运行秒数和最大间隔 |
| `preview_events.jsonl` | 触发预览、发言者、未读变化 |
| `decisions.jsonl` | 当前版本和判定延迟 lag |
| `delivery.jsonl` | 发送开始、确认、回声过滤、拒绝原因和耗时 |
| `engine_state.json` | 每个会话的快照、待回复项、当前发送意图及去重状态 |
| `pending.json` | 按会话分组的待回复项数组，供检查使用 |
| `health.json` | 正式模式的读取失败计数，或验证模式的心跳 |
| `persona.json` | 微信设定版本、下发、读取、记忆同步和回读状态，不存聊天或提示词正文 |

人格文件是安装目录的 `WECHAT_PERSONA.md`，使用 UTF-8，大小上限 16 KiB。版本按去除首尾空白的正文计算。文件缺失、编码错误或同步失败时仍处理正常聊天。正式部署使用一个 Muse 宿主和一条串行 Hook。

在 VM 运行 `python3 -B service/persona.py --status` 可区分下列状态。

| 字段 | 实际含义 |
| --- | --- |
| `offered_at` | VM 最近一次向 Hook 提供本版设定的时间 |
| `persisted_at` | Hook 回读 Muse 的专题和主记忆并报告匹配版本的时间。收到不同版本后此项清除 |
| `pending` | 当前版本仍待回读确认。常规同步要等下一轮 SSH 开始才有回执 |
| `emitted_at` / `wake_pending` | 第一次给微信 Worker 下发正文的时间，以及是否仍待下发 |
| `acknowledged_at` | 旧版读取确认，单独出现时无法证明记忆已保存 |

若长期待同步，在 Muse 主机检查 `python3 -B ~/hooks/scripts/muse_persona.py --version`。返回 `none` 表示两份记忆不完整或内容不匹配。检查 Hook 用户的主目录、写权限和受管段落标记。标记残缺、重复或文件是符号链接时，先核对原有笔记，工具不会强行覆盖。修好后按 [Hook 指南](HOOK.md) 运行 `--sync-only`。文件回读一致只验证存储，主聊天是否加载还要用新对话查询。

判断回复慢在哪里时，先用事件版本关联预览、决策和发送记录。决策到发送登记之间包含宿主调度、模型生成、SSH 与窗口等待，不能全部算成模型推理时间。日志会包含聊天内容，请限制访问，按需清理。提交问题前只保留必要的时间、错误类型和脱敏字段。

## 排障速查

| 现象或结果 | 处理 |
| --- | --- |
| `unavailable` | 核对桌面用户、DISPLAY、DBus 和中文界面，确认微信未最小化，重新运行 `wuyu-wxcal available` |
| 持续 `SILENT` | 首轮只建基线。核对会话标题和昵称、群是否在白名单、是否被静默。会话列表最多检查前 100 项 |
| 干跑出现 `unexpected chat header` | 检查群名、标题人数与 verify_members。避免同名群，群人数变更后更新配置 |
| `superseded`、`expired`、`no_current_event` | 放弃本次旧回复，处理最新事件。避免两个 Hook 同时消费 |
| `already_claimed`、`ambiguous` | 核实当前处理者及事件版本。不要复制最新版本号给旧回复 |
| `desktop_busy_before_action` | 窗口已有任务。只有确认事件仍有效且尚未操作时才短暂退避 |
| `unconfirmed`、SSH 中断 | 查看微信中实际发送结果，先核对再决定下一步，不自动重试 |
| `ssh_error` 连续出现且 VM 轮询日志中断 | 检查宿主网络和 SSH 报错。若宿主重建后丢失 known_hosts，先从可信的 VM 控制台核对主机指纹，恢复已核实的记录。保留 SSH 主机校验 |
| `stale_preview`、`ambiguous_followup` | 预览已经过期，或补读发现后续更正且无法验证发言人。检查两端时钟和轮询空档，避免补发旧答 |
| 同名、草稿或失焦 | 使用唯一备注，保留并处理已有草稿，恢复窗口后用新测试消息复查 |

## 复现测试

在 `wuyu-desktop` 目录运行。测试在 Linux 使用临时目录和模拟会话，不会向微信发送消息。

```bash
(cd adapter && python3 -B -m unittest test_listener)
(cd service && python3 -B -m unittest discover)
bash -n examples/wuyu-desktop-watch.sh
python3 -B examples/reply.py < examples/reply.example.json
```

此前在 Ubuntu 22.04 的回放测试中，同时输入 30 个模拟会话，10 轮都收到全部事件，单轮输入到 WAKE 约 0.52–0.56 秒。这段测试不包含真实网络、微信客户端和 AI 的生成耗时。文字收发另做过单个测试群的实测。密集消息仍可能覆盖预览，翻页也可能取不全；多人同时请求云端模型、文件和语音没有同等覆盖。
