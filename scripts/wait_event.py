#!/usr/bin/env python3
"""Reactive inbox watcher with debounce and L1 relevance gating for im-copilot."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from state_ops import (
    inbox_path_for,
    is_pid_alive,
    load_json,
    now_iso,
    now_ms,
    runtime_path_for,
    save_json_atomic,
)


def _collector_is_healthy(runtime: dict[str, Any] | None) -> bool:
    if not isinstance(runtime, dict):
        return False
    if runtime.get("status") != "ready":
        return False
    return is_pid_alive(runtime.get("pid"))


def _collector_is_dead(runtime: dict[str, Any] | None) -> bool:
    if not isinstance(runtime, dict):
        return False
    status = runtime.get("status")
    if status in {"stopped", "exited"}:
        return True
    if status in {"starting", "ready"} and not is_pid_alive(runtime.get("pid")):
        return True
    return False


def _active_topics(state: dict[str, Any], cur_ms: int) -> list[dict[str, Any]]:
    ttl_ms = int(state.get("topic_ttl_minutes", 120)) * 60_000
    out: list[dict[str, Any]] = []
    for t in state.get("active_topics", []):
        if t.get("status") == "closed":
            continue
        last_ms = int(t.get("last_active_ms") or 0)
        if last_ms and (cur_ms - last_ms > ttl_ms):
            continue
        out.append(t)
    return out


def evaluate_self_triggers(
    ev: dict[str, Any],
    state: dict[str, Any],
    ai_sent_ids: set[str],
    topics: list[dict[str, Any]] | None = None,
) -> tuple[list[str], list[str]]:
    """Evaluate strict 3-rule triggers for owner self-sent messages."""
    if not state.get("self_trigger_enabled", True):
        return [], []
    reasons: list[str] = []
    matched_topics: list[str] = []
    if ev.get("is_at_me") or ev.get("event_kind") == "at_me":
        reasons.append("self_at_me")
    text_stripped_lower = str(ev.get("text") or "").lstrip().lower()
    prefixes = state.get("self_trigger_prefixes", ["/ai", "@ai", "@助手"])
    if any(
        text_stripped_lower.startswith(str(p).strip().lower())
        for p in prefixes
        if str(p).strip()
    ):
        reasons.append("self_trigger_prefix")
    quoted = ev.get("quoted_message")
    if isinstance(quoted, dict):
        q_mid = str(quoted.get("message_id") or "")
        q_text = str(quoted.get("text") or "").lstrip()
        if (q_mid and q_mid in ai_sent_ids) or q_text.startswith("【AI助手回复，非本人】"):
            reasons.append("self_quoted_ai")
            for t in topics or []:
                tid = str(t.get("topic_id") or "")
                if q_mid and tid and q_mid in set(t.get("related_msg_ids", [])):
                    if tid not in matched_topics:
                        matched_topics.append(tid)
    return reasons, matched_topics


def _evaluate_l1(
    ev: dict[str, Any],
    state: dict[str, Any],
    topics: list[dict[str, Any]],
    cur_ms: int,
    wake_all: bool,
) -> tuple[list[str], list[str]]:
    ai_sent_ids = set(state.get("ai_sent_msg_ids", []))

    # Strict isolation for owner self-sent messages: only wake on explicit 3 rules.
    if ev.get("is_self"):
        return evaluate_self_triggers(ev, state, ai_sent_ids, topics)

    reasons: list[str] = []
    matched_topics: list[str] = []

    def add_reason(r: str, tid: str = "") -> None:
        if r not in reasons:
            reasons.append(r)
        if tid and tid not in matched_topics:
            matched_topics.append(tid)

    quoted = ev.get("quoted_message")

    if ev.get("is_at_me") or ev.get("event_kind") == "at_me":
        add_reason("at_me")

    owner_ext_id = str((state.get("owner") or {}).get("external_id") or "")
    if isinstance(quoted, dict):
        q_mid = str(quoted.get("message_id") or "")
        q_sid = str(quoted.get("sender_id") or "")
        if (owner_ext_id and q_sid == owner_ext_id) or (q_mid and q_mid in ai_sent_ids):
            add_reason("quoted_owner_or_ai")
        for t in topics:
            if q_mid and q_mid in set(t.get("related_msg_ids", [])):
                add_reason("quoted_owner_or_ai", str(t.get("topic_id") or ""))

    followup_ms = int(state.get("follow_up_window_minutes", 10)) * 60_000
    sender_id = str(ev.get("sender_id") or "")
    text_lower = str(ev.get("text") or "").lower()

    for t in topics:
        tid = str(t.get("topic_id") or "")
        last_ms = int(t.get("last_active_ms") or 0)
        if sender_id and sender_id in set(t.get("participant_ids", [])):
            if not last_ms or (cur_ms - last_ms <= followup_ms):
                add_reason("topic_participant_followup", tid)
        for kw in t.get("keywords", []):
            kw_s = str(kw).strip().lower()
            if len(kw_s) >= 2 and kw_s in text_lower:
                add_reason("topic_keyword_hit", tid)
        if t.get("status") in {"in_progress", "waiting_feedback", "pending_decision"}:
            if not last_ms or (cur_ms - last_ms <= 30 * 60_000):
                add_reason("active_topic_context_check", tid)

    for fname in state.get("latest_files", []):
        base = os.path.basename(str(fname)).strip().lower()
        stem = os.path.splitext(base)[0]
        if (len(base) >= 2 and base in text_lower) or (len(stem) >= 2 and stem in text_lower):
            add_reason("topic_keyword_hit")

    if wake_all:
        add_reason("wake_all")

    return reasons, matched_topics


def _compact_recent(ev: dict[str, Any]) -> dict[str, Any]:
    quoted = ev.get("quoted_message")
    return {
        "message_id": ev.get("message_id", ""),
        "sender_id": ev.get("sender_id", ""),
        "sender_name": ev.get("sender_name", ""),
        "text": ev.get("text", ""),
        "create_time": ev.get("create_time", ""),
        "is_at_me": bool(ev.get("is_at_me")),
        "has_media": bool(ev.get("has_media")),
        "quoted_msg_id": quoted.get("message_id", "") if isinstance(quoted, dict) else "",
    }


def _read_new_lines(inbox_path: str, cursor: int) -> tuple[list[dict[str, Any]], int]:
    if not os.path.exists(inbox_path):
        return [], cursor
    with open(inbox_path, "r", encoding="utf-8") as f:
        lines = f.readlines()
    total = len(lines)
    if cursor >= total:
        return [], total
    events: list[dict[str, Any]] = []
    for raw in lines[cursor:]:
        s = raw.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                events.append(obj)
        except json.JSONDecodeError:
            continue
    return events, total


def _mark_ignored(state: dict[str, Any], ignored_ids: list[str]) -> None:
    if not ignored_ids:
        return
    handled = list(state.get("handled_msg_ids", []))
    seen_h = set(handled)
    for mid in ignored_ids:
        if mid not in seen_h:
            seen_h.add(mid)
            handled.append(mid)
    state["handled_msg_ids"] = handled[-500:]


def _append_recent_and_dedup(
    events: list[dict[str, Any]],
    state: dict[str, Any],
) -> list[dict[str, Any]]:
    handled = set(state.get("handled_msg_ids", []))
    ai_sent = set(state.get("ai_sent_msg_ids", []))
    recent = list(state.get("recent_messages", []))
    recent_ids = {r.get("message_id") for r in recent if r.get("message_id")}
    fresh: list[dict[str, Any]] = []

    for ev in events:
        mid = str(ev.get("message_id") or "")
        if mid and (mid in handled or mid in ai_sent):
            continue
        if ev.get("is_ai_sent"):
            continue
        fresh.append(ev)
        if not mid or mid not in recent_ids:
            recent.append(_compact_recent(ev))
            if mid:
                recent_ids.add(mid)

    state["recent_messages"] = recent[-25:]
    return fresh


def main() -> int:
    parser = argparse.ArgumentParser(description="Wait for relevant IM events from collector inbox.")
    parser.add_argument("--state", required=True, help="Path to copilot_state.json")
    parser.add_argument("--debounce", type=float, default=1.8, help="Debounce window in seconds")
    parser.add_argument("--poll-interval", type=float, default=0.5, help="Inbox polling interval in seconds")
    parser.add_argument("--ready-timeout", type=float, default=15.0, help="Wait timeout for collector ready")
    parser.add_argument("--timeout", type=float, default=0.0, help="Overall wait timeout (0 = infinite)")
    parser.add_argument("--wake-all", action="store_true", help="Wake on every incoming message")
    args = parser.parse_args()

    runtime_path = runtime_path_for(args.state)
    inbox_path = inbox_path_for(args.state)

    # Phase 1: wait for collector ready
    start_t = time.monotonic()
    while True:
        rt = load_json(runtime_path)
        if _collector_is_healthy(rt):
            break
        if _collector_is_dead(rt):
            print(json.dumps({"status": "COLLECTOR_DOWN", "now": now_iso(), "runtime": rt}, ensure_ascii=False))
            return 2
        if time.monotonic() - start_t >= args.ready_timeout:
            print(json.dumps({"status": "COLLECTOR_DOWN", "now": now_iso(), "reason": "ready_timeout", "runtime": rt}, ensure_ascii=False))
            return 2
        time.sleep(0.25)

    # Phase 2: watch inbox
    wait_start = time.monotonic()
    last_health_check = time.monotonic()

    while True:
        now_mono = time.monotonic()
        if now_mono - last_health_check >= 2.0:
            last_health_check = now_mono
            rt = load_json(runtime_path)
            if not _collector_is_healthy(rt):
                print(json.dumps({"status": "COLLECTOR_DOWN", "now": now_iso(), "runtime": rt}, ensure_ascii=False))
                return 2

        state = load_json(args.state)
        if state is None:
            print(f"State file disappeared: {args.state}", file=sys.stderr)
            return 1

        cursor = int(state.get("inbox_cursor", 0))
        raw_events, new_cursor = _read_new_lines(inbox_path, cursor)

        if raw_events or new_cursor != cursor:
            fresh = _append_recent_and_dedup(raw_events, state)
            cur_ms = now_ms()
            topics = _active_topics(state, cur_ms)

            wake_events: list[dict[str, Any]] = []
            non_wake_fresh: list[dict[str, Any]] = []
            for ev in fresh:
                reasons, matched_tids = _evaluate_l1(ev, state, topics, cur_ms, args.wake_all)
                if reasons:
                    ev_out = dict(ev)
                    ev_out["trigger_reasons"] = reasons
                    ev_out["matched_topic_ids"] = matched_tids
                    wake_events.append(ev_out)
                else:
                    non_wake_fresh.append(ev)

            if wake_events:
                # Debounce to merge rapid multi-message bursts before waking agent
                if args.debounce > 0:
                    time.sleep(args.debounce)
                    more_events, new_cursor = _read_new_lines(inbox_path, new_cursor)
                    if more_events:
                        more_fresh = _append_recent_and_dedup(more_events, state)
                        cur_ms = now_ms()
                        topics = _active_topics(state, cur_ms)
                        for ev in more_fresh:
                            reasons, matched_tids = _evaluate_l1(ev, state, topics, cur_ms, args.wake_all)
                            if reasons:
                                ev_out = dict(ev)
                                ev_out["trigger_reasons"] = reasons
                                ev_out["matched_topic_ids"] = matched_tids
                                wake_events.append(ev_out)
                            else:
                                non_wake_fresh.append(ev)

                # Promote same-sender follow-up messages (e.g. text + screenshot burst) in the same batch
                batch_senders = {
                    str(w.get("sender_id") or "")
                    for w in wake_events
                    if w.get("sender_id") and any(
                        r in {
                            "at_me",
                            "quoted_owner_or_ai",
                            "topic_participant_followup",
                            "self_at_me",
                            "self_trigger_prefix",
                            "self_quoted_ai",
                        }
                        for r in w.get("trigger_reasons", [])
                    )
                }
                ignored_ids: list[str] = []
                for ev in non_wake_fresh:
                    sid = str(ev.get("sender_id") or "")
                    if sid and sid in batch_senders:
                        ev_out = dict(ev)
                        ev_out["trigger_reasons"] = ["batch_sender_followup"]
                        ev_out["matched_topic_ids"] = []
                        wake_events.append(ev_out)
                    elif ev.get("message_id"):
                        ignored_ids.append(str(ev["message_id"]))

                # Keep chronological order by inbox appearance
                order_map = {str(r.get("message_id") or ""): i for i, r in enumerate(state.get("recent_messages", []))}
                wake_events.sort(key=lambda x: order_map.get(str(x.get("message_id") or ""), 999999))

                _mark_ignored(state, ignored_ids)

                state["inbox_cursor"] = new_cursor
                state["last_checked_time"] = now_iso()
                save_json_atomic(args.state, state)

                payload = {
                    "status": "EVENTS",
                    "now": now_iso(),
                    "wake_count": len(wake_events),
                    "events": wake_events,
                    "active_topics": topics,
                    "recent_messages": state.get("recent_messages", []),
                }
                print(json.dumps(payload, ensure_ascii=False))
                return 0
            else:
                ignored_ids = [str(ev["message_id"]) for ev in non_wake_fresh if ev.get("message_id")]
                _mark_ignored(state, ignored_ids)
                state["inbox_cursor"] = new_cursor
                state["last_checked_time"] = now_iso()
                save_json_atomic(args.state, state)

        if args.timeout > 0 and (time.monotonic() - wait_start >= args.timeout):
            print(json.dumps({"status": "TIMEOUT", "now": now_iso()}, ensure_ascii=False))
            return 0

        time.sleep(args.poll_interval)


if __name__ == "__main__":
    sys.exit(main())
