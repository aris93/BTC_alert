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


def fake_gh(*scheduled):
    calls = []

    def gh(*args):
        calls.append(args)
        if args[0] == "api":
            runs = [{"created_at": t} for t in scheduled]
            return json.dumps({"total_count": len(runs), "workflow_runs": runs})
        return ""
    return gh, calls


def ago(*minutes):
    return [NOW - dt.timedelta(minutes=m) for m in minutes]


def test_should_start():
    assert C.should_start([], NOW)                                       # GitHub never ran on its schedule
    assert not C.should_start(ago(8, 23, 38, 53), NOW)                   # its own clock fires every 15 min
    assert C.should_start(ago(6), NOW)                                   # one stray run (04:09 on 9 Dec): keep going
    assert C.should_start(ago(8, 23), NOW)                               # two are not regular yet
    assert C.should_start(ago(23, 38, 53), NOW)                          # regular, but it skipped the latest slot
    assert C.should_start(ago(70, 600), NOW)                             # old runs only


def test_tick_starts_a_run_unless_github_runs_regularly(monkeypatch):
    gh, calls = fake_gh()
    monkeypatch.setattr(C, "gh", gh)
    assert C.tick(now=NOW) == "GitHub has never started a scheduled run: started a run"
    assert calls[-1] == ("workflow", "run", "btc-monitor.yml", "-R", "aris93/BTC_alert")

    gh, calls = fake_gh("2026-12-08T20:19:41Z", "2026-12-08T20:04:30Z", "2026-12-08T19:49:10Z")
    monkeypatch.setattr(C, "gh", gh)
    assert C.tick(now=NOW) == "GitHub's own schedule works (3 runs in the last hour, last 20:19 UTC): nothing to do"
    assert [c[0] for c in calls] == ["api"]                              # nothing started

    gh, calls = fake_gh("2026-12-08T20:19:41Z", "2026-12-08T04:09:44Z")
    monkeypatch.setattr(C, "gh", gh)
    assert C.tick(now=NOW) == ("GitHub's own schedule is irregular (1 run in the last hour, last 20:19 UTC): "
                               "started a run")
    assert calls[-1][0] == "workflow"

    gh, calls = fake_gh("2026-12-08T19:19:00Z")
    monkeypatch.setattr(C, "gh", gh)
    assert C.tick(dry_run=True, now=NOW) == "no scheduled run since 2026-12-08 19:19 UTC: would start a run (dry run)"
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
