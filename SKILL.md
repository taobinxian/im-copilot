---
name: im-copilot
description: >-
  Real-time IM collaboration copilot via persistent event streams (currently
  supporting DingTalk via dws event +listen-im, and extensible to Feishu and
  WeCom). Use when the user asks to monitor an IM group or @mentions in real
  time, immediately acknowledge and act on @me requests, track whether non-@me
  group messages are relevant follow-ups to prior @me topics, enforce an
  autonomous-vs-escalation decision boundary, or manage deliverable version
  uploads and recalls.
---

# IM Copilot（实时事件驱动协同）

通过**常驻事件流收集 + 本人指令 8 秒短轮询补采 + 秒级响应式唤醒 + 活跃话题相关性追踪**，实现毫秒至秒级的群聊与 `@我` 协同。当前内置钉钉适配器，架构已按平台无关事件模型解耦，后续可平滑接入飞书、企业微信。

## 平台支持与按需加载

| 平台 | 状态 | 必读参考 |
|---|---|---|
| `dingtalk`（钉钉） | 已接入 | [platform-dingtalk.md](references/platform-dingtalk.md) |
| `feishu` / `wecom` 等 | 预留扩展接口 | [platform-extension.md](references/platform-extension.md) |

启动任何监听或回复动作前，先读取目标平台对应的参考文档。

---

## 全局铁律

1. **显式 AI 身份标识**：所有由 AI 代发的群消息、文件与卡片必须携带平台 AI 标记（如钉钉 `--ai-tag=true`），且正文开头固定写明 `【AI助手回复，非本人】`，严禁省略或以本人名义发言。
2. **先秒回收到再干活**：只要收到需要动手处理的 `@我` 指令、交付物反馈或需行动的相关跟进（纯礼节致谢与无关闲聊除外），第一步必须先在群里 `@提出人` 回复简短「`【AI助手回复，非本人】` 收到，正在处理……」，并立即执行 `state_ops.py mark-handled` + `record-ai-msg` + `upsert-topic`；然后再查资料、改代码或改文档，完成后补发最终结果。
3. **本人指令防误触与状态隔离**：
   - 在过滤 self-loop 的平台（如钉钉）上，`collector.py` 会在 `group` 模式下自动挂载一条 **8 秒轻量短轮询线程**（`+chat-messages --limit 8`），把本人发的新消息合流进 `events_inbox.jsonl`。
   - **本人发消息仅在命中以下 3 条显式规则之一时唤醒 Agent**（其余本人正常群聊只记入 `recent_messages` 作上下文，绝不插嘴）：
     1. 群内手动 **`@自己`**（命中 `at_patterns` 或 `<@external_id>`）；
     2. 消息以 **`/ai`、`@ai`、`@助手`** 开头（可在 `init` 时用 `--self-trigger-prefix` 自定义，不区分大小写）；
     3. **直接引用回复 AI 发过的消息**（命中 `ai_sent_msg_ids` 或 `【AI助手回复，非本人】` 前缀）。
   - 运行态文件（`copilot_state.json`、`collector_runtime.json`、`events_inbox.jsonl`）全部落在当前会话 `scratch/` 目录，严禁写入用户交付目录。
   - `collector.py` 只写 `collector_runtime.json` 与 `events_inbox.jsonl`；`copilot_state.json` 仅由 `wait_event.py` / `state_ops.py` / `backfill.py` 原子更新。
4. **干净启停，禁止留僵尸订阅**：停止监听时向 `collector.py` 发送 `SIGTERM`（或 `manage_task kill` 后按平台参考核验服务端订阅已释放），严禁直接 `kill -9` 跳过清理。

---

## 阶段一：初始化与启动实时监听

1. **识别身份与目标**：按平台参考获取本人 `user_id`、`external_id`（如钉钉 `openDingTalkId`）、`at_patterns` 以及目标群 ID（`mode="group"` 单群实时模式，同时捕获 `@我` 与非 `@我` 群消息）或全账号模式（`mode="at_me"`）。
2. **初始化状态文件**：
   ```bash
   python3 ~/.agents/skills/im-copilot/scripts/state_ops.py init \
     --state "<scratch>/copilot_state.json" \
     --platform dingtalk \
     --mode group \
     --channel-id "<CID>" \
     --channel-name "<群名>" \
     --owner-name "<姓名>" \
     --owner-nickname "<昵称>" \
     --owner-user-id "<userId>" \
     --owner-external-id "<openDingTalkId>" \
     --work-dir "<交付物目录>"
   ```
   多组织场景加 `--profile "<corpId:userId>"`。
3. **启动常驻收集器（`IsDaemon: true`, `WaitMsBeforeAsync: 500`）**：
   ```bash
   python3 ~/.agents/skills/im-copilot/scripts/collector.py \
     --state "<scratch>/copilot_state.json"
   ```
4. **冷启动补拉（可选）**：如需衔接启动前几分钟内的历史消息，执行一次：
   ```bash
   python3 ~/.agents/skills/im-copilot/scripts/backfill.py \
     --state "<scratch>/copilot_state.json" --limit 20
   ```
5. **挂起秒级唤醒器（`IsDaemon: false`, `WaitMsBeforeAsync: 500`）**：
   ```bash
   python3 ~/.agents/skills/im-copilot/scripts/wait_event.py \
     --state "<scratch>/copilot_state.json"
   ```
   调用后停止输出其他工具，结束本回合；收到新消息或异常退出时系统会自动唤醒主会话。

