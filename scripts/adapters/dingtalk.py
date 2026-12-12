#!/usr/bin/env python3
"""DingTalk (dws CLI) adapter for im-copilot."""

from __future__ import annotations

import json
import re
import subprocess
from typing import Any

from .base import IMAdapter, make_normalized_event

PROXY_CLEAR_PREFIX = [
    "env",
    "-u", "http_proxy",
    "-u", "https_proxy",
    "-u", "all_proxy",
    "-u", "HTTP_PROXY",
    "-u", "HTTPS_PROXY",
    "-u", "ALL_PROXY",
    "dws",
]

MEDIA_TEXT_MARKERS = (
    "[图片]",
    "[文件]",
    "[语音]",
    "[视频]",
    "mediaId",
    "downloadCode",
)

_SUB_RE = re.compile(r"\[event\]\s+subscription\s+event_key=(\S+)\s+subscribe_id=(\S+)")
_READY_SINGLE_RE = re.compile(r"\[event\]\s+ready\s+event_key=(\S+)\s+bus_pid=(\d+)\s+subscribe_id=(\S+)")
_READY_MULTI_RE = re.compile(r"\[event\]\s+ready\s+event_count=(\d+)\s+bus_pid=(\d+)")


def _dws_cmd(state: dict[str, Any], *args: str) -> list[str]:
    cmd = list(PROXY_CLEAR_PREFIX)
    profile = (state.get("platform_config") or {}).get("profile")
    if profile:
        cmd.extend(["--profile", str(profile)])
    cmd.extend(args)
    return cmd


def _detect_media(text: str, raw: dict[str, Any]) -> bool:
    if raw.get("resourceRefs"):
        return True
    msg_type = str(raw.get("msgType") or raw.get("messageType") or "").lower()
    if msg_type in {"image", "picture", "file", "audio", "voice", "video"}:
        return True
    return any(marker in text for marker in MEDIA_TEXT_MARKERS)


def _normalize_quoted(q: Any) -> dict[str, Any] | None:
    if not isinstance(q, dict) or not q:
        return None
    return {
        "message_id": str(q.get("message_id") or q.get("messageId") or q.get("openMessageId") or ""),
        "sender_id": str(
            q.get("sender_open_dingtalk_id")
            or q.get("senderOpenDingTalkId")
            or q.get("senderId")
            or ""
        ),
        "sender_name": str(q.get("sender") or q.get("senderName") or ""),
        "text": str(q.get("content") or q.get("text") or ""),
        "create_time": str(q.get("create_time") or q.get("createTime") or ""),
    }


def _normalize_forwards(items: Any) -> list[dict[str, Any]]:
    if not isinstance(items, list):
        return []
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        out.append({
            "message_id": str(item.get("message_id") or item.get("messageId") or ""),
            "sender_id": str(
                item.get("sender_open_dingtalk_id")
                or item.get("senderOpenDingTalkId")
                or item.get("senderId")
                or ""
            ),
            "sender_name": str(item.get("sender") or item.get("senderName") or ""),
            "text": str(item.get("content") or item.get("text") or ""),
            "create_time": str(item.get("create_time") or item.get("createTime") or ""),
        })
    return out


def _is_at_me(text: str, state: dict[str, Any], force_at: bool = False) -> bool:
    if force_at:
        return True
    owner = state.get("owner") or {}
    ext_id = str(owner.get("external_id") or "")
    if ext_id and f"<@{ext_id}>" in text:
        return True
    for pat in owner.get("at_patterns") or []:
        if pat and pat in text:
            return True
    return False


