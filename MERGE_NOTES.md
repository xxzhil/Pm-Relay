# MERGE_NOTES — tg-pm-relay 合并说明

合并日期:2026-12-01。把朋友版 **waylon1662/tg-pm-relay**（分层架构:relay3.py + relay_logic.py + spam_filter.py）与 xxzhil 版 **relay.py**（线上在跑的单文件版）合并成一个公开可发布的版本，目标仓库 **xxzhil/Pm-Relay**。

## 一、架构（以朋友版为底）

- `relay3.py` 是核心：双客户端（userbot + 机器人）+ 热重载（改逻辑文件 5 秒自动重载）+ `_keep_offline`（离线保推送）。只加了新功能的 ctx 字段，热重载机制没动。
- 所有业务逻辑进 `relay_logic.py`；打分逻辑进 `spam_filter.py`。
- 配置全部走 `relay.json` 的可选项，缺省即关闭/用默认值；输出目录里只有 `.example` 模板和 `.gitignore`，没有任何真实配置、token、session、api_id/api_hash。

## 二、从朋友版保留的

| 功能 | 说明 |
|---|---|
| 热重载 | `_load_logic_module` / `_logic_watcher` / `/reload`，失败保留旧逻辑 |
| `/dm` | 任意话题 `/dm @用户名 [消息]`，建话题 + 以本号发首条（注意：首条走 userbot，不走机器人） |
| 版本自查 | 启动 + 每 6 小时查 GitHub 最新提交；`update_notify=false` 只记日志；仓库用 `update_repo` 配，默认 `xxzhil/Pm-Relay` |
| `_keep_offline` | 每 60 秒把账号置离线，保手机私聊推送 |
| 话题标题改名同步 | `maybe_rename_topic`，用 `state3.json` 里的 `titles` 缓存防重复改名 |
| `backfill_history` | 联系人新话题补最近 50 条私聊历史（双向，自己的消息标 `📤 我:`） |
| 媒体中转 | 陌生人媒体经中转群/机器人私聊中转（`inbound_q`），话题回复媒体直接从话题取原图重发（`send_outbound`），失败回退机器人中转 |
| 双向引用 | `resolve_anchor` / `resolve_quote_dm`，`fwd_map` / `sent_map` 映射 |
| 联系人转发 | 联系人私聊同样进话题（新话题补历史），但不参与广告打分、不自动归档 |

## 三、从 xxzhil 版移植的（按优先级）

### 1. 广告三级打分 + 隔离复查（`spam_filter.py` + `relay_logic.py`）
- `spam_filter.py` 重写：保留朋友版 SEVERE/MODERATE/LOW 词表作底，补上我方缺的词（色聊/包夜、六合/彩票/赌球、刷手、日賺/月赚、贷款/借钱/周转、号商、群发、包赚、空投/返利/返现/佣金/领红包、日结/周结/秒到账、开户/代理/加盟/招商、推广/广告/引流、优惠/福利/拉群/拼单/砍价/助力/免单、低价、飞机/纸飞机）。
- 新增 `ad_score(message, is_new_stranger)`：三级打分（SEVERE 3 / MODERATE 2 / WEAK 1）+ 双关键词对 2 分 + 单关键词（菠菜/棋牌/捕鱼/百家乐/炸金花）2 分 + ETH 词边界 +2 + 邀约链接 +2 / 普通链接 +1 + 频道转发 +1 + 新陌生人索联 +1；原因最多 8 条。
- `is_spam(text)` 接口不变（仍按朋友版的老逻辑：SEVERE 命中即 spam），供 `relay3.py` 的 ctx 兼容；新逻辑走 `ad_score`。
- 命中阈值（默认 3 分，`relay.json` 用 `ad_threshold` 改）后进**隔离复查话题**（复用朋友版的垃圾话题机制，标题可配 `quarantine_topic_title`，默认「🗑 垃圾消息」），**不再像朋友版那样自动拉入 Telegram 官方黑名单**，等人工复查；隔离话题里 `/block <ID>` 拉黑、`/release <ID>` 放行、`/report <ID>` 举报。
- 朋友版的 `/block /unblock /blocklist` 保留，补了 `/release`（仅隔离话题）和 `/report`（任意用户话题 / 隔离话题）。
- 隔离记录记在 `state3.json` 的 `quarantined` 里（含名字、时间、次数、原因、证据样本），重启不丢。
- 注意：朋友版 `spam_filter.py` 的 `normalize`（去空白/标点）被保留，我方更激进的 `_normalize`（会打断 `t.me` 这类链接）**没采用**，避免破坏链接检测。

### 2. `/report` 共享黑名单
- `post_shared_report` / `sync_shared_blocklist` / `shared_blocklist_loop` 全套移植。
- 配置键 `shared_blocklist_channel`（@用户名或频道 ID），为空则只本地拉黑。
- 举报格式固定：`🚫 广告举报 / 👤 名字 @用户名 / ID: <数字> / 原因 / 证据 / 举报时间`。
- 同步只认带 `ID: <数字>` 行的消息（不限于固定格式，用户以前手记的 ID 也能同步进来），只加不删；启动时 + 每 6 小时同步一次（读最近 200 条）。
- 共享来的 ID 在 `/blocklist` 里标「(共享)」。
- `post_shared_report` 不依赖 `get_entity` 解析（重启后实体缓存是空的，查不到也照常发），名字优先用解析到的，其次用拉黑记录里存的，最后用 ID。

### 3. 回复 siy 开话题
- 任意群里回复别人消息只发 `siy`，给被回复人开/续话题；成功后触发消息原地改成话题链接，`LINK_DELETE_DELAY=5` 秒后自动删；确认（带话题直达链接）发进对方话题。
- 被回复的是机器人/频道/自己、或不是真实回复（没有 `reply_to_msg_id`）时不触发。
- 实现在 `on_user_outgoing`（号端发出的消息），因为机器人不在那些群里。

### 4. `siy 名字`开话题
- 中继群任意话题发 `siy 对方名字`，严格锚定行首 `siy + 空白`（前面不能有任何字符，`siy张三` 不触发）。
- 解析顺序：纯数字 ID → @用户名/裸用户名 → 显示名（先搜本地会话最近 500 个，再走 Telegram 全局搜索）；多候选列出最多 10 个。

