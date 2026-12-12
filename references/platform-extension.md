# 多平台扩展指南（接入飞书 / 企业微信等）

`im-copilot` 的调度器（`collector.py`）、防抖与 L1 相关性门控（`wait_event.py`）、话题状态机（`state_ops.py`）和主工作流（`SKILL.md`）均为平台无关设计。新增平台只需完成以下三步，无需改动调度核心。

## 1. 新增适配器模块

在 `scripts/adapters/<platform>.py` 新建类并继承 [base.py](../scripts/adapters/base.py) 的 `IMAdapter`，设置类属性 `supports_self_events`（默认为 `True`；若该平台实时流也会过滤本人消息，则设为 `False`，`collector.py` 会自动开启 8 秒轻量轮询线程补采本人指令），并实现 4 个方法：

1. `build_listen_cmd(state, dry_run=False) -> list[str]`
   - 返回可长驻运行的监听子进程命令（例如飞书开放平台长连接 WebSocket client / CLI、企业微信回调桥接进程），将事件以单行 JSON 输出到 `stdout`，将就绪状态行输出到 `stderr`。
2. `parse_stderr_line(line) -> dict | None`
   - 当连接就绪时返回 `{"type": "ready", ...}`（可选附带 `bus_pid` / `subscribe_id`），`collector.py` 据此把 `collector_runtime.json` 置为 `ready`。
3. `parse_event_line(line, state) -> dict | None`
   - 将平台原始事件映射为 `make_normalized_event(...)` 标准结构，重点填准：
     - `event_kind`（`group_message` / `at_me` / `direct_message` / `recall` / `reaction`）
     - `is_at_me`（平台原生 `@` 实体或 `at_patterns` 命中）
     - `is_self` / `is_ai_sent`（防自循环与 AI 消息回流）
     - `quoted_message`（用于 L1 的 `quoted_owner_or_ai` 精准触发）
     - `has_media`（决定是否先下载识图）
4. `poll_recent_messages(state, limit=25) -> list[dict]`
   - 供 `backfill.py` 在冷启动或断线恢复时拉取历史消息并转为同一 `NormalizedEvent` 列表。

## 2. 注册适配器

在 [scripts/adapters/__init__.py](../scripts/adapters/__init__.py) 的 `_ADAPTERS` 字典注册新平台键名（例如 `"feishu": FeishuAdapter`、`"wecom": WeComAdapter`）。

## 3. 补充平台操作参考

在 `references/platform-<platform>.md` 补齐该平台的回复通道与合规规范：
- 鉴权方式与多租户/多组织隔离参数（映射入 `state.platform_config`）
- 群内 `@提出人` 的真高亮语法与发送验证命令
- 文件上传、状态回查与旧版撤回机制
- AI 身份标识要求（如固定前缀 `【AI助手回复，非本人】` 与平台机器人/角标标记）
- 监听断开与资源清理核验方式
