#!/usr/bin/env python3
"""Base abstractions and normalized event schema for im-copilot adapters."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any


def make_normalized_event(
    *,
    platform: str,
    event_id: str,
    event_kind: str,
    channel_id: str = "",
    channel_name: str = "",
    message_id: str = "",
    sender_id: str = "",
    sender_name: str = "",
    text: str = "",
    create_time: str = "",
    timestamp_ms: int = 0,
    is_at_me: bool = False,
    is_self: bool = False,
    is_ai_sent: bool = False,
    quoted_message: dict[str, Any] | None = None,
    forward_messages: list[dict[str, Any]] | None = None,
    has_media: bool = False,
    raw: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a canonical NormalizedEvent dictionary."""
    return {
        "platform": platform,
        "event_id": event_id,
        "event_kind": event_kind,
        "channel_id": channel_id,
        "channel_name": channel_name,
        "message_id": message_id,
        "sender_id": sender_id,
        "sender_name": sender_name,
        "text": text,
        "create_time": create_time,
        "timestamp_ms": timestamp_ms,
        "is_at_me": is_at_me,
        "is_self": is_self,
        "is_ai_sent": is_ai_sent,
        "quoted_message": quoted_message,
        "forward_messages": forward_messages or [],
        "has_media": has_media,
        "raw": raw or {},
    }


class IMAdapter(ABC):
    """Abstract interface for real-time IM platform adapters."""

    platform_name: str = ""
    supports_self_events: bool = True

    @abstractmethod
    def build_listen_cmd(self, state: dict[str, Any], dry_run: bool = False) -> list[str]:
        """Return argv for the long-running event listener subprocess."""

    @abstractmethod
    def parse_stderr_line(self, line: str) -> dict[str, Any] | None:
        """Parse a listener stderr line into a structured status event, if applicable."""

    @abstractmethod
    def parse_event_line(self, line: str, state: dict[str, Any]) -> dict[str, Any] | None:
        """Parse one stdout event line into a NormalizedEvent dict, or None to ignore."""

    @abstractmethod
    def poll_recent_messages(self, state: dict[str, Any], limit: int = 25) -> list[dict[str, Any]]:
        """Fetch recent historical messages for cold-start backfill or disconnect recovery."""