### 5. `.id siy`（可选，默认关闭）
- 群里回复消息发 `.id siy` 或 `.id <目标> siy`：触发消息立即删除（不留痕、不给对方 @ 提醒），对方信息卡（名字/用户名/ID/注册时间/入群时间/DC/共同群/状态/简介）发进和对方的话题里，群里只留一条话题链接 2 秒后删。
- 配置键 `id_siy_enabled`，默认 `false`；开启需 MiBot 的 `.id` 插件配合（带 siy 时插件什么都不做，整条流程都在这里）。
- 注册时间用 `_id_registration` 的 14 点插值表算，与 `.id` 插件同一组数字、同一公式（插件里 8994995123 算出来是 2026年9月，7218469598 是 2024年6月）。
- **MiBot 插件源码不在本次合并的输入里，没有编造**；只移植了 `relay.py` 里的 `handle_id_siy` / `fetch_id_info` / `_id_registration`。
- 简介和确认发进话题后都记进 `relayed`（`remember_relayed`），防止被当成用户的回复再转发给对方。

### 6. 自动归档限流
- `maybe_archive` 加 `ARCHIVE_MIN_INTERVAL=600` 同用户去重 + FloodWait 后退避（`_archive_blocked_until`），撞限流只记一次日志，窗口内不再调用。
- 启动巡检 `sweep_archives`：把已有话题的陌生人私聊逐个确认归档状态（重启期间被顶回主列表的，靠这一遍补齐）。

### 7. 健壮性
- `reconcile_topics`：启动时按群里话题标题的 ` | <user_id>` 后缀重建映射，补齐新话题；只清理经逐个验活确认已失效的话题映射，避免误删朋友版旧话题（标题里没有 ID 后缀）；只有完整取完话题列表才做清理。
- `is_replay`：跳过启动前 30 分钟的旧消息（重部署/重启后 session 追赶离线消息会重放），防旧私聊/旧回复被重复转发。应用在 `on_user_incoming`、`on_bot_incoming`、`on_user_outgoing` 三处。
- `remember_relayed`：记下本服务发进话题的消息 ID，`on_user_outgoing` 里跳过这些消息，防回环。
- 话题标题改成 `显示名 | <id>` 后缀（`ensure_topic` / `maybe_rename_topic`），供对账反推。
- 机器人游标快进（朋友版没有 Bot API 轮询，改为 Telethon 机器人客户端 + `is_replay` 防重放，见「没合的东西」）。

## 四、有意没合的东西和原因

| 我方功能/做法 | 没合的原因 |
|---|---|
| Bot API 轮询（`bot_setup` / `bot_poll_loop` / `RLY1` 口令 / `bot_offset` 快进） | 朋友版用 Telethon 机器人客户端直接读群消息，不再走 Bot API 轮询；`RLY1` 口令中转、游标快进都不需要了，改由 `is_replay` 防重放 |
| 账号侧直接转发（`ForwardMessagesRequest` 从私聊直发话题） | 朋友版走机器人发进话题（引用框、署名对得上）；账号侧只在投票/骰子/联系人/位置等机器人重发不了的类型时才原生转发 |
| 联系人不中继（我方 `on_incoming` 里联系人直接 return） | 朋友版的设计是联系人也转发（新话题还补历史），`backfill_history` 只对联系人生效；合并保留朋友版行为，联系人只是免打分、免归档 |
| 垃圾命中自动拉入 Telegram 官方黑名单 | 改成隔离复查（人工确认后再 `/block`），避免误杀后对方彻底失联；`/report` 仍会本地拉黑 |
| 我方 `_normalize`（更激进的归一化） | 会打断 `t.me` 这类链接，破坏邀约链接检测；用朋友版的 `normalize` |
| 我方 `ad_score` 里的「裸账号/帳號」关键词 | 太宽泛（正常聊天也会提账号），朋友版只用「账号交易」；没加 |
| `.ids` 插件本身 / `aban` 插件的 `.sb` | MiBot 插件源码不在本次输入里；`.id siy` 只依赖插件的触发约定，不含插件源码 |

## 五、合并时发现并修复的问题

1. **`C.HANDOFF_GROUP` 名字未定义**：初版 `on_bot_incoming` 里写了 `C.HANDOFF_GROUP`，但核心 ctx 里只有 `HANDOFF_ID`（朋友版原代码用的是 `C.HANDOFF_ID`）。已改成 `C.HANDOFF_ID and event.chat_id == int(C.HANDOFF_ID)`。
2. **`send_outbound` / `post_inbound` / `handle_dm_command` / `backfill_history` 初版被简化过头**：初版凭记忆重写时丢了朋友版的关键逻辑——媒体必须经中转群/机器人私聊中转（`inbound_q` / `outbound_q`），`/dm` 首条必须走 userbot（不是机器人），`backfill_history` 要处理自己发出的消息（`📤 我:`）并跳过已转发过的。已按朋友版原文逐项恢复，只在 `ensure_topic` 的标题/文案和 `send_outbound` 的归档补位上做了合并改动。
3. **`execute_command` 初版丢了 Telegram 官方拉黑/解黑调用**：初版只改了本地 `blocked`，没调 `block_user` / `unblock_user`，且丢了任意话题 `/unblock <ID>` 的用法。已按朋友版原文恢复，并补上 `/report` 分支和 `/blocklist` 里的「(共享)」标记。
4. **朋友版 README 与代码不一致**：README 写「联系人不转发」，但代码实际转发联系人私聊（还补历史）。合并版 README 已按代码事实改写：联系人也转发，只是不打分、不归档。
5. **`maybe_rename_topic` 的标题缓存**：朋友版用 `state3.json` 的 `titles` 缓存防重复改名；合并版保留该机制，但标题改成带 ` | <id>` 后缀，与 `ensure_topic` 一致。
6. **话题创建走机器人客户端**：朋友版 `_create_forum_topic` 用 `bot_client` 建话题（机器人需有管理话题权限），合并版沿用，不用号端建话题。

## 六、新增配置键（`relay.json.example`）

| 键 | 默认 | 说明 |
|---|---|---|
| `shared_blocklist_channel` | `""`（空） | 共享黑名单频道（@用户名或频道 ID）；空则只本地举报 |
| `quarantine_topic_title` | `🗑 垃圾消息` | 隔离复查话题标题 |
| `ad_threshold` | `3` | 广告判定阈值（分） |
| `id_siy_enabled` | `false` | 是否启用 `.id siy`（需 MiBot `.id` 插件） |
| `update_repo` | `xxzhil/Pm-Relay` | 版本自查的 GitHub 仓库 |

## 八、2026-12-01 补充：/dm 与 siy 的配置开关

- 新增 `dm_enabled`（默认 `true`）与 `siy_enabled`（默认 `true`），部署时可在 `relay.json` 里单独开关（`relay3.py` 启动时读入 ctx；`relay_logic.py` 在三个分发点设防）。
- 关掉之后的行为：话题里再发 `/dm …` 或 `siy …`，只在话题里提示已关闭（10 秒后自动删），**不会把命令原文转发给对方**（未设防时原文会走普通回复流程发出去，这是本次特意堵住的口子）；群里回复 `siy` 则什么都不做。
- `.id siy` 的 `id_siy_enabled` 开关与这两个独立，互不影响。
- README 同步改详细：新增「主动私聊：/dm 和 siy 怎么选」对比表、「配置参考」全表、命令全表（含例子与关掉后的行为）。

