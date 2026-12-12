# 钉钉平台规范（DingTalk Adapter Reference）

本文件补充钉钉环境下 `im-copilot` 的 CLI 规范、消息发送与订阅运维细节；通用编排流程见 [SKILL.md](../SKILL.md)。

## 1. CLI 基础与代理规则

- 所有 `dws` 命令统一清空代理直连，保持原生 TLS 校验：
  ```bash
  env -u http_proxy -u https_proxy -u all_proxy -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY dws ...
  ```
- 若当前环境登录了多个组织账号，先运行 `dws profile list --format json` 核对目标组织，所有读写及监听命令通过 `--profile <corpId:userId>` 保持同一组织，严禁跨组织混用 ID 或私自 `profile switch`。

## 2. 身份与群定位

1. **本人信息**：`dws contact +me --format json` 获取 `name` 与 `userId`。
2. **群与 `openDingTalkId` 核对**：
   - 群 ID 未知时用 `dws chat +chat-search --query "<关键词>" --format json`（多候选必须先消歧，禁止默认取第一项）。
   - 用 `dws chat +chat-messages --group "<CID>" --limit 10 --no-reactions --format json` 核对本人在该群的 `senderId`（`openDingTalkId`，即 `state_ops.py init --owner-external-id`）与群昵称。

## 3. 实时监听边界与配额保护

- **入口命令**：底层适配器调用 `dws event +listen-im`（`group` 模式传 `--kind group --chat-id <CID> -f ndjson`；`at_me` 模式传 `--kind at-me -f ndjson`）。该命令内置 `flatten=true`，**严禁追加 `--flatten` 参数**。
- **Self-loop 过滤与本人指令 8 秒补采**：`dws event` 服务端长连接会过滤当前登录 OAuth 账号自己发出的消息。为此 `DingTalkAdapter` 声明 `supports_self_events = False`，`collector.py` 在 `group` 模式下会自动开启一条 **8 秒**轻量轮询线程（`dws chat +chat-messages --limit 8 --no-reactions`），在丢弃 `messageAiSendFlag == "DWS"` 及 `【AI助手回复，非本人】` 消息后把本人新发言合流进事件收件箱，仅对 `@自己`、`/ai`、`@ai`、`@助手` 或引用 AI 消息的本人指令放行唤醒。启动前会先记录基线，不会重放启动前的历史本人发言。
- **启动前巡检残留订阅**：
  ```bash
  env -u http_proxy -u https_proxy -u all_proxy -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY dws event status -f json
  ```
  若看到 `bus.state == "not_running"` 但服务端仍有多条历史 `active` 订阅，先提示用户用 `dws event stop --all --dry-run` 核对，确认后再加 `--yes` 清理，防止占满订阅额度。
- **创建失败 `0/2/1` 重试预算**：
  - `retryable=false`：禁止重试（额外 0 次）。
  - `retryable=true`：最多额外重试 2 次，且必须遵守返回的 `retry_after_seconds` / `next_retry_at`。
  - 未标明 `retryable`：最多额外重试 1 次。
  - 遇到 `in_flight` / `cooldown` / `terminal_hold` 时不得并发启动或换参数绕过。

## 4. 群内回复、文件与媒体操作

- **群内 `@人` 必须走 Markdown 通道**：严禁在 `+messages-reply` 中使用 `--at-open-dingtalk-ids`（会露出原始 `<@openDingTalkId>`）。统一使用：
  ```bash
  env -u http_proxy -u https_proxy -u all_proxy -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY \
    dws chat +messages-send --as user --group "<CID>" --title "<标题>" \
      --markdown "【AI助手回复，非本人】<@SENDER_ID> <正文>" \
      --at-open-dingtalk-ids "<SENDER_ID>" \
      --ai-tag=true --yes --format json
  ```
  发完后立即调用 `dws chat +chat-messages --group "<CID>" --limit 3 --no-reactions --format json` 核验消息已渲染为 `@姓名` 且无原始 ID 残留，同时把返回的 `openMessageId` 传给 `state_ops.py record-ai-msg`。
- **上传新版与撤回旧版**：
  1. `cd "<work_dir>"` 后使用相对文件名逐个上传新版（带 `--ai-tag=true`）。
  2. 调用 `dws chat +messages-query-send-status --open-task-id "<ID>" --format json` 取回新版 `openMessageId` 存入 `latest_file_msg_ids`。
  3. 对上一版本的 `latest_file_msg_ids` 逐个调用 `dws chat +messages-recall` 撤回（超撤回时限如实说明）。
- **媒体下载与识图**：当事件 `has_media == true` 且语义不清时，调用 `dws chat +messages-resource-download` 下载到 `scratch/` 子目录，并委派 `research` subagent 看图提取内容，避免主会话加载图片造成上下文膨胀。

## 5. 停止监听后的清理校验

向 `collector.py` 发送 `SIGTERM` 并确认其退出后，执行 `dws event status -f json` 确认 `collector` 创建的临时订阅已从服务端注销；若仍有残留，经用户确认后执行 `dws event stop <subscribe_id> --dry-run` → `--yes`。
