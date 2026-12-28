"""Shared hot-reloading profile & helper utilities for fclaude mitmproxy addons."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Any

import yaml

PROFILE_PATH = os.environ.get("FCLAUDE_PROFILE_PATH", "/etc/fclaude/profile.yaml")
AUDIT_PATH = os.environ.get("FCLAUDE_AUDIT_LOG", "/var/log/fclaude/audit.jsonl")

_lock = threading.Lock()
_cache: dict[str, Any] = {"mtime": 0.0, "data": {}}


def get_profile() -> dict[str, Any]:
    with _lock:
        try:
            mtime = os.path.getmtime(PROFILE_PATH)
            if mtime != _cache["mtime"]:
                with open(PROFILE_PATH, "r", encoding="utf-8") as f:
                    candidate = yaml.safe_load(f)
                # A truncated file during reload must not clear the last policy.
                if isinstance(candidate, dict) and isinstance(candidate.get("network_policy"), dict):
                    _cache.update(data=candidate, mtime=mtime)
        except (OSError, yaml.YAMLError, UnicodeError):
            pass
        return _cache["data"]


def match_host(host: str, patterns: list[str]) -> bool:
    h = (host or "").lower().rstrip(".")
    for pat in patterns or []:
        p = str(pat).strip().lstrip(".").lower()
        if not p:
            continue
        if h == p or h.endswith("." + p):
            return True
    return False


MAX_AUDIT_BYTES = int(os.environ.get("FCLAUDE_MAX_AUDIT_BYTES", str(10 * 1024 * 1024)))


def write_audit(event: dict[str, Any]) -> None:
    event["ts"] = round(time.time(), 3)
    line = json.dumps(event, ensure_ascii=False)
    with _lock:
        try:
            if os.path.exists(AUDIT_PATH) and os.path.getsize(AUDIT_PATH) >= MAX_AUDIT_BYTES:
                os.replace(AUDIT_PATH, AUDIT_PATH + ".1")
            with open(AUDIT_PATH, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            logging.getLogger(__name__).error("Cannot append gateway audit event")