## 七、已知限制 / 待验证

- **没有实机跑过**：只做了 `py_compile` 和 importlib 桩加载测试，未连 Telegram 实测。首次部署建议先在测试群跑通：私聊转发、广告隔离、`/report`、回复 siy、`siy 名字`、`.id siy`（需先装 MiBot `.id` 插件并确认带 siy 时插件静默）。
- **话题标题后缀**：新话题标题带 ` | <id>`；朋友版旧话题第一次收到消息时会被 `maybe_rename_topic` 改成带后缀的标题（改名同步的正常行为）。
- **状态文件不兼容**：`state3.json` 新增 `quarantined` / `relayed` 两个键，旧版 `state3.json` 靠 `setdefault` 自动补齐；但 `state3.json` 里 `spam_topic` 的键名与我方单文件版一致（都是 `spam_topic`），`quarantine_topic` 这个键名在合并版里没有使用。
- **`.id siy` 的注册时间是估算**：基于 ID 的 14 点插值，与 `.id` 插件同公式；新号段超出插值表时用首尾两点外推。
- **共享黑名单频道需公开可读**：订阅方用自己的账号读频道最近 200 条；频道若是私有的，订阅方须先加入。
- **版本自查默认仓库是 `xxzhil/Pm-Relay`**：仓库还没建好前，`check_update` 会失败并只记日志，不影响中继；建好后把代码推上去即可。

## 九、2026-12-01 补充：编辑/删除双向同步

- 背景：用户报 bug——话题里编辑/删除自己发过的消息，对方私聊里那条原封不动（实测截图：话题里删掉的「这句话要改。你看」在对方私聊里还留着）。原因是旧代码只记了 `fwd_map` / `sent_map`（供引用定位），从没监听过编辑/删除事件。
- 实现：`state3.json` 新增 `sync_map`（话题消息 ID -> `["out"|"in", user_id, 私聊消息ID]`）与 `sync_rev`（`user_id:dm_msg_id` -> 话题消息 ID，仅 incoming），`post_inbound` / `send_outbound` 发出消息时记映射（只保留最近 2000 对，超了从最旧的删）；`register()` 注册 4 个新 handler（热重载时一并换，返回列表里有 7 个）：
  - `on_bot_edited`（bot 侧，MessageEdited）：用户在话题里改自己发的消息 -> `user_client.edit_message` 改对方私聊里的对应消息；对方发来的副本（"in"）不碰。
  - `on_user_edited`（userbot 侧，MessageEdited）：对方在私聊里改消息 -> `bot_client.edit_message` 改话题里的副本（副本是 bot 发的，只能 bot 改）。
  - `on_bot_deleted`（bot 侧，MessageDeleted）：群里删消息只归 bot 侧处理（userbot 侧也会收到同一条，注册两边会重复执行）；用户删自己发的 -> 删对方私聊对应消息，删副本只清映射。
  - `on_user_deleted`（userbot 侧，MessageDeleted）：私聊删除事件不带 chat 信息，靠内存索引（dm 消息号 -> 用户）定位；一个消息号同时对应多个人时跳过；对方删自己的消息 -> 删话题副本，对方删我发的消息时话题那条留着。
- 群编辑/群删除只注册一边、另一边忽略，是刻意防重复：userbot 和 bot 都在群里，同一条更新两边都会收到。
- 限制（与单文件版一致）：只有本次启动后发出的消息才有映射；媒体消息只同步文字说明，换图同步不了；私聊删除事件不带 chat，歧义时跳过。
- 测试：`test-edit-delete-sync-merged.py`（假 ctx + 假 client，10 组用例全过）；单文件版对应测试在 `test-edit-delete-sync.py`（15 组全过）。两个测试文件都在 `~/workspace/mibot-ids-build/`，不在仓库里。

## 十、2026-12-01 补充：编辑/删除同步的诊断日志

- 用户实测编辑不同步（话题里改了，对方私聊里没变），但日志里没有任何同步尝试——handler 的提前返回都没有记日志，分不清是事件没进来还是映射没对上。
- 本次改动：`_remember_sync_pair` 记映射时记一行 `[同步诊断] 记映射 ...`；`on_bot_edited` / `on_user_edited` / `on_bot_deleted` / `on_user_deleted` 入口记一行，**每个提前返回都记原因**（chat 不对 / 重放 / 取不到 topic / 无映射 / 用户对不上等），前缀统一 `[同步诊断]`，方便 grep。稳定后可精简或删掉。
- 顺手修了一个小地方：`on_bot_edited` 取 topic 时也加上了与 `on_bot_incoming` 同款的兜底（`reply_to_top_id` 缺失时按论坛话题取 `reply_to_msg_id`），之前只有 `reply_to_top_id` 一条路。
- 测试：`test-edit-delete-sync-merged.py` 全过（单文件版对应测试 `test-edit-delete-sync.py` 15 组全过）。

## 十一、2026-12-01 补充：已读双向同步

- 背景：用户实测编辑同步已生效，但发现两点：① 话题里删消息后对方私聊里还留着（日志显示删除其实已同步 23:38:24，很可能是对方客户端刷新滞后，待用户重进私聊确认）；② **对方是否已读的勾没实时变**——话题里的消息一直是单勾，对方已读私聊也不会变双勾。原因是中继从没标过任何消息为已读：账号既不标私聊已读，也不标话题已读。
- 实现（与编辑/删除同步共用 `sync_map` 映射，只对本次启动后发出的消息生效）：
  - 入方向：`post_inbound` 把对方消息发进话题后，调 `_mark_dm_read`（`user_client.send_read_acknowledge(user_id, max_id=dm_msg_id)`）把私聊里那条标已读，对方那边勾变双勾。标已读失败只记日志，不影响中继。
  - 出方向：新增 `on_user_read` handler（只注册在 userbot 侧，`events.MessageRead` 默认只收“别人读了我发的消息”；`contents=True` 的内容已读、非私聊、无话题、无映射都直接跳过），按对方已读到的最远一条私聊消息（`event.max_id`），在 `sync_map` 里找到对应的最远一条话题消息，调 `_mark_topic_read` 按话题标已读。
  - `_mark_topic_read` 先走 `messages.readDiscussion(peer=GROUP_ID, msg_id=topic_id, read_max_id=...)`（话题是 thread，`msg_id` 就是话题号）；服务器不接受时退回 `send_read_acknowledge(GROUP_ID, max_id=...)` 整群标已读（可能顺带把别的话题里同号段的消息也标已读，只是勾的状态）。两种路径都记 `[同步诊断]` 日志，实测时看日志就知道走的哪条、勾变没变。
  - 注意：Telethon 1.46（最新版）的 `messages.readHistory` / `channels.readHistory` 都没有 `top_msg_id` 参数，所以按话题标已读只能靠 `readDiscussion`；如果实测双勾出不来，问题就在这里，再想别的办法。
