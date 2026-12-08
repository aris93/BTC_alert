"""Frozen copies of code exactly as delivered in the original chat (for A/B comparisons and regression tests)."""
import importlib.util
from pathlib import Path

_HERE = Path(__file__).resolve().parent


def load_chat_monitor():
    """The chat's monitor.py (episode extended by any intraday L4 reading), as module `monitor_chat`."""
    spec = importlib.util.spec_from_file_location("monitor_chat", _HERE / "monitor_chat.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod
