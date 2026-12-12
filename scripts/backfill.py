#!/usr/bin/env python3
"""Historical message backfill and disconnect recovery for im-copilot."""

from __future__ import annotations

import argparse
import json
import os
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from adapters import get_adapter
from state_ops import load_json, now_iso, save_json_atomic
from wait_event import evaluate_self_triggers


def main() -> int:
    parser = argparse.ArgumentParser(description="Backfill missed IM messages via platform query API.")
    parser.add_argument("--state", required=True, help="Path to copilot_state.json")
    parser.add_argument("--limit", type=int, default=25, help="Max recent messages to fetch")
    parser.add_argument(
        "--update-checked",
        action="store_true",
        help="Update last_checked_time in copilot_state.json",
    )
    args = parser.parse_args()

    state = load_json(args.state)
    if state is None:
        print(f"State file not found: {args.state}", file=sys.stderr)
        return 1

    adapter = get_adapter(state.get("platform", ""))
    events = adapter.poll_recent_messages(state, limit=args.limit)

    handled = set(state.get("handled_msg_ids", []))
    ai_sent = set(state.get("ai_sent_msg_ids", []))
    last_handled = state.get("last_handled_time", "")

    new_events = []
    for ev in events:
        mid = ev.get("message_id") or ""
        if mid and (mid in handled or mid in ai_sent):
            continue
        if ev.get("is_ai_sent"):
            continue
        if ev.get("is_self"):
            self_reasons, _ = evaluate_self_triggers(ev, state, ai_sent)
            if not self_reasons:
                continue
        ctime = ev.get("create_time") or ""
        if last_handled and ctime and ctime <= last_handled:
            continue
        new_events.append(ev)

    if args.update_checked:
        state["last_checked_time"] = now_iso()
        save_json_atomic(args.state, state)

    out = {
        "status": "BACKFILL",
        "now": now_iso(),
        "total_fetched": len(events),
        "new_count": len(new_events),
        "events": new_events,
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
