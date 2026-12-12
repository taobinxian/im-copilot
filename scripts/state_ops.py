#!/usr/bin/env python3
"""Atomic state management and CLI helpers for im-copilot."""

from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
import tempfile
import time
from typing import Any


def now_iso() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def now_ms() -> int:
    return int(time.time() * 1000)


def scratch_dir_for(state_path: str) -> str:
    return os.path.dirname(os.path.abspath(state_path))


def runtime_path_for(state_path: str) -> str:
    return os.path.join(scratch_dir_for(state_path), "collector_runtime.json")


def inbox_path_for(state_path: str) -> str:
    return os.path.join(scratch_dir_for(state_path), "events_inbox.jsonl")


def load_json(path: str, default: Any = None) -> Any:
    if not os.path.exists(path):
        return default
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json_atomic(path: str, data: Any) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def is_pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _append_unique_bounded(items: list[str], new_items: list[str], limit: int) -> list[str]:
    seen = set(items)
    merged = list(items)
    for item in new_items:
        if item and item not in seen:
            seen.add(item)
            merged.append(item)
    if len(merged) > limit:
        merged = merged[-limit:]
    return merged


def _cmd_init(args: argparse.Namespace) -> int:
    scratch_dir = scratch_dir_for(args.state)
    os.makedirs(scratch_dir, exist_ok=True)
    events = [e.strip() for e in (args.events or "message").split(",") if e.strip()]
    platform_config: dict[str, Any] = {"events": events}
    if args.profile:
        platform_config["profile"] = args.profile

    at_patterns = [p for p in (args.at_pattern or []) if p]
    if args.owner_name and f"@{args.owner_name}" not in at_patterns:
        at_patterns.append(f"@{args.owner_name}")
    if args.owner_nickname and f"@{args.owner_nickname}" not in at_patterns:
        at_patterns.append(f"@{args.owner_nickname}")

    state = {
        "schema_version": 1,
        "platform": args.platform,
        "mode": args.mode,
        "channel": {
            "id": args.channel_id or "",
            "name": args.channel_name or "",
        },
        "platform_config": platform_config,
        "owner": {
            "name": args.owner_name or "",
            "nickname": args.owner_nickname or "",
            "user_id": args.owner_user_id or "",
            "external_id": args.owner_external_id or "",
            "at_patterns": at_patterns,
        },
        "work_dir": args.work_dir or "",
        "scratch_dir": scratch_dir,
        "current_version": args.version or "V1.0",
        "latest_files": [],
        "latest_file_msg_ids": [],
        "handled_msg_ids": [],
        "ai_sent_msg_ids": [],
        "active_topics": [],
        "pending_decisions": [],
        "recent_messages": [],
        "topic_ttl_minutes": args.topic_ttl_minutes,
        "follow_up_window_minutes": args.follow_up_window_minutes,
        "self_trigger_enabled": args.self_trigger_enabled,
        "self_poll_interval_sec": args.self_poll_interval,
        "self_trigger_prefixes": args.self_trigger_prefix or ["/ai", "@ai", "@助手"],
        "inbox_cursor": 0,
        "last_handled_time": "",
        "last_checked_time": now_iso(),
    }
    save_json_atomic(args.state, state)
    print(json.dumps({"ok": True, "state_path": os.path.abspath(args.state), "mode": args.mode}, ensure_ascii=False))
    return 0


def _cmd_mark_handled(args: argparse.Namespace) -> int:
    state = load_json(args.state)
    if state is None:
        print(f"State file not found: {args.state}", file=sys.stderr)
        return 1
    state["handled_msg_ids"] = _append_unique_bounded(
        state.get("handled_msg_ids", []), args.msg_id, limit=500
    )
    state["last_handled_time"] = now_iso()
    state["last_checked_time"] = state["last_handled_time"]
    save_json_atomic(args.state, state)
    print(json.dumps({"ok": True, "handled_count": len(state["handled_msg_ids"])}, ensure_ascii=False))
    return 0


