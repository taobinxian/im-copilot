#!/usr/bin/env python3
"""Persistent event stream collector daemon for im-copilot."""

from __future__ import annotations

import argparse
from collections import deque
import json
import os
import signal
import subprocess
import sys
import threading
import time
from typing import Any

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from adapters import get_adapter
from state_ops import (
    inbox_path_for,
    is_pid_alive,
    load_json,
    now_iso,
    runtime_path_for,
    save_json_atomic,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run persistent IM event collector daemon.")
    parser.add_argument("--state", required=True, help="Path to copilot_state.json")
    parser.add_argument(
        "--mock-cmd",
        default="",
        help="Optional JSON array command overriding adapter listener (for automated offline tests only).",
    )
    parser.add_argument(
        "--mock-self-poll-file",
        default="",
        help="Optional JSONL file simulating polled messages for offline self-command tests.",
    )
    args = parser.parse_args()

    state = load_json(args.state)
    if state is None:
        print(f"State file not found: {args.state}", file=sys.stderr)
        return 1

    runtime_path = runtime_path_for(args.state)
    inbox_path = inbox_path_for(args.state)

    existing_rt = load_json(runtime_path, default={})
    if isinstance(existing_rt, dict) and existing_rt.get("status") in {"starting", "ready"}:
        old_pid = existing_rt.get("pid")
        if old_pid and old_pid != os.getpid() and is_pid_alive(old_pid):
            print(f"Collector already running with PID {old_pid}.", file=sys.stderr)
            return 1

    adapter = get_adapter(state.get("platform", ""))
    if args.mock_cmd:
        cmd = json.loads(args.mock_cmd)
    else:
        cmd = adapter.build_listen_cmd(state, dry_run=False)

    os.makedirs(os.path.dirname(inbox_path), exist_ok=True)
    # Ensure inbox file exists right away.
    with open(inbox_path, "a", encoding="utf-8"):
        pass

    lock = threading.Lock()
    stderr_ring: deque[str] = deque(maxlen=30)
    seen_keys: deque[str] = deque(maxlen=4000)
    seen_set: set[str] = set()
    for existing_id in (state.get("handled_msg_ids") or []) + (state.get("ai_sent_msg_ids") or []):
        if existing_id and existing_id not in seen_set:
            seen_keys.append(existing_id)
            seen_set.add(existing_id)
    shutting_down = threading.Event()

    self_poll_interval = float(state.get("self_poll_interval_sec", 8.0))
    enable_self_poll = bool(
        state.get("self_trigger_enabled", True)
        and self_poll_interval > 0
        and (not getattr(adapter, "supports_self_events", True) or bool(args.mock_self_poll_file))
        and (
            (state.get("mode") == "group" and bool((state.get("channel") or {}).get("id")))
            or bool(args.mock_self_poll_file)
        )
    )

    runtime: dict[str, Any] = {
        "pid": os.getpid(),
        "platform": state.get("platform"),
        "mode": state.get("mode"),
        "channel_id": (state.get("channel") or {}).get("id", ""),
        "status": "starting",
        "started_at": now_iso(),
        "ready_at": "",
        "stopped_at": "",
        "bus_pid": None,
        "subscribe_ids": [],
        "events_written": 0,
        "last_event_at": "",
        "self_poll_enabled": enable_self_poll,
        "self_poll_interval_sec": self_poll_interval,
        "self_poll_ready": False,
        "self_events_written": 0,
        "last_self_poll_error": "",
        "exit_code": None,
        "last_stderr": [],
    }
    save_json_atomic(runtime_path, runtime)

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )

    def flush_runtime() -> None:
        runtime["last_stderr"] = list(stderr_ring)
        save_json_atomic(runtime_path, runtime)

    def handle_signal(signum: int, _frame: Any) -> None:
        shutting_down.set()
        if proc.poll() is None:
            try:
                proc.send_signal(signal.SIGTERM)
            except OSError:
                pass

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    def read_stderr() -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            stripped = line.rstrip("\r\n")
            if not stripped:
                continue
            with lock:
                stderr_ring.append(stripped)
                parsed = adapter.parse_stderr_line(stripped)
                if parsed:
                    if parsed.get("subscribe_id"):
                        subs = runtime["subscribe_ids"]
                        if parsed["subscribe_id"] not in subs:
                            subs.append(parsed["subscribe_id"])
                    if parsed.get("bus_pid"):
                        runtime["bus_pid"] = parsed["bus_pid"]
                    if parsed.get("type") == "ready":
                        runtime["status"] = "ready"
                        runtime["ready_at"] = now_iso()
                flush_runtime()

    def _remember_key_locked(key: str) -> bool:
        """Return True if key is new and recorded; False if already seen."""
        if not key:
            return True
        if key in seen_set:
            return False
        if len(seen_keys) == seen_keys.maxlen:
            oldest = seen_keys.popleft()
            seen_set.discard(oldest)
        seen_keys.append(key)
        seen_set.add(key)
        return True

    def _emit_event(ev: dict[str, Any], is_self_poll: bool = False) -> None:
        ev_id = str(ev.get("event_id") or "")
        msg_id = str(ev.get("message_id") or "")
        with lock:
            if (msg_id and msg_id in seen_set) or (ev_id and ev_id in seen_set):
                return
            if msg_id:
                _remember_key_locked(msg_id)
            if ev_id and ev_id != msg_id:
                _remember_key_locked(ev_id)
            with open(inbox_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")
                f.flush()
            runtime["events_written"] += 1
            if is_self_poll:
                runtime["self_events_written"] += 1
            runtime["last_event_at"] = now_iso()
            flush_runtime()

    def read_stdout() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            ev = adapter.parse_event_line(line, state)
            if ev is None:
                continue
            if ev.get("is_ai_sent"):
                continue
            _emit_event(ev, is_self_poll=False)

    def _fetch_poll_batch() -> list[dict[str, Any]]:
        if args.mock_self_poll_file:
            if not os.path.exists(args.mock_self_poll_file):
                return []
            raw_msgs: list[dict[str, Any]] = []
            with open(args.mock_self_poll_file, "r", encoding="utf-8") as f:
                for raw_line in f:
                    s = raw_line.strip()
                    if not s:
                        continue
                    obj = json.loads(s)
                    if isinstance(obj, dict):
                        raw_msgs.append(obj)
            raw_msgs = raw_msgs[-8:]
            if hasattr(adapter, "normalize_polled_messages"):
                return adapter.normalize_polled_messages(raw_msgs, state)
            return raw_msgs
        return adapter.poll_recent_messages(state, limit=8)

    def self_poll_loop() -> None:
        baseline_done = False
        while not shutting_down.is_set():
            try:
                batch = _fetch_poll_batch()
                if not baseline_done:
                    with lock:
                        for ev in batch:
                            mid = str(ev.get("message_id") or "")
                            eid = str(ev.get("event_id") or "")
                            if mid:
                                _remember_key_locked(mid)
                            if eid and eid != mid:
                                _remember_key_locked(eid)
                        runtime["self_poll_ready"] = True
                        runtime["last_self_poll_error"] = ""
                        flush_runtime()
                    baseline_done = True
                else:
                    with lock:
                        if runtime.get("last_self_poll_error"):
                            runtime["last_self_poll_error"] = ""
                            flush_runtime()
                    for ev in batch:
                        if not ev.get("is_self") or ev.get("is_ai_sent"):
                            continue
                        ev["source"] = "self_poll"
                        _emit_event(ev, is_self_poll=True)
            except Exception as exc:
                with lock:
                    runtime["last_self_poll_error"] = str(exc)
                    flush_runtime()
            if shutting_down.wait(timeout=self_poll_interval):
                break

    t_err = threading.Thread(target=read_stderr, daemon=True)
    t_out = threading.Thread(target=read_stdout, daemon=True)
    t_err.start()
    t_out.start()
    t_self: threading.Thread | None = None
    if enable_self_poll:
        t_self = threading.Thread(target=self_poll_loop, daemon=True)
        t_self.start()

    while proc.poll() is None:
        if shutting_down.is_set():
            try:
                proc.wait(timeout=8.0)
            except subprocess.TimeoutExpired:
                with lock:
                    stderr_ring.append("[collector] WARN: child did not exit within 8s after SIGTERM; forcing kill.")
                    flush_runtime()
                proc.kill()
                proc.wait(timeout=2.0)
            break
        time.sleep(0.2)

    t_err.join(timeout=2.0)
    t_out.join(timeout=2.0)
    if t_self is not None:
        t_self.join(timeout=2.0)
    rc = proc.returncode if proc.returncode is not None else 0

    with lock:
        runtime["exit_code"] = rc
        if shutting_down.is_set():
            runtime["status"] = "stopped"
            runtime["stopped_at"] = now_iso()
        else:
            runtime["status"] = "exited"
            runtime["stopped_at"] = now_iso()
        flush_runtime()

    return 0 if shutting_down.is_set() else rc


if __name__ == "__main__":
    sys.exit(main())
