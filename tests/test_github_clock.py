"""The laptop clock for GitHub: when it starts a run, and the Windows task that runs it. No network: gh is replaced."""
import datetime as dt
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import github_clock as C  # noqa: E402
import windows_task  # noqa: E402

NOW = dt.datetime(2026, 12, 8, 20, 30, tzinfo=dt.timezone.utc)


def fake_gh(last_scheduled):
    calls = []

    def gh(*args):
        calls.append(args)
        if args[0] == "api":
            runs = [{"created_at": last_scheduled}] if last_scheduled else []
            return json.dumps({"total_count": len(runs), "workflow_runs": runs})
        return ""
    return gh, calls


def test_should_start():
    assert C.should_start(None, NOW)                                     # GitHub never ran on its schedule
    assert not C.should_start(NOW - dt.timedelta(minutes=10), NOW)       # its own clock works
    assert C.should_start(NOW - dt.timedelta(minutes=30), NOW)           # it skipped a slot or more


def test_tick_starts_a_run_only_when_github_is_quiet(monkeypatch):
    gh, calls = fake_gh(None)
    monkeypatch.setattr(C, "gh", gh)
    assert C.tick(now=NOW) == "GitHub has never started a scheduled run: started a run"
    assert calls[-1] == ("workflow", "run", "btc-monitor.yml", "-R", "aris93/BTC_alert")

    gh, calls = fake_gh("2026-12-08T20:19:41Z")
    monkeypatch.setattr(C, "gh", gh)
    assert C.tick(now=NOW) == "GitHub's own schedule works (last scheduled run 20:19 UTC): nothing to do"
    assert [c[0] for c in calls] == ["api"]                              # nothing started

    gh, calls = fake_gh("2026-12-08T19:49:00Z")
    monkeypatch.setattr(C, "gh", gh)
    assert C.tick(dry_run=True, now=NOW) == "no scheduled run since 2026-12-08 19:49 UTC: would start a run (dry run)"
    assert [c[0] for c in calls] == ["api"]


def test_clock_task_definition():
    xml = windows_task.task_xml(r"C:\Python\pythonw.exe", Path(r"D:\proj"), r"PC\me", 15, dt.date(2026, 12, 8),
                                clock=True)
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    root = ET.fromstring(xml.split("?>", 1)[1])
    assert root.find("t:Actions/t:Exec/t:Arguments", ns).text == (r'"D:\proj\github_clock.py" --log '
                                                                  r'"D:\proj\state\github_clock.log"')
    assert root.find("t:Triggers/t:TimeTrigger/t:Repetition/t:Interval", ns).text == "PT15M"
    assert root.find("t:Principals/t:Principal/t:LogonType", ns).text == "InteractiveToken"   # runs as you