- `register()` 返回的 handler 从 7 个变 8 个（新增 `on_user_read`）。
- 测试：新增 `test-read-sync-merged.py`（5 组全过：readDiscussion、失败回退、无映射/非私聊/内容已读不动作、入站标已读）；`test-edit-delete-sync-merged.py` 已更新（handler 数 8、入站标已读断言，全过）；单文件版对应测试在 `test-read-sync.py`（9 组全过）、`test-edit-delete-sync.py`（15 组全过）。测试文件都在 `~/workspace/mibot-ids-build/`，不在仓库里。

## 十二、2026-12-02 补充：贴表情双向同步 + 已读实测问题

- 背景：已读同步上线（0325c515）后用户实测，话题消息的勾还是单勾。查日志：`已读已同步 ... (readDiscussion)` 在 00:02–00:05 之间连续成功 10 次、一次都没走“整群”回退，说明服务器端标已读一直在正常执行，但 Swiftgram 里勾不变——很可能是客户端不刷新/不认话题级已读更新，待用户在官方客户端或重进话题后核对。`readDiscussion` 是目前唯一能按话题标已读的办法（`readHistory` 没有 `top_msg_id`，整群标已读又会把别的话题同号段消息也标已读，只能当失败回退）。
- 同一天用户又报：双击图片或字句贴表情（❤️👍等）没同步。这功能之前根本没做。
- 实现（与编辑/删除/已读同步共用 `sync_map` 映射，只对本次启动后发出的消息生效）：
  - Telethon 1.46 没有现成的反应事件，用 `events.Raw` 接 `UpdateMessageReactions`（`peer` + `msg_id` + `top_msg_id` + `reactions.results` 聚合计数）；发送用 `messages.SendReactionRequest`（`reaction=[ReactionEmoji(...)]`，传 `reaction=None` 就是取消）。
  - 更新给的是聚合计数（含本账号自己之前同步过去的），所以用 `reaction_mine`（只放内存，`(side, msg_id) -> set`，`side` 是 `t` 话题 / `d` 私聊）记下本账号在每条消息上贴了什么，收到更新时先减掉自己的，剩下的就是对方贴的，再原样贴到对面。两边最终收敛成所有表情的并集，删除同理；自己触发的更新靠 `reaction_mine` 直接判为“已同步”跳过，不会循环。
  - 表情用 key 表示：`("e", emoticon)` 是普通表情，`("c", document_id)` 是自定义表情（按 document_id 同步）；付费星星（`ReactionPaid`）不同步，直接跳过。`reaction_mine` 不持久化，重启后为空，极少数情况下可能多同步一次，无大碍。
  - 话题里的反应（`PeerChannel` 且 `channel_id` 是中继群、`top_msg_id` 是话题号）→ 查 `sync_map` 找私聊消息号，贴到私聊；私聊里的反应（`PeerUser`）→ 扫 `sync_map` 找话题消息号，贴到话题。无映射、别的群、不在话题里的反应都直接跳过（记一条 `[同步诊断]` 日志）。
  - 只注册在 userbot 侧（userbot 同时在群和私聊里，bot 不在私聊里）。
- `register()` 返回的 handler 从 8 个变 9 个（新增 `on_user_reaction`）。
- **教训（2026-12-02 00:2x，部署后立即发现）**：`events.Raw` 的 handler 收到的是原始 `Update` 对象本身，没有 `.update` 包装——第一版写成了 `update = event.update`，上线后每次更新都报 `AttributeError: 'UpdateNewChannelMessage' object has no attribute 'update'`，反应同步完全没跑。修法：`update = event`，并且注册时用 `events.Raw(types=UpdateMessageReactions)` 限定只收反应更新（Telethon 的 `Raw` 支持 `types` 参数过滤，`Raw.build` 直接返回 update 本身）。本地测试第一版也没发现，因为测试用的 `FakeRawEvent` 包装了 `.update`，接口模型就是错的；已改成直接传 update 本对象调用。测试：新增 `test-reaction-sync-merged.py`（10 组全过：双向同步、回环不动作、取消同步、无映射/别的群不动作、自定义表情、付费星星不同步、非反应更新不动作）；`test-read-sync-merged.py` 已更新（handler 数 9，全过）；单文件版对应测试在 `test-reaction-sync.py`（13 组全过）、`test-read-sync.py`（9 组全过）、`test-edit-delete-sync.py`（15 组全过）。测试文件都在 `~/workspace/mibot-ids-build/`，不在仓库里。

## 十三、2026-12-02 补充：同步上游新功能（/topics、隔离按钮、命令菜单、运维脚本）

- **背景**：上游 waylon1662/tg-pm-relay 在 2026-12-01 新增了 4 个功能，本仓库还没有；同时上游已把本仓库的广告隔离 / siy / 编辑删除已读贴表情同步反向移植回去，两边基本同频。用户 2026-12-02 01:05 立规矩：**以后上游新加功能都要同步移植到本仓库 + 线上部署并构建，保持两个仓库同步、功能一样**（我方只控制自己仓库，上游那边由 waylon 自己同步我方功能）。
- **/topics**：`handle_topics_command(topic_id)` 列出所有话题（`C.topics` 按话题号排序，名字取 `C.titles`，没有则 `用户 <ID>`，附 `_topic_link` 直达链接），发进当前话题；`on_bot_incoming` 里用 `first_cmd` 分发（`text.split(None, 1)[0].split("@")[0].lower()`），兼容 `/topics@机器人名`。同时把 `/dm`、`/reload` 的分发也改成 `first_cmd`（原来是精确匹配，`/dm@机器人名` 不触发）。
- **隔离复查按钮**：`quarantine_message` 发的说明带一行 inline 按钮（`Button.inline`）：🚫 拉黑 `q:block:<id>`、🚫 拉黑+举报 `q:report:<id>`、✅ 放行 `q:release:<id>`；`on_bot_callback`（`events.CallbackQuery`，只注册在 bot 侧）只认主人（`event.sender_id == C.ME_ID`，别人点回“只有主人能点这个”），解析 `q:<动作>:<id>` 后调 `quarantine_command`，成功后把说明改成“✔ 已处理”并去掉按钮；格式不对的数据直接忽略。命令（`/block` / `/report` / `/release`）照旧可用。
- **机器人命令菜单**：`BOT_COMMANDS`（8 个：dm、block、unblock、blocklist、report、release、reload、topics，带说明）+ `_set_bot_commands()`（`SetBotCommandsRequest` + `BotCommandScopeDefault`），`register()` 里起一个任务执行，失败只记日志。线上单文件版没有 `/reload`（改代码靠重部署），菜单是 7 个，`bot_setup()` 里走 Bot API `setMyCommands`。
- **运维脚本**：`scripts/` 三个通用脚本（直接从上游拷来）：`backup.sh`（备份 `state3.json` + 两个 session，默认保留 7 份，支持 REMOTE 经 ssh/scp 拉取）、`health_check.sh`（`systemctl is-active tg-relay3`，远程经 ssh）、`quarantine_check.sh`（读 `state3.json` 的 `quarantined`，输出 `count=<人数>`，有人等复查时退出码 2）。线上 Cloady 部署是容器、没有 systemd，这三个脚本只进仓库、不进部署镜像。
- **Telethon 1.46 注意**：`Button.inline(text, data)` 返回的是 `KeyboardInlineButton`，回调数据在 `button.type.data`（`InlineButtonTypeCallback`）里，不在 `button.data` 上；`KeyboardButtonCallback` 这个类型在 1.46 里已经没有了。测试里读数据要用 `getattr(b, "data", None) or getattr(getattr(b, "type", None), "data", b"")`。
- `register()` 返回的 handler 从 9 个变 10 个（新增 `on_bot_callback`）。测试：新增 `test-upstream-sync-merged.py`（14 组全过：注册、命令菜单、/topics、/topics@机器人名、按钮、回调数据、主人点拉黑、非主人拒绝、坏数据忽略）；`test-edit-delete-sync-merged.py`、`test-reaction-sync-merged.py`、`test-read-sync-merged.py` 的 handler 数期望已改成 10，全过。单文件版对应测试在 `test-upstream-sync-live.py`（14 组全过），回归 `test-edit-delete-sync.py`（15 组）、`test-reaction-sync.py`（13 组）、`test-read-sync.py`（9 组）全过。测试文件都在 `~/workspace/mibot-ids-build/`，不在仓库里。

## 十四、2026-12-02 补充：同步上游第二波 9 个提交 + 诊断日志清理

- **背景**：上游 waylon1662/tg-pm-relay 在 2026-12-02 07:26–08:26 CST 又连推 9 个提交（fe86137、0208fb0、a87c1f1、f973446、e8f4a60、ac147de、3822d76、328e54c、2b2657d），按用户 2026-12-02 01:05 立的同步规矩全部移植；同时把编辑/删除/已读/贴表情调试用的 `[同步诊断]` 日志清掉（已读/贴表情都已实测正常，诊断使命完成）。本次只改 `relay_logic.py`（+ `relay3.py` 给 ctx 补 `bot_token`），线上单文件版同步改了 `relay.py`。
- **指令消息 1 秒自动删（fe86137）**：新增 `_del_cmd(msg)`（`asyncio.create_task(_delete_later(C.user_client, [msg.id], 1))`），`on_bot_incoming` 里所有指令入口都调它：`/dm`（含 dm_enabled 关闭的提示路径）、`/reload`、`/topics`、`siy`（含 siy_enabled 关闭的提示路径）、隔离话题带 ID 命令、话题内 `/block` / `/unblock` / `/blocklist` / `/report`。`_delete_later` 的 docstring 改成“指令 1 秒后删；提示留着不删”；原来 `/dm` 提示 10 秒后删和两处开关关闭提示 10 秒后删都去掉了（提示现在留着）。
- **/topics 改版（0208fb0、a87c1f1、f973446、e8f4a60、3822d76、328e54c）**：`handle_topics_command` 重写——先调 `GetForumTopicsRequest` 取群里实际存在的话题，再调 `GetBlockedRequest` 取官方黑名单，只列“映射里有、话题还在、既不在 state 黑名单也不在官方黑名单”的人；每人一行 `◆ 昵称 @用户名 (ID) + 链接另起一行`（昵称和用户名实时 `get_entity` 取，取不到回退 `C.titles` / “未知用户” / “(无用户名)”），条目间空行；列表用 `_topic_note` 发出后 5 分钟自动删（a87c1f1 的 1 分钟被 328e54c 改成 5 分钟）。`_topic_note` 本来就返回 sent 消息，正好给 300 秒定时删用。
- **拉黑/举报后真删话题（ac147de）**：新增 `_delete_topic(topic_id)`（Bot API `deleteForumTopic`，Telethon 无此接口；合并版用 `urllib` + `asyncio.to_thread`，token 走 `C.bot_token`——`relay3.py` 的 ctx 里新加了 `bot_token=BOT_TOKEN`；线上单文件版直接用现成的 `bot_api_async`）、`_block_cleanup(user_id)`（删 `topics` / `titles` 映射并存盘，有话题就真删）、`_do_block(user_id, report=False)`（记黑名单 → `block_user` → `_block_cleanup` → 举报时发共享频道 → 确认发到 General，话题已删）。`execute_command` 的 `/block` 和 `/report` 改成直接调 `_do_block`（之前话题内 `/report` 只有记名单和发共享，没有 `block_user`，等于没真拉黑——这就是 6593454295 的 `/report` 发了也没反应的原因之一；现在修好了）；`quarantine_command` 的 `/block` 和 `/report` 补上 `block_user` + `_block_cleanup`（之前隔离里 `/block` / `/report` 也没调 `block_user`，只记了本地名单）；`reconcile_topics` 跳过已拉黑用户，不再重建其映射。
- **新话题信息卡按钮（2b2657d）**：`ensure_topic` 的信息卡不再写“拉黑此人：发 /block……”两行，改成两个 inline 按钮——🚫 拉黑 `t:block:<id>`、🚫 拉黑+举报 `t:report:<id>`；`on_bot_callback` 接受 `q:` 和 `t:` 两种前缀，`t:` 的只认 block/report，调 `_do_block`，回执“已拉黑”/“已拉黑+举报”，不改按钮说明（话题已删，说明随话题没了）。拉黑逻辑抽成 `_do_block` 共用后，`execute_command`、隔离命令、信息卡按钮三处走同一套。
- **合并版特有**：`_do_block(report=True)` 会调 `post_shared_report` 发共享黑名单频道（上游没有这一步），确认里按共享结果追加一行（“已发到共享黑名单频道……”/“共享黑名单频道未配置……”/“共享频道发送失败……”）；隔离 `/report` 仍走原分支（带 reasons/sample 当举报证据），只补了 `block_user` + `_block_cleanup`。**行为变化（线上版同步改了）**：线上单文件版之前 `/block` / `/report` 只记本地名单、从不调 Telegram `BlockRequest`（确认文案写的是“他那边不会有任何察觉”）；这次按上游/合并版对齐，改成真拉黑（`BlockRequest`）+ 真删话题，`/unblock` 也补了 `UnblockRequest`，确认文案改成“对方已拉入 Telegram 官方黑名单”。线上版的 `/dm` 仍是菜单里有、实现没有（旧缺口，本次没动）。
- **诊断日志清理**：合并版删了 32 处、线上版删了 29 处 `[同步诊断]`（事件入口日志和每个提前返回的原因日志全删；失败类日志保留但去掉前缀，如“标已读失败”“反应同步失败”“readDiscussion 失败”）。以后再出同步问题，靠“编辑已同步/删除已同步”等正常日志 + 映射本身定位，不再加临时诊断。
- 测试：`test-upstream-sync-merged.py` 重写成 39 组全过（新格式 /topics、_del_cmd 1 秒删、_do_block、话题内 /block /report、信息卡按钮 t:block、对账跳过已拉黑、/topics 跳过已拉黑、列表 5 分钟自动删、信息卡按钮、源码无诊断日志）；`test-upstream-sync-live.py` 重写成 36 组全过；回归 `test-edit-delete-sync-merged.py`（15 组）、`test-reaction-sync-merged.py`、`test-read-sync-merged.py`、`test-edit-delete-sync.py`（15 组）、`test-reaction-sync.py`（13 组）、`test-read-sync.py`（9 组）、`test-report-shared.py`（/report 确认改到 General 的新断言）、`test-id-siy-relay.py` 全过。测试文件都在 `~/workspace/mibot-ids-build/`，不在仓库里。

