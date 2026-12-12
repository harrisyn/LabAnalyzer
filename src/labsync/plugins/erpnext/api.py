"""Small helpers for the ERPNext Healthcare plugin that need neither aiohttp nor tkinter."""

from __future__ import annotations

import html
import json
import os
import re
from typing import Any

NAME = "ERPNext Healthcare"

_tags = re.compile(r"<[^>]+>")
_not_alnum = re.compile(r"[^0-9a-z]+")


def check_url(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if url.endswith("/api"):
        url = url[:-4]
    if not url:
        raise ValueError("enter the ERPNext site address")
    if not url.startswith("https://") and not (url.startswith("http://") and os.environ.get("LABSYNC_ALLOW_HTTP")):
        raise ValueError("the ERPNext address must start with https://")
    if len(url) > 300 or " " in url:
        raise ValueError("that doesn't look like a web address")
    return url


def is_configured(settings: dict[str, Any]) -> bool:
    return bool(settings.get("url") and settings.get("api_key") and settings.get("api_secret"))


def norm(text: Any) -> str:
    """Compare test names and codes ignoring case, spaces and punctuation ("Hb A1c" == "HBA1C")."""
    return _not_alnum.sub("", str(text or "").casefold())


def parse_code_map(text: str) -> dict[str, str]:
    """``CODE = ERPNext name`` per line (``#`` starts a comment). Keys are normalised analyzer codes."""
    out: dict[str, str] = {}
    for n, line in enumerate((text or "").splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        code, sep, name = line.partition("=")
        if not sep or not code.strip() or not name.strip():
            raise ValueError(f"code map line {n}: write it as  ANALYZER CODE = ERPNext test name")
        out[norm(code)] = name.strip()
    return out


def server_message(body: str) -> str:
    """The human-readable part of a Frappe error answer (``_server_messages`` / ``exception``)."""
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return _tags.sub("", body or "").strip()[:300]
    if not isinstance(data, dict):
        return str(data)[:300]
    parts: list[str] = []
    try:
        for raw in json.loads(data.get("_server_messages") or "[]"):
            msg = json.loads(raw) if isinstance(raw, str) else raw
            parts.append(str(msg.get("message", msg)) if isinstance(msg, dict) else str(msg))
    except (ValueError, TypeError):
        pass
    if not parts and data.get("exception"):
        parts.append(str(data["exception"]).splitlines()[-1])
    if not parts and data.get("message"):
        parts.append(str(data["message"]))
    text = " ".join(html.unescape(_tags.sub("", p)).strip() for p in parts)
    return re.sub(r"\s+", " ", text)[:300]


def exc_type(body: str) -> str:
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return ""
    return str(data.get("exc_type") or "") if isinstance(data, dict) else ""
