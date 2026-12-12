# im-copilot

Real-time, platform-extensible IM collaboration Agent Skill powered by persistent event streams, active-topic relevance tracking, and dual-channel self-command support.

Currently ships with a **DingTalk** adapter (`dws event +listen-im`), and isolates platform logic behind `IMAdapter` so **Feishu (Lark)**, **WeCom**, or other IM platforms can be plugged in without rewriting orchestration or gating logic.

## Platform Support

| Platform | Status | Reference |
|---|---|---|
| `dingtalk` | Supported (`dws event +listen-im` + 8s self-command poll) | [platform-dingtalk.md](references/platform-dingtalk.md) |
| `feishu` / `wecom` | Extensible via `IMAdapter` interface | [platform-extension.md](references/platform-extension.md) |

## Key Capabilities

- **Second-level `@me` response**: Long-lived `collector.py` streams platform IM events into `events_inbox.jsonl` while `wait_event.py` wakes the agent immediately after a 1.8s debounce window (merging rapid-fire multi-message bursts such as text + screenshot).
- **Two-tier relevance tracking for non-`@me` messages**:
  - **L1 local gating** (zero LLM tokens for unrelated chatter): drops noise silently when no active topics exist; wakes immediately when a message quotes the owner/AI, comes from an active topic participant within the follow-up window, or hits active topic keywords / deliverable filenames.
  - **L2 semantic triage**: classifies triggered follow-ups into `related_actionable`, `related_context_only` (silent topic note), or `unrelated`.
- **Dual-channel owner self-commands (anti-false-trigger)**:
  - On platforms that filter self-loop events server-side (such as DingTalk `dws event`), `collector.py` runs a lightweight 8-second poll (`+chat-messages --limit 8`) after recording a startup baseline.
  - Owner messages **only** wake the agent when explicitly matching one of 3 rules: `@yourself`, command prefix (`/ai`, `@ai`, `@助手`), or quoting an AI reply — normal owner group chat is only stored in `recent_messages` as context.
- **Strict AI disclosure & decision boundary**: Always marks outbound AI messages (`--ai-tag=true` + `【AI助手回复，非本人】`), acknowledges first before long work, handles versioned deliverable upload/recall, and escalates schedule/scope/permission/ambiguous requests instead of deciding on the owner's behalf.

## Prerequisites

- Python 3.9+ (standard library only — zero external Python dependencies)
- For DingTalk: authenticated [`dws`](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli) CLI (`dws event +listen-im`, `dws chat +chat-messages`, `dws chat +messages-send`, `dws contact +me`)

## Installation

```bash
git clone https://github.com/taobinxian/im-copilot.git
cd im-copilot
./install.sh
```

Preview target skill directories before copying:

```bash
./install.sh --dry-run
```

If migrating from the legacy scheduled-polling `dingtalk-group-copilot` skill:

```bash
./install.sh --remove-legacy
```

## Script Architecture

All runtime state (`copilot_state.json`, `collector_runtime.json`, `events_inbox.jsonl`) is isolated in the session's `scratch/` directory, with strict write-ownership separation:

- `scripts/state_ops.py`: Atomic JSON state initialization and CLI (`init`, `mark-handled`, `record-ai-msg`, `upsert-topic`, `close-topic`, `status`).
- `scripts/collector.py`: Persistent daemon (`IsDaemon: true`) running the platform stream + optional 8s self-poll thread, with clean `SIGTERM` subscription release.
- `scripts/wait_event.py`: Reactive watcher with 1.8s debounce, L1 relevance gating, 3-rule self-command isolation, and `COLLECTOR_DOWN` health detection.
- `scripts/backfill.py`: Cold-start and disconnect-window historical message catch-up.
- `scripts/adapters/`: Platform abstraction (`base.py`), registry (`__init__.py`), and DingTalk implementation (`dingtalk.py`).

## Extending to Feishu / WeCom

See [references/platform-extension.md](references/platform-extension.md) for the 3-step guide to adding a new `IMAdapter` subclass.

## License

[MIT](./LICENSE)