## 十五、2026-12-02 补充：自动归档脏标记修复（宋城实例）

- **背景**：用户 2026-12-02 19:04 报“私聊又没自动归档，还有消息推送”。宋城 南坤 user=8244601956，话题 4307：19:03:20 新建话题时归档成功，但随后双方来回发消息（19:03:26/:29/:54、19:04:40 对方发来，19:03:44/:59 本号在话题里回复），私聊一直留在主列表，推送也跟着来。
- **根因**：2026-11-30 为防 FloodWait（实测 3161 秒）加的 `ARCHIVE_MIN_INTERVAL=600` 按“上次归档成功时间”去重；但 Telegram 里任何新消息（对方发来或本号发出）都会把已归档私聊顶回主列表，19:03:20 之后的所有“保持归档”调用都在 10 分钟窗口内被跳过，要到 19:13:20 之后有新活动才会重新归档。
- **修复**：脏标记 + 60 秒节流。新增 `_archive_dirty`（set）+ `mark_archive_dirty(user_id)`：收到私聊（`on_incoming`/`on_user_incoming`，重放/拉黑/联系人等提前返回之后）与本号回复发出后都标记；`maybe_archive` 只有“最近归档过且之后无活动”才跳过（返回 True），有新活动但距上次调用不到 60 秒先跳过（返回 False，脏标记保留，下次活动再试），超过 60 秒重新调接口，成功后清脏标记。`ARCHIVE_MIN_INTERVAL` 由 600 改成 60（实测触发 FloodWait 的是“同一用户 1 分钟内多次调用”，60 秒间隔正好避开；撞上限流仍有 `_archive_blocked_until` 兜底）。线上单文件版 `relay.py` 与合并版 `relay_logic.py` 同步改。
- 测试：新增 `test-archive-dirty.py`（8 组全过，两版都跑：首次归档调接口、无活动跳过、脏标记 60 秒内跳过且保留、脏标记超 60 秒重新归档、FloodWait 退避窗口、联系人不归档、宋城时间线回放 +80s 重新归档）。测试文件在 `~/workspace/mibot-ids-build/`，不在仓库里。

## 十六、2026-12-03 补充：同步上游第三波 7 个提交（已读开关/归档静音/补漏网广告）

- **背景**：上游 waylon1662/tg-pm-relay 自上次同步点 2b2657d（2026-12-02 08:26 CST）之后又推 7 个提交（d37b337、1ff8a4b、b799578、b939753、f8e924c、4c85ed2、cf30590），最新 cf30590 为 2026-12-02 20:11 CST；2026-12-03 08:32、12:49 两次复查确认无更新的提交。用户 2026-12-03 12:48 点“部署，保持已读”授权部署，部署到汐云（relay-only，scp + restart，不碰 MiBot；MiBot 包链接当晚 22:58 CST 过期，本次不需要重传）。
- **归档后自动静音（d37b337）**：`maybe_archive` 里 `get_input_entity` 拆成独立 try（失败单独记日志并返回，FloodWait 退避逻辑保留）；归档成功后调 `UpdateNotifySettingsRequest(peer=InputNotifyPeer, settings=InputPeerNotifySettings(mute_until=2**31-1))` 永久静音，成功/失败各记一条日志。**适配点**：上游的静音写在归档 try 之后、归档失败也会执行；合并版/线上版有 60 秒节流 + 脏标记提前返回，静音只放在“归档真正成功”的路径里（跳过/失败不调，避免每次消息都多一次接口调用），下次活动重新归档时会补静音，最终一致。静音成功日志跟归档一样受 `verbose` 控制（启动巡检不刷屏）。新增导入 `telethon.tl.functions.account.UpdateNotifySettingsRequest`、`InputNotifyPeer`、`InputPeerNotifySettings`。线上单文件版同步改。
- **补漏网广告（b799578）**：`spam_filter.py` 的 MODERATE_PATTERNS 在“有需要”后加 `r"有资源"`、`r"需要\s*\+{1,}"`（上游注释原文），“有资源 需要+”同时命中两条（各 2 分，共 4 分 ≥ 阈值 3）进隔离；单条各 2 分不够阈值。线上单文件版的 MODERATE_PATTERNS 本来连“资源\s*\+”“有需要”都没有，同步加了同样的两条（注释略有改动），两边对该变体的判定一致。
- **已读开关（f8e924c/4c85ed2/cf30590）**：新增 `mark_read_on_forward` 配置。合并版：`relay3.py` 里 `MARK_READ_ON_FORWARD = cfg.get("mark_read_on_forward", False) is True` 并注入 ctx；`relay_logic.py` 的 `post_inbound` 里 `if getattr(C, "mark_read_on_forward", False): await _mark_dm_read(...)`（默认关）。线上版：模块级同名常量 + `on_incoming` 里同样的门控。`relay.json.example` 加 `"mark_read_on_forward": false`（上游默认值）。**线上实际配置设 true**（用户 2026-12-03 12:48 决定保持旧行为，对方仍能看到已读双勾）。README：已读那行改成“已读同步”（反方向默认不标 + 开关说明，保留合并版原有的 `on_user_read`/`readDiscussion` 细节）；新增“自动归档+静音”一行；1ff8a4b 里“垃圾过滤不再自动拉黑”那半句合并版早已写明（广告打分 + 隔离复查行），不用重复改。
- **不移植**：b939753（拉黑后删话题修崩）——合并版 `relay3.py:189` 的 ctx 已有 `bot_token`，`relay_logic.py:461` 的 `_delete_topic` 已在用 `C.bot_token`，上游修的正是已有东西；`relay3.py` 其余 diff 全是 waylon 个人化（“你”改 Nolan、bot 改 thea_muse_bot、硬编码 /home/carter、BOT_ID 默认值）。2026-12-02 记录的两个待修缺陷（deleteForumTopic 失败谎报已删、/block /report 确认只发 General）不在本次范围，没动。
- **测试**：新增 `test-upstream-sync-2026-12-03.py`（24 组全过：两版 spam 命中/单条分数/正常 0 分/旧变体、两版已读开关 true/false、两版配置读取、relay3 接入、example 默认值、两版归档静音四场景）；`test-archive-dirty.py` 更新调用次数断言（每次归档成功多一次静音调用）8/8 两版全过；`test-read-sync-merged.py` 加第 6 组（开关关不标已读）、`test-read-sync.py` 加 8b 组、`test-edit-delete-sync-merged.py` 的 ctx 补 `mark_read_on_forward=True`（第 4 组断言旧行为）；其余回归（upstream-sync 两版、edit-delete 两版、reaction 两版、report-shared、id-siy）全过。测试文件都在 `~/workspace/mibot-ids-build/`，不在仓库里。另：线上版测试导入需 `/app/pm-relay/mibot_config.json`（假 api_id/api_hash，仅供测试导入用，见 test-read-sync.py 头注）。