class DingTalkAdapter(IMAdapter):
    """DingTalk personal-stream + chat adapter powered by `dws`."""

    platform_name = "dingtalk"
    supports_self_events = False

    def build_listen_cmd(self, state: dict[str, Any], dry_run: bool = False) -> list[str]:
        mode = state.get("mode", "group")
        channel = state.get("channel") or {}
        channel_id = str(channel.get("id") or "")
        cfg = state.get("platform_config") or {}

        # Note: `dws event +listen-im` internally enables flatten=true and does NOT accept --flatten.
        if mode == "group":
            if not channel_id:
                raise ValueError("DingTalk group mode requires channel.id (openConversationId).")
            events = cfg.get("events") or ["message"]
            events_arg = ",".join(str(e) for e in events) if isinstance(events, list) else str(events)
            args = [
                "event", "+listen-im",
                "--kind", "group",
                "--chat-id", channel_id,
                "--events", events_arg,
                "-f", "ndjson",
            ]
        elif mode == "at_me":
            args = [
                "event", "+listen-im",
                "--kind", "at-me",
                "-f", "ndjson",
            ]
        else:
            raise ValueError(f"Unsupported DingTalk listen mode: {mode!r} (expected 'group' or 'at_me').")

        if dry_run:
            args.append("--dry-run")
        return _dws_cmd(state, *args)

    def parse_stderr_line(self, line: str) -> dict[str, Any] | None:
        text = line.strip()
        if not text:
            return None
        m = _READY_SINGLE_RE.search(text)
        if m:
            return {
                "type": "ready",
                "event_key": m.group(1),
                "bus_pid": int(m.group(2)),
                "subscribe_id": m.group(3),
            }
        m = _READY_MULTI_RE.search(text)
        if m:
            return {
                "type": "ready",
                "event_count": int(m.group(1)),
                "bus_pid": int(m.group(2)),
            }
        m = _SUB_RE.search(text)
        if m:
            return {
                "type": "subscription",
                "event_key": m.group(1),
                "subscribe_id": m.group(2),
            }
        return None

    def parse_event_line(self, line: str, state: dict[str, Any]) -> dict[str, Any] | None:
        raw_line = line.strip()
        if not raw_line or not raw_line.startswith("{"):
            return None
        try:
            raw = json.loads(raw_line)
        except json.JSONDecodeError:
            return None
        if not isinstance(raw, dict):
            return None

        ev_type = str(raw.get("type") or "")
        if ev_type == "user_im_message_receive_at":
            event_kind = "at_me"
            force_at = True
        elif ev_type == "user_im_message_receive_group":
            event_kind = "group_message"
            force_at = False
        elif ev_type == "user_im_message_receive_o2o" or ev_type == "user_im_message_receive_o2o_all":
            event_kind = "direct_message"
            force_at = False
        elif ev_type.startswith("user_im_message_recall_"):
            event_kind = "recall"
            force_at = False
        elif ev_type.startswith("user_im_message_reaction_"):
            event_kind = "reaction"
            force_at = False
        else:
            event_kind = "unknown"
            force_at = False

        text = str(raw.get("content") or "")
        sender_id = str(raw.get("sender_open_dingtalk_id") or "")
        owner = state.get("owner") or {}
        owner_ids = {str(owner.get("external_id") or ""), str(owner.get("user_id") or "")} - {""}
        is_self = bool(sender_id and sender_id in owner_ids)
        is_ai_sent = (
            raw.get("messageAiSendFlag") == "DWS"
            or text.lstrip().startswith("【AI助手回复，非本人】")
        )
        channel = state.get("channel") or {}
        conv_id = str(raw.get("conversation_id") or channel.get("id") or "")
        channel_name = str(channel.get("name") or "") if conv_id == channel.get("id") else ""

        ts = raw.get("event_time") or raw.get("timestamp") or 0
        try:
            ts_int = int(ts)
        except (TypeError, ValueError):
            ts_int = 0

        return make_normalized_event(
            platform=self.platform_name,
            event_id=str(raw.get("event_id") or raw.get("message_id") or ""),
            event_kind=event_kind,
            channel_id=conv_id,
            channel_name=channel_name,
            message_id=str(raw.get("message_id") or ""),
            sender_id=sender_id,
            sender_name=str(raw.get("sender") or ""),
            text=text,
            create_time=str(raw.get("create_time") or ""),
            timestamp_ms=ts_int,
            is_at_me=_is_at_me(text, state, force_at=force_at),
            is_self=is_self,
            is_ai_sent=is_ai_sent,
            quoted_message=_normalize_quoted(raw.get("quoted_message")),
            forward_messages=_normalize_forwards(raw.get("forward_messages")),
            has_media=_detect_media(text, raw),
            raw=raw,
        )

    def poll_recent_messages(self, state: dict[str, Any], limit: int = 25) -> list[dict[str, Any]]:
        mode = state.get("mode", "group")
        channel = state.get("channel") or {}
        channel_id = str(channel.get("id") or "")
        channel_name = str(channel.get("name") or "")
        owner_ext_id = str((state.get("owner") or {}).get("external_id") or "")

        if channel_id:
            cmd = _dws_cmd(
                state,
                "chat", "+chat-messages",
                "--group", channel_id,
                "--limit", str(limit),
                "--no-reactions",
                "--format", "json",
            )
        elif mode == "at_me":
            cmd = _dws_cmd(
                state,
                "chat", "+at-me",
                "--page-all",
                "--no-reactions",
                "--format", "json",
            )
        else:
            raise ValueError("DingTalk backfill requires channel.id or mode='at_me'.")

        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"dws poll failed ({res.returncode}): {res.stderr.strip()} {res.stdout.strip()}")

        data = json.loads(res.stdout)
        msgs = data.get("messages")
        if msgs is None and isinstance(data.get("result"), dict):
            msgs = data["result"].get("messages")
        if not isinstance(msgs, list):
            return []
        return self.normalize_polled_messages(msgs, state)

    def normalize_polled_messages(self, msgs: list[Any], state: dict[str, Any]) -> list[dict[str, Any]]:
        mode = state.get("mode", "group")
        channel = state.get("channel") or {}
        channel_id = str(channel.get("id") or "")
        channel_name = str(channel.get("name") or "")
        owner = state.get("owner") or {}
        owner_ids = {str(owner.get("external_id") or ""), str(owner.get("user_id") or "")} - {""}

        events: list[dict[str, Any]] = []
        for m in msgs:
            if not isinstance(m, dict):
                continue
            mid = str(m.get("messageId") or m.get("openMessageId") or m.get("message_id") or "")
            sid = str(m.get("senderId") or m.get("senderOpenDingTalkId") or m.get("sender_open_dingtalk_id") or "")
            sname = str(m.get("senderName") or m.get("senderNick") or m.get("sender") or "")
            text = str(m.get("text") or m.get("content") or "")
            ctime = str(m.get("createTime") or m.get("create_time") or "")
            conv_id = str(m.get("openConversationId") or m.get("conversationId") or m.get("conversation_id") or channel_id)
            is_self = bool(sid and sid in owner_ids)
            is_ai_sent = (
                m.get("messageAiSendFlag") == "DWS"
                or text.lstrip().startswith("【AI助手回复，非本人】")
            )
            force_at = mode == "at_me" and not channel_id
            events.append(
                make_normalized_event(
                    platform=self.platform_name,
                    event_id=mid,
                    event_kind="at_me" if force_at else "group_message",
                    channel_id=conv_id,
                    channel_name=channel_name if conv_id == channel_id else "",
                    message_id=mid,
                    sender_id=sid,
                    sender_name=sname,
                    text=text,
                    create_time=ctime,
                    timestamp_ms=0,
                    is_at_me=_is_at_me(text, state, force_at=force_at),
                    is_self=is_self,
                    is_ai_sent=is_ai_sent,
                    quoted_message=_normalize_quoted(m.get("quotedMessage") or m.get("quoted_message")),
                    forward_messages=_normalize_forwards(m.get("forwardMessages") or m.get("forward_messages")),
                    has_media=_detect_media(text, m),
                    raw=m,
                )
            )
        return events
