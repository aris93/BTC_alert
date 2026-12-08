"""Alert delivery: alerts.env, retries, the outbox for failed sends, email, and the Windows task definition.
Nothing here touches the network: urlopen and SMTP are replaced."""
import datetime as dt
import smtplib
import sys
import urllib.error
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import monitor as M  # noqa: E402
import windows_task  # noqa: E402

CHANNEL_ENV = ("NTFY_TOPIC", "NTFY_SERVER", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
               "SMTP_USER", "SMTP_PASSWORD", "EMAIL_TO", "SMTP_HOST", "SMTP_PORT")


@pytest.fixture
def clean_env(monkeypatch):
    for k in CHANNEL_ENV:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(M, "DRY_RUN", False)
    monkeypatch.setattr(M, "RETRY_S", 0)
    return monkeypatch


def test_load_config(tmp_path):
    f = tmp_path / "alerts.env"
    f.write_text("\ufeff# comment\nNTFY_TOPIC = 'abc'\n# SMTP_HOST=commented.out\nNTFY_SERVER=https://x\n"
                 "SMTP_PASSWORD=\nUNKNOWN=1\nnot a setting\n", encoding="utf-8")
    env = {"NTFY_SERVER": "https://already-set"}
    assert M.load_config(str(f), env) == ["NTFY_TOPIC"]
    assert env == {"NTFY_SERVER": "https://already-set", "NTFY_TOPIC": "abc"}   # environment wins, blanks skipped
    assert M.load_config(str(tmp_path / "missing.env"), env) == []


def test_set_config_value(tmp_path):
    f = tmp_path / "alerts.env"
    f.write_text("NTFY_TOPIC=abc\nSMTP_PASSWORD=\n# EMAIL_TO=           (default: SMTP_USER)\n", encoding="utf-8")
    M.set_config_value("SMTP_PASSWORD", "abcd efgh ijkl mnop", str(f))
    M.set_config_value("EMAIL_TO", "me@example.com", str(f))
    M.set_config_value("SMTP_PORT", "587", str(f))
    assert f.read_text(encoding="utf-8").splitlines() == [
        "NTFY_TOPIC=abc", "SMTP_PASSWORD=abcd efgh ijkl mnop", "EMAIL_TO=me@example.com", "SMTP_PORT=587"]
    env = {}
    M.load_config(str(f), env)
    assert env["SMTP_PASSWORD"] == "abcd efgh ijkl mnop"


def test_ntfy_retries_then_reports_failure(clean_env):
    clean_env.setenv("NTFY_TOPIC", "t")
    calls = []

    def offline(req, timeout=20, context=None):
        calls.append(req.full_url)
        raise urllib.error.URLError("offline")
    clean_env.setattr(M.urllib.request, "urlopen", offline)
    assert M.notify("CAPITULATION", 5, "crash") is False and calls == ["https://ntfy.sh/t"] * 3

    calls.clear()

    def wrong_topic(req, timeout=20, context=None):
        calls.append(1)
        raise urllib.error.HTTPError(req.full_url, 403, "forbidden", {}, None)
    clean_env.setattr(M.urllib.request, "urlopen", wrong_topic)
    assert M.notify("CAPITULATION", 5, "crash") is False and len(calls) == 1      # 4xx: no point retrying


def test_ntfy_succeeds_on_second_try(clean_env):
    clean_env.setenv("NTFY_TOPIC", "t")
    seen = []

    class Resp:
        def read(self):
            return b"{}"

    def flaky(req, timeout=20, context=None):
        seen.append((req.get_header("Title"), req.get_header("Priority"), req.data))
        if len(seen) == 1:
            raise TimeoutError("slow")
        return Resp()
    clean_env.setattr(M.urllib.request, "urlopen", flaky)
    assert M.notify("FLUSH", 4, "flush") is True
    assert seen == [("BTC FLUSH", "4", b"flush")] * 2