## 十七、2026-12-04 补充：引用（reply/quote）保留——合并版已覆盖，线上单文件版补齐

- **背景**：用户报 bug——对方在私聊里回复某条消息时带引用框，中继复制进话题后引用框丢了，只剩正文。根因两层：(1) Telegram 的 copyMessage/转发天生不带原消息的 reply_to；(2) 线上单文件版 `relay.py` 的 bot 轮询调 copyMessage 只传了 message_thread_id，没传 reply_to_message_id，也没查被引用消息在话题里的对应 ID。
- **合并版核查结论：无缺口，不用改**。`resolve_anchor(quote_dm)` 先查 `sent_map`（私聊消息 ID -> 话题消息 ID，即用户自己发出去的 out 方向，`state3.json` 里持久化），再扫 `fwd_map`（话题消息 ID -> 私聊消息 ID，即对方发来的 in 方向，同样持久化）；`resolve_quote_dm(topic_msg_id)` 反向同样两边都查。`post_inbound` 文本/常规媒体两路都把 `anchor or topic_id` 当 reply_to 传；`send_outbound` 也用 `resolve_quote_dm` 带引用发给对方。双向引用在合并版一直是完整的（README“双向引用”一行即指此）。唯一已知限制：投票/骰子/联系人/位置/地点那一路机器人重发不了，走 `ForwardMessagesRequest` 原生转发，引用框仍丢（代码里已注明），两边一致，本次没动。
- **线上单文件版修复（与合并版对齐，本次已部署到汐云）**：
  - 新增 `resolve_inbound_quote(user_id, quote_dm_id)` / `resolve_outbound_quote(topic_msg_id, user_id)`，与合并版 `resolve_anchor` / `resolve_quote_dm` 同款逻辑：入方向引用对方消息查 `msg_map_rev`，引用用户发出去的消息扫 `msg_map` 找 direction "out" 且 dm_msg_id 匹配的；出方向查 `msg_map` 取私聊消息号。
  - bot 路径：`on_incoming` 算出引用锚点后追加进 RLY1 口令（新 6 段格式 `RLY1 <topic_id> <fwd_id> <对方ID> <私聊原消息号> <被引用消息的话题ID>`，旧 3/5 段仍兼容）；`bot_poll_loop` 收到 6 段口令后 copyMessage 同时传 `reply_to_message_id` 和 `message_thread_id`。被引用消息已被删导致带引用复制失败时，退回无引用复制重试，保证消息本身一定进话题。
  - 非 bot 回退路径：`ForwardMessagesRequest` 天生不带 reply_to，带引用的消息改走重发（`send_message`/`send_file` + `reply_to=话题锚点`），重发失败或类型重发不了（投票/骰子/联系人/位置/地点）时退回原转发；没引用锚点时走原转发，行为不变。注意：重发的消息不再带“转发自”头，显示为本号直接发的。
  - 出站方向：`on_outgoing`（话题里回复 -> 发给对方）之前从不带引用，现查映射后传 `reply_to`，对方私聊里也有引用框了；实体/引用失败时逐级退回（先去实体、再去引用），保证消息本身一定发出去。
  - 查不到映射时一律退回现状（不带引用复制/发送，不报错）。只有本次部署后发出的消息才有映射，部署前发的消息被引用时仍无引用框——与编辑/删除同步同一限制。
- **测试**：新增 `test-quote-keep-2026-12-04.py`（34 组全过：两方向解析命中/落空、6/5/3 段口令兼容、带引用复制失败重试、on_incoming 两路口令段数与回退重发、on_outgoing 四场景、合并版 resolve_anchor/resolve_quote_dm 双向覆盖）；其余 13 个回归测试文件全过。另顺手修了一个既有问题：`test-upstream-sync-live.py` 与 `test-upstream-sync-merged.py` 的 `fake_delete_topic` 桩返回 `True`，而 2026-12-03 改版后 `_do_block` 对 `del_err` 调 `.lower()`（契约是成功返回 None、失败返回错误字符串），两文件都在第 9 组崩；已把桩改成返回 None，与契约一致。测试文件都在 `~/workspace/mibot-ids-build/`，不在仓库里。

## 十八、2026-12-05 补充：/block 并入 /report——指令简化