---

## 阶段二：唤醒后的事件分发（`@我` + 相关性判定）

每次由 `wait_event.py` 唤醒后，按输出 `status` 分支处理：

### 1. `status == "COLLECTOR_DOWN"`（收集器异常或断开）

- 读取返回中的 `runtime.last_stderr` 与 `exit_code`。
- 若属可重试连接异常且未超平台重试预算（钉钉遵守 `0/2/1` 规则与 `cooldown`），重启 `collector.py`（`IsDaemon: true`）→ 运行 `backfill.py` 补拉断线空窗期消息 → 再拉起 `wait_event.py`。
- 若属不可重试错误或权限/配额阻塞，停止重试并直接向用户汇报原因与现场日志。

### 2. `status == "EVENTS"`（收到已防抖合并的触发事件）

先检查 `events` 中是否存在 `has_media == true` 且正文语义不明的消息；若有，按平台参考下载媒体文件并委派 `research` subagent 看图提取文字/问题后再分类。

#### 分支 A：针对交付物/文档的修改要求或反馈（无论是否 `@我`）
1. **先秒回收到**：`@提出人` 发简短「`【AI助手回复，非本人】` 收到，正在按要求处理……」→ 立即跑 `state_ops.py mark-handled`、`record-ai-msg` 与 `upsert-topic --status in_progress`。
2. 修订源码/文档并递增版本号（如 `V1.0 → V1.1`），校验无敏感凭据或过期测试地址并确认渲染正常。
3. 上传新版文件并记录新消息 ID，撤回 `latest_file_msg_ids` 中的旧版文件（超撤回时限则如实说明）。
4. `@提出人` 发送完成通知并回查渲染；调用 `state_ops.py upsert-topic --status waiting_feedback` 与 `record-ai-msg`，更新 `latest_files`，并向用户汇报处理结果。

#### 分支 B1：显式 `@我`（`is_at_me == true`）、直接引用本人/AI 消息，或本人显式指令（`self_at_me` / `self_trigger_prefix` / `self_quoted_ai`）
- **纯礼节性致谢/收到**（如“收到谢谢”）：仅执行 `state_ops.py mark-handled`，静默不刷屏；若对应话题已完结可执行 `close-topic`。
- **可自主执行**（含本人发出的 `/ai`、`@ai`、`@助手`、`@自己` 或引用 AI 续追指令，以及本地文档/代码可核实问答、补充说明、非对外商务/验收承诺类修订）：
  1. 本人指令默认视为已有本人授权，仍遵守「先秒回收到再干活」并跳过“待本人拍板”拦截；但涉及不可逆破坏性外部操作或生产变更仍先在当前会话确认。
  2. 耗时操作先秒回收到并执行 `mark-handled` + `record-ai-msg` + `upsert-topic --status in_progress`。
  3. 执行完发最终结果，记录 `record-ai-msg`，更新话题状态（完结用 `close-topic`，待对方确认用 `upsert-topic --status waiting_feedback`），并向用户汇报「谁触发、要求什么、代办了什么、回复了什么」。
- **不可自主拍板**（个人日程/参会时间、人力/出差/现场支持、研发排期/加需求、商务或验收口径承诺、账号权限/生产操作、跨方争议或多义诉求）：
  - **严禁代拍板**：执行 `state_ops.py mark-handled` 并 `upsert-topic --status pending_decision`，记入 `pending_decisions`。必要时先回一句「`【AI助手回复，非本人】` 收到，待确认后回复」，立即向用户列出原消息上下文、决策点及 2–3 个回复草稿。

#### 分支 B2：未 `@我` 但命中 L1 相关性规则唤醒的群消息（L2 语义判定）
结合 `wait_event.py` 输出的 `trigger_reasons`、`matched_topic_ids`、`active_topics` 与 `recent_messages`，将每条未 `@我` 消息判定为三类之一：
1. **`related_actionable`（相关且需要行动）**：例如紧接 `@我` 之后补充需求/纠偏、补发截图、或回答了 AI/本人前面的待确认问题。
   - 归并到对应 `topic_id`（用 `upsert-topic` 更新参与人、关键词与消息 ID），按分支 A 或分支 B1 执行与回复。
2. **`related_context_only`（相关但仅作背景参考）**：例如顺嘴补充上下文、团队内部口头对齐、“好的知道了”等无需 AI 介入的消息。
   - 执行 `state_ops.py upsert-topic --note "<摘要>"` 与 `mark-handled`，**不在群里刷屏发言**。
3. **`unrelated`（与当前活跃话题无关）**：
   - 执行 `state_ops.py mark-handled`，静默跳过。

### 3. 回合收尾：零空窗续接监听
所有分支处理完毕后，必须在当前回合末尾**立即再次启动 `wait_event.py`**（`IsDaemon: false`, `WaitMsBeforeAsync: 500`）继续监听，直到用户明确要求停止。

---

## 阶段三：结束监听与清理

1. 终止正在等待的 `wait_event.py` 任务。
2. 对 `collector.py` 发送 `SIGTERM`（等待其干净退出并由适配器释放服务端订阅；避免 `kill -9`）。
3. 执行 `state_ops.py status --state "<scratch>/copilot_state.json"` 确认 `collector.status == "stopped"`，并按平台参考核验服务端无残留活跃订阅。