def _cmd_record_ai_msg(args: argparse.Namespace) -> int:
    state = load_json(args.state)
    if state is None:
        print(f"State file not found: {args.state}", file=sys.stderr)
        return 1
    state["ai_sent_msg_ids"] = _append_unique_bounded(
        state.get("ai_sent_msg_ids", []), args.msg_id, limit=200
    )
    if args.topic_id:
        for t in state.get("active_topics", []):
            if t.get("topic_id") == args.topic_id:
                t["related_msg_ids"] = _append_unique_bounded(
                    t.get("related_msg_ids", []), args.msg_id, limit=100
                )
                t["last_active_at"] = now_iso()
                t["last_active_ms"] = now_ms()
    save_json_atomic(args.state, state)
    print(json.dumps({"ok": True, "ai_sent_count": len(state["ai_sent_msg_ids"])}, ensure_ascii=False))
    return 0


def _cmd_upsert_topic(args: argparse.Namespace) -> int:
    state = load_json(args.state)
    if state is None:
        print(f"State file not found: {args.state}", file=sys.stderr)
        return 1
    topics: list[dict[str, Any]] = state.get("active_topics", [])
    existing = next((t for t in topics if t.get("topic_id") == args.topic_id), None)
    cur_iso = now_iso()
    cur_ms = now_ms()

    if existing is None:
        existing = {
            "topic_id": args.topic_id,
            "summary": args.summary,
            "status": args.status or "in_progress",
            "participant_ids": [],
            "participant_names": [],
            "keywords": [],
            "related_msg_ids": [],
            "notes": [],
            "created_at": cur_iso,
            "last_active_at": cur_iso,
            "last_active_ms": cur_ms,
        }
        topics.append(existing)
    else:
        if args.summary:
            existing["summary"] = args.summary
        if args.status:
            existing["status"] = args.status
        existing["last_active_at"] = cur_iso
        existing["last_active_ms"] = cur_ms

    if args.participant_id:
        existing["participant_ids"] = _append_unique_bounded(
            existing.get("participant_ids", []), args.participant_id, limit=50
        )
    if args.participant_name:
        existing["participant_names"] = _append_unique_bounded(
            existing.get("participant_names", []), args.participant_name, limit=50
        )
    if args.keyword:
        existing["keywords"] = _append_unique_bounded(
            existing.get("keywords", []), args.keyword, limit=50
        )
    if args.msg_id:
        existing["related_msg_ids"] = _append_unique_bounded(
            existing.get("related_msg_ids", []), args.msg_id, limit=100
        )
    if args.note:
        notes = list(existing.get("notes", []))
        notes.append(f"[{cur_iso}] {args.note}")
        existing["notes"] = notes[-20:]

    state["active_topics"] = topics[-50:]
    save_json_atomic(args.state, state)
    print(json.dumps({"ok": True, "topic": existing}, ensure_ascii=False))
    return 0