- **背景**：`/report` 现在 = `/block`（Telegram 真拉黑 + 本地记名单 + 删话题）+ 发到共享黑名单频道，两者完全重叠，菜单和按钮都是同一功能的两个入口。用户 2026-12-05 17:47 提出简化，17:50 确认方案。线上单文件版 `relay.py` 与合并版 `relay_logic.py` 同步改，`relay3.py` 只是入口、没有重复的菜单/处理逻辑，不用改。
- **改动**：
  1. **命令菜单**：`setMyCommands` 删掉 `{"command": "block", "description": "拉黑当前话题的对方"}`。线上版 7 个命令 → 6 个（dm/unblock/blocklist/report/release/topics），合并版 8 个 → 7 个（多一个合并版独有的 reload）。
  2. **`/block` 改成 `/report` 的隐藏别名**：话题内命令处理（线上 `topic_command`、合并版 `execute_command`）里 `/block` 与 `/report` 都走 `_do_block(report=True)`；隔离复查话题命令处理（线上 `quarantine_command`、合并版同名）里 `/block` 先归一化成 `/report` 再走举报分支，旧的“只拉黑不举报”分支已删。分发元组（`("/block", "/unblock", "/release", "/report")` 等）保留 `"/block"`——打 `/block` 靠它路由到别名处理。效果：打 `/block` 照样能用，行为与 `/report` 完全一致（拉黑 + 删话题 + 发共享频道）。
  3. **按钮**：删掉普通话题信息卡和隔离复查说明里的“🚫 拉黑”按钮，只留“🚫 拉黑+举报”和隔离话题的“✅ 放行”。旧消息上残留的拉黑按钮点到时不报错：`t:block` / `q:block` 的回调处理保留，行为改成与 report 相同（回执和说明都写“已拉黑+举报”）。
  4. **文案**：隔离话题介绍文案、按钮下“命令也还能用”那句、文件头注释里提 `/block` 的地方都去掉；`/unblock`、`/blocklist`、`/release`、`/topics`、`/dm` 的文案不动；`_do_block` 确认文案里“解除：在任意话题发 `/unblock` …”那句不动。
- **代价（用户已知并接受）**：以后每次拉黑都会发到共享黑名单频道，没有“只拦自己、不共享”的选项了。如以后想恢复，需把别名位置的 `report=True` 改回 `report=False` 并恢复菜单/按钮（别名位置代码里有 `2026-12-05 简化` 标注）。
- **测试**：`test-upstream-sync-live.py`（37 组）与 `test-upstream-sync-merged.py`（40 组）按新行为更新后全过：菜单命令数 6/7 且无 block；隔离说明和新话题信息卡只剩两个/一个按钮；旧 `q:block`/`t:block` 按举报处理（回执“已拉黑+举报”）；话题内 `/block` 断言拉黑 + 删话题 + 发共享频道。其余 14 个回归测试文件全过（archive-dirty 两版各 8/8、archive-sweep-pacing 6、delete-topic-honest 24、edit-delete 两版 19/20、id-siy 22、quote-keep 34、reaction 两版 11/13、read-sync 两版 9/12、report-at-suffix 15、report-shared 27、upstream-sync-2026-12-03 24），总计 329 组、0 失败。测试文件都在 `~/workspace/mibot-ids-build/`，不在仓库里。

## 十九、2026-12-05 补充：自动归档文件夹感知 + 限流后补扫（初十一实例）

- **背景**：用户 2026-12-05 18:20 报“怎么总是不自动归档”，点名初十一（8126536377）。实测确认：初十一是当天 18:17:20 刚来的陌生人、话题 4679 刚建；18:12 重启部署（§十八的简化上线）后，启动巡检 `sweep_archives` 对 98 个话题用户逐个调 `EditPeerFoldersRequest`，18:15:34 撞 Telegram 限流 `FloodWait 743 秒`（到约 18:28），期间所有归档调用被静默跳过；初十一建话题后和两次回复后的归档全落在限流窗口里，所以一直挂在主列表。结构原因有二：(1) 巡检盲目调接口——98 个话题不管已归档没归档全打一遍（实测当时 64 个已归档），启动就把额度打爆；(2) 巡检只在启动时跑一次，限流结束后没人补归档，要等下条消息或下次重启。另实测：`iter_dialogs()` 返回的对话里 `folder_id=1` 表示已归档，`None/0` 表示在主列表。
- **改动（线上 `relay.py` 与合并版 `relay_logic.py` 同步，`relay3.py` 不用改）**：
  1. **巡检先查文件夹状态**：新增 `_dialog_folder_map()`，一次 `iter_dialogs()` 拉全部对话，建 `user_id -> folder_id` 映射；`sweep_archives` 只对 `folder_id` 为 `None/0`（在主列表）的话题用户调 `maybe_archive`，已归档（`folder_id=1`）的不调接口直接记为已确认，映射里找不到对话的跳过（没有对话就没什么可归档）。拉列表失败时返回 `None`，巡检退回逐个确认（旧行为）。成功归档后停 3 秒的 pacing 保留；日志行“启动归档巡检完成：已确认归档 N 个陌生人私聊”保留原格式，N 仍按原来口径计（成功归档 + 已在归档状态的都算确认）。`maybe_archive` 热路径（每次消息后调用）不新增任何对话列表调用。
  2. **限流结束后自动补扫**：`maybe_archive` 撞 `FloodWaitError` 的两处分支（`get_input_entity` 和 `EditPeerFoldersRequest`）记下 `_archive_blocked_until` 后调 `_schedule_archive_resweep()`；模块级标志 `_archive_resweep_scheduled` 防重复挂任务（已挂一个就不再挂）；后台任务 `_archive_resweep_after_wait()` 睡到解禁时间后跑一遍文件夹感知的巡检，跑完（或跳过）清标志。另加 `_sweep_running` 标志防启动巡检和补扫并发跑：补扫发现巡检在跑就跳过，`sweep_archives` 自己被并发调时也直接跳过。补扫本身失败只记日志，不影响中继。补扫是后台任务、只在撞限流后挂起，平时不产生后台任务。
- **测试**：新增 `test-archive-resweep-2026-12-05.py`（两版各 4/4 全过：`EditPeerFoldersRequest` 撞限流后挂补扫、再撞一次不重复挂、解禁后补扫自动归档且标志清掉；`get_input_entity` 撞限流同样挂补扫；`_sweep_running` 时补扫和直接调 sweep 都跳过；标志清掉后下次再撞限流能重新挂）。`test-archive-sweep-pacing-2026-12-03.py` 更新后 20 项全过（旧场景不变；新增文件夹感知场景：已归档用户不调接口、映射外用户跳过、N 含已归档用户；拉列表失败退回逐个确认；源码断言 sweep 查文件夹状态、maybe_archive 不拉对话列表）。`test-archive-dirty.py` 两版 8/8 全过（顺带验证：脏测试里撞限流挂起的补扫任务在循环关闭时跑起来，走了拉列表失败退回逐个确认的兜底）。其余 13 个回归测试文件全过（delete-topic-honest 24、edit-delete 两版 19/20、id-siy 22、quote-keep 34、reaction 两版 11/13、read-sync 两版 9/12、report-at-suffix 15、report-shared 27、upstream-sync-2026-12-03 24、upstream-sync-live 37、upstream-sync-merged 40），16 个文件总计 343 组 PASS 行、0 失败。测试文件都在 `~/workspace/mibot-ids-build/`，不在仓库里。另：VM 重置会清掉 `/app/pm-relay/mibot_config.json`（线上版测试导入必需），本次已按旧例重建假值 dummy 文件（api_id 123456、假 api_hash，仅供测试导入用）；VM 再重置还会丢，下次跑线上版测试需重建。
