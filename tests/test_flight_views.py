"""The terminal views of flight sessions: plain data in, lines out (no curses, no ROS)."""
import json
import sys
import time
from pathlib import Path

from agi_logger import flight_views as views
from agi_logger import flights_ui

LIOM = "/drone0/agiptive_liom/state/odom"


def text(lines):
    return "\n".join("".join(t for t, _ in line) for line in lines)


def make_session(root: Path, name: str, **manifest) -> Path:
    sdir = root / name
    (sdir / "config").mkdir(parents=True)
    base = dict(session=name, status="closed", start_time=time.time() - 60, duration_s=60.0, total_bytes=5_000_000,
                end_reason="disarm", host="drone", namespace="drone0", profiles=["flight"])
    (sdir / "manifest.json").write_text(json.dumps({**base, **manifest}))
    return sdir


def write_live(sdir: Path, updated: float, worst_gap: float) -> None:
    (sdir / "config" / "agi_logger_configs.yaml").write_text(
        "agi_logger: {flight_session: {profiles: {flight: {topics: [{topic: '%s', max_gap_s: 0.5}]}}}}" % LIOM)
    timing = dict(received=100, hz=100.0, min_hz=99.0, worst_gap_s=worst_gap, worst_gap_at=updated - 5, max_lag_s=0.01,
                  first=updated - 20, last=updated,
                  violations=[dict(kind="gap", start=updated - 5, duration_s=worst_gap)] if worst_gap > 0.5 else [])
    (sdir / "recorder_flight_stats.json").write_text(json.dumps(dict(
        started=updated - 60, updated=updated, topics={LIOM: dict(written=100, dropped=0, timing=timing)}, missing=["/never"])))


def test_find_session(tmp_path):
    a, b = make_session(tmp_path, "20261201_100000_hall"), make_session(tmp_path, "20261202_100000")
    assert views.find_session(tmp_path, "last") == b
    assert views.find_session(tmp_path, "20261201") == a
    assert views.find_session(tmp_path, "hall") == a
    assert views.find_session(tmp_path, str(a)) == a
    assert views.find_session(tmp_path, "nothing") is None
    assert views.find_session(tmp_path / "missing", "last") is None


def test_session_states(tmp_path):
    now = time.time()
    live, dead = (make_session(tmp_path, n, status="recording") for n in ("live", "dead"))
    old = make_session(tmp_path, "old")
    write_live(live, now, 0.1)
    write_live(dead, now - 100, 0.1)
    manifest = json.loads((dead / "manifest.json").read_text())
    (dead / "manifest.json").write_text(json.dumps({**manifest, "start_time": now - 200}))
    assert [views.load_session(d)["state"] for d in (live, dead, old)] == ["rec", "open", "closed"]
    assert "killed during this flight" in text(views.overview(views.load_session(dead), None))
    assert "before the logger judged" in text(views.overview(views.load_session(old), None))
    assert views.load_session(tmp_path) is None


def test_live_session_is_judged_with_its_own_rules(tmp_path):
    sdir = make_session(tmp_path, "live", status="recording")
    write_live(sdir, time.time(), 1.2)
    s = views.load_session(sdir)
    assert s["health"]["status"] == "warning"
    assert LIOM in text(views.overview(s, None))
    assert "1.20 s" in text(views.topic_lines(s)) and "/never" in text(views.topic_lines(s))


def test_topic_names_keep_their_end_when_narrow(tmp_path):
    sdir = make_session(tmp_path, "live", status="recording")
    write_live(sdir, time.time(), 0.1)
    row = next(l for l in text(views.topic_lines(views.load_session(sdir), 64)).splitlines() if "odom" in l)
    assert row.endswith("state/odom") and "…" in row and len(row) <= 64


def test_chart_strip_and_map():
    t = [float(i) for i in range(100)]
    lines = views.chart("Altitude", "m", t, t, 99.0, 100)
    assert "0 .. 99 m" in text(lines) and "█" in text(lines)
    assert "-0" not in text(views.chart("Altitude", "m", t, [-1e-4] * 100, 99.0, 100))
    assert views.chart("Altitude", "m", t, [None] * 100, 99.0, 100) == []
    assert "|ARMED" in text([views.strip("Armed", [[10, "ARMED"], [90, ""]], 100.0, 100)])
    drawn = text(views.path_map([0.0, 5.0, 10.0], [0.0, 5.0, 0.0], 40, 10))
    assert "10.0 x 5.0 m" in drawn and "S" in drawn and "E" in drawn
    assert views.path_map([1.0], [1.0], 40, 10) == []


def test_wrap_indents_and_loses_nothing():
    line = [("  0:01.0  ", "dim"), ("WARN  ", "warning"), ("one two three four five six seven eight", "")]
    out = views.wrap([line, []], 40)
    assert len(out) == 3 and out[-1] == []
    assert all(sum(len(t) for t, _ in l) <= 40 for l in out)
    assert text(out).split() == text([line]).split()


def test_event_level_filter():
    summary = dict(events=[dict(t=1.0, level=lv, source="x", text=lv.lower()) for lv in ("INFO", "WARN", "ERROR")])
    assert len(views.event_lines(summary)) == 3
    assert len(views.event_lines(summary, level="WARN")) == 2
    assert "No events" in text(views.event_lines(dict(events=[]), level="ERROR"))


def test_list_works_without_ros_and_web_page(tmp_path, capsys, monkeypatch):
    sdir = make_session(tmp_path, "20261201_100000", data_health=dict(status="good", problems=[]))
    monkeypatch.setitem(sys.modules, "agi_logger.flight_summary", None)  # what a missing rosbag2 looks like
    monkeypatch.setitem(sys.modules, "agi_logger.reader", None)
    flights_ui.print_list(views.load_sessions(tmp_path), tmp_path)
    flights_ui.print_session(views.load_session(sdir))
    out = capsys.readouterr().out
    assert "good" in out and "need ROS" in out and "\033" not in out