def _cmd_close_topic(args: argparse.Namespace) -> int:
    state = load_json(args.state)
    if state is None:
        print(f"State file not found: {args.state}", file=sys.stderr)
        return 1
    cur_iso = now_iso()
    cur_ms = now_ms()
    found = False
    for t in state.get("active_topics", []):
        if t.get("topic_id") == args.topic_id:
            t["status"] = "closed"
            t["last_active_at"] = cur_iso
            t["last_active_ms"] = cur_ms
            if args.note:
                notes = list(t.get("notes", []))
                notes.append(f"[{cur_iso}] {args.note}")
                t["notes"] = notes[-20:]
            found = True
            break
    if not found:
        print(f"Topic not found: {args.topic_id}", file=sys.stderr)
        return 1
    save_json_atomic(args.state, state)
    print(json.dumps({"ok": True, "closed_topic_id": args.topic_id}, ensure_ascii=False))
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    state = load_json(args.state)
    if state is None:
        print(f"State file not found: {args.state}", file=sys.stderr)
        return 1
    rt = load_json(runtime_path_for(args.state), default={})
    pid = rt.get("pid") if isinstance(rt, dict) else None
    topics = state.get("active_topics", [])
    open_topics = [t for t in topics if t.get("status") != "closed"]
    out = {
        "platform": state.get("platform"),
        "mode": state.get("mode"),
        "channel": state.get("channel"),
        "inbox_cursor": state.get("inbox_cursor", 0),
        "handled_count": len(state.get("handled_msg_ids", [])),
        "ai_sent_count": len(state.get("ai_sent_msg_ids", [])),
        "open_topics_count": len(open_topics),
        "open_topics": open_topics,
        "collector": {
            "status": (rt or {}).get("status", "not_started"),
            "pid": pid,
            "pid_alive": is_pid_alive(pid),
            "bus_pid": (rt or {}).get("bus_pid"),
            "subscribe_ids": (rt or {}).get("subscribe_ids", []),
            "events_written": (rt or {}).get("events_written", 0),
            "last_event_at": (rt or {}).get("last_event_at", ""),
            "self_poll_enabled": (rt or {}).get("self_poll_enabled", False),
            "self_poll_ready": (rt or {}).get("self_poll_ready", False),
            "self_events_written": (rt or {}).get("self_events_written", 0),
            "last_self_poll_error": (rt or {}).get("last_self_poll_error", ""),
        },
    }
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Manage im-copilot state and active topics.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Initialize copilot_state.json")
    p_init.add_argument("--state", required=True)
    p_init.add_argument("--platform", default="dingtalk")
    p_init.add_argument("--mode", default="group", choices=["group", "at_me"])
    p_init.add_argument("--channel-id", default="")
    p_init.add_argument("--channel-name", default="")
    p_init.add_argument("--profile", default="")
    p_init.add_argument("--events", default="message")
    p_init.add_argument("--owner-name", default="")
    p_init.add_argument("--owner-nickname", default="")
    p_init.add_argument("--owner-user-id", default="")
    p_init.add_argument("--owner-external-id", default="")
    p_init.add_argument("--at-pattern", action="append", default=[])
    p_init.add_argument("--work-dir", default="")
    p_init.add_argument("--version", default="V1.0")
    p_init.add_argument("--topic-ttl-minutes", type=int, default=120)
    p_init.add_argument("--follow-up-window-minutes", type=int, default=10)
    p_init.add_argument(
        "--self-trigger-enabled",
        dest="self_trigger_enabled",
        action="store_true",
        default=True,
    )
    p_init.add_argument(
        "--disable-self-trigger",
        dest="self_trigger_enabled",
        action="store_false",
    )
    p_init.add_argument("--self-poll-interval", type=float, default=8.0)
    p_init.add_argument("--self-trigger-prefix", action="append", default=None)
    p_init.set_defaults(func=_cmd_init)

    p_mark = sub.add_parser("mark-handled", help="Mark message IDs as handled")
    p_mark.add_argument("--state", required=True)
    p_mark.add_argument("--msg-id", action="append", required=True)
    p_mark.set_defaults(func=_cmd_mark_handled)

    p_ai = sub.add_parser("record-ai-msg", help="Record an AI-sent message ID")
    p_ai.add_argument("--state", required=True)
    p_ai.add_argument("--msg-id", action="append", required=True)
    p_ai.add_argument("--topic-id", default="")
    p_ai.set_defaults(func=_cmd_record_ai_msg)

    p_up = sub.add_parser("upsert-topic", help="Create or update an active topic")
    p_up.add_argument("--state", required=True)
    p_up.add_argument("--topic-id", required=True)
    p_up.add_argument("--summary", default="")
    p_up.add_argument("--status", choices=["in_progress", "waiting_feedback", "pending_decision", "closed"], default=None)
    p_up.add_argument("--participant-id", action="append", default=[])
    p_up.add_argument("--participant-name", action="append", default=[])
    p_up.add_argument("--keyword", action="append", default=[])
    p_up.add_argument("--msg-id", action="append", default=[])
    p_up.add_argument("--note", default="")
    p_up.set_defaults(func=_cmd_upsert_topic)

    p_close = sub.add_parser("close-topic", help="Close an active topic")
    p_close.add_argument("--state", required=True)
    p_close.add_argument("--topic-id", required=True)
    p_close.add_argument("--note", default="")
    p_close.set_defaults(func=_cmd_close_topic)

    p_st = sub.add_parser("status", help="Show copilot state and collector health")
    p_st.add_argument("--state", required=True)
    p_st.set_defaults(func=_cmd_status)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
