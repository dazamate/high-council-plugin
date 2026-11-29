"""Append-only log of reviewer kills and other process events (plan §2.6).

One JSON object per line in ``get_config_home()/reviewer-events.log``, mode 0600, rolled over to
``reviewer-events.log.1`` past 5 MiB. Logging never raises: a broken log must not stop a kill.
"""
from __future__ import annotations

import json
import os
import time
from typing import Any

from high_council.core.config import get_config_home

EVENTS_LOG_NAME = "reviewer-events.log"
EVENTS_LOG_MAX_BYTES = 5 * 1024 * 1024


def log_reviewer_event(event: str, **fields: Any) -> None:
    try:
        home = get_config_home()
        home.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = home / EVENTS_LOG_NAME
        try:
            if path.stat().st_size > EVENTS_LOG_MAX_BYTES:
                os.replace(path, home / (EVENTS_LOG_NAME + ".1"))
        except FileNotFoundError:
            pass
        line = json.dumps({"ts": time.time(), "event": event, **fields}, default=str, sort_keys=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, (line + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        os.chmod(path, 0o600)
    except Exception:
        pass
