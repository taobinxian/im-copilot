#!/usr/bin/env python3
"""Adapter registry for im-copilot."""

from __future__ import annotations

from .base import IMAdapter
from .dingtalk import DingTalkAdapter

_ADAPTERS: dict[str, type[IMAdapter]] = {
    "dingtalk": DingTalkAdapter,
}


def get_adapter(platform: str) -> IMAdapter:
    """Return an instantiated IMAdapter for the requested platform."""
    key = (platform or "").strip().lower()
    cls = _ADAPTERS.get(key)
    if cls is None:
        supported = ", ".join(sorted(_ADAPTERS))
        raise ValueError(
            f"Unsupported IM platform {platform!r}. Supported: [{supported}]. "
            "To add Feishu/WeCom or another IM platform, see references/platform-extension.md."
        )
    return cls()