def test_email(clean_env, capsys):
    clean_env.setenv("SMTP_USER", "me@example.com")
    clean_env.setenv("SMTP_PASSWORD", "abcd efgh ijkl mnop")
    sent = []

    class FakeSMTP:
        def __init__(self, host, port, context=None, timeout=None):
            sent.append(("connect", host, port))
            self.esmtp_features = {}

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def ehlo(self):
            self.esmtp_features = {"auth": " LOGIN PLAIN XOAUTH2"}            # as Gmail advertises it

        def login(self, user, pw):
            sent.append(("login", user, pw, self.esmtp_features["auth"]))
            if pw != "abcdefghijklmnop":
                raise smtplib.SMTPAuthenticationError(534, b"5.7.9 Application-specific password required.\n5.7.9 x")

        def send_message(self, m):
            sent.append(("mail", m["From"], m["To"], m["Subject"], m["X-Priority"], m.get_content().split("\n")[0]))
    clean_env.setattr(M.smtplib, "SMTP_SSL", FakeSMTP)
    assert M.channels() == ["email"]
    assert M.notify("CAPITULATION", 5, "BTC fell 20% in 3 days") is True and M.LAST_SEND == {"email": None}
    assert sent == [("connect", "smtp.gmail.com", 465), ("login", "me@example.com", "abcdefghijklmnop", "PLAIN"),
                    ("mail", "me@example.com", "me@example.com", "BTC CAPITULATION", "1", "BTC fell 20% in 3 days")]

    sent.clear()
    clean_env.setenv("SMTP_PASSWORD", "my-normal-pw")
    assert M.notify("TEST", 3, "x") is False
    assert [s[0] for s in sent] == ["connect", "login"]                            # refused login: no retries
    err = capsys.readouterr().err
    assert "534 5.7.9 Application-specific password required." in err and "apppasswords" in err


def test_alert_without_a_channel_waits_in_the_outbox(clean_env, capsys):
    assert M.channels() == [] and M.notify("REBOUND-BUY", 5, "buy") is False      # kept, not silently "sent"
    s = {}
    M._deliver(s, [("REBOUND-BUY", 5, "buy")], dt.datetime(2026, 12, 8, 12, tzinfo=dt.timezone.utc))
    assert [a["kind"] for a in s["outbox"]] == ["REBOUND-BUY"]
    assert "no alert channel configured" in capsys.readouterr().err


def test_failed_alert_is_queued_and_resent(monkeypatch):
    results, msgs = iter([False, True]), []
    monkeypatch.setattr(M, "notify", lambda kind, prio, msg: msgs.append(msg) or next(results))
    now = dt.datetime(2026, 12, 8, 12, tzinfo=dt.timezone.utc)
    s = {}
    M._deliver(s, [("CAPITULATION", 5, "crash")], now)
    assert s["outbox"] == [{"time": "2026-12-08T12:00:00Z", "kind": "CAPITULATION", "prio": 5, "msg": "crash"}]
    assert M._flush_outbox(s, now + dt.timedelta(minutes=15)) and "outbox" not in s
    assert msgs[1] == "(delayed: alert from 2026-12-08 12:00 UTC) crash"

    s = {"outbox": [{"time": "2026-12-07T11:00:00Z", "kind": "FLUSH", "prio": 4, "msg": "old"}]}
    assert M._flush_outbox(s, now) and "outbox" not in s and len(msgs) == 2       # older than a day: dropped
    assert M._flush_outbox({}, now) is False


def test_windows_task_definition():
    xml = windows_task.task_xml(r"C:\Python\pythonw.exe", Path(r"D:\proj & co"), r"PC\me", 15, dt.date(2026, 12, 8))
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    root = ET.fromstring(xml.split("?>", 1)[1])
    get = lambda path: root.find(path, ns).text  # noqa: E731
    assert get("t:Triggers/t:TimeTrigger/t:Repetition/t:Interval") == "PT15M"
    assert root.find("t:Triggers/t:TimeTrigger/t:Repetition/t:Duration", ns) is None              # indefinitely
    assert get("t:Triggers/t:TimeTrigger/t:StartBoundary") == "2026-12-08T00:00:00"
    assert get("t:Settings/t:StartWhenAvailable") == "true"
    assert get("t:Settings/t:DisallowStartIfOnBatteries") == "false"
    assert get("t:Settings/t:StopIfGoingOnBatteries") == "false"
    assert get("t:Settings/t:WakeToRun") == "false"
    assert get("t:Settings/t:MultipleInstancesPolicy") == "IgnoreNew"
    assert get("t:Principals/t:Principal/t:LogonType") == "InteractiveToken"
    assert get("t:Actions/t:Exec/t:Command") == r"C:\Python\pythonw.exe"
    assert get("t:Actions/t:Exec/t:Arguments") == (r'"D:\proj & co\monitor.py" --once --log '
                                                   r'"D:\proj & co\state\monitor.log"')
