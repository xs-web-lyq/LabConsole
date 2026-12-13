"""Bounded per-user diagnostic log; no request payloads or credentials."""
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import threading

_lock = threading.Lock()


def record_request_error(action):
    """Call from an exception handler. A logging failure must not break the UI."""
    try:
        from portable_console.platform import known_folder
        folder = Path(known_folder(0x1c)) / "LabConsole/logs"
        with _lock:
            folder.mkdir(parents=True, exist_ok=True)
            logger = logging.getLogger("LabConsole.client")
            logger.propagate = False
            logger.setLevel(logging.ERROR)
            if not logger.handlers:
                handler = RotatingFileHandler(folder / "client.log", maxBytes=512 * 1024,
                                              backupCount=2, encoding="utf-8")
                handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
                logger.addHandler(handler)
            safe_action = action if action in ("list", "start", "finish", "legacy_handoff", "report", "task_list", "task_rename") else "unknown"
            logger.error("Local request failed; action=%s", safe_action, exc_info=True)
        return folder / "client.log"
    except Exception:
        return None
