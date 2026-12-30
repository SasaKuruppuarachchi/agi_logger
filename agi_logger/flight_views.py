"""What the terminal shows about flight sessions, as plain data: no curses, no ROS, no web.

A view is a list of lines, a line is a list of (text, style) pieces. flights_ui.py draws them on the screen,
print_lines() writes them to stdout. Styles: "", bold, dim, good, warning, bad, accent.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import textwrap
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .flight_session import CURRENT_SESSION, judge_session, read_stats

Line = List[Tuple[str, str]]
ANSI = {"bold": "\033[1m", "dim": "\033[90m", "good": "\033[32m", "warning": "\033[33m", "bad": "\033[31m",
        "accent": "\033[36m"}
BLOCKS = " ▁▂▃▄▅▆▇█"
LIVE_TIMEOUT_S = 15.0    # recorders refresh their statistics every 5 s
LEVELS = ["INFO", "WARN", "ERROR"]


# ---------------------------------------------------------------------- formatting
def fmt_time(seconds: Optional[float]) -> str:
    if seconds is None:
        return "-"
    m, s = divmod(max(0.0, seconds), 60)
    return f"{int(m)}:{s:04.1f}"


def fmt_size(n: Optional[int]) -> str:
    if n is None:
        return "-"
    for unit, div in (("GB", 1e9), ("MB", 1e6)):
        if n >= div:
            return f"{n / div:.1f} {unit}"
    return f"{n / 1e3:.0f} kB"


def badge(status: Optional[str]) -> Tuple[str, str]:
    return {"good": ("● good", "good"), "warning": ("▲ warning", "warning"), "bad": ("✖ bad", "bad"),
            "rec": ("● REC", "bad"), "open": ("○ not closed", "warning")}.get(status or "", ("- not judged", "dim"))


def cut(text: str, width: int) -> str:
    return text if len(text) <= width else text[:max(0, width - 1)] + "…"


def wrap(lines: List[Line], width: int) -> List[Line]:
    """Break the last piece of lines that are too long; continuation lines are indented to where it starts."""
    out: List[Line] = []
    for line in lines:
        before = sum(len(t) for t, _ in line[:-1])
        if not line or before + len(line[-1][0]) <= width:
            out.append(line)
            continue
        text, style = line[-1]
        if len(line) == 1:
            before = len(text) - len(text.lstrip()) + 2
        parts = textwrap.wrap(text, max(20, width - before), drop_whitespace=True) or [""]
        first = line[:-1] + [(parts[0] if len(line) > 1 else " " * (before - 2) + parts[0].lstrip(), style)]
        out += [first] + [[(" " * before + p, style)] for p in parts[1:]]
    return out


def print_lines(lines: List[Line], color: Optional[bool] = None) -> None:
    color = sys.stdout.isatty() if color is None else color
    for line in lines:
        print("".join(f"{ANSI[s]}{t}\033[0m" if color and s else t for t, s in line).rstrip())


# ---------------------------------------------------------------------- data
def load_session(sdir: Path) -> Optional[Dict[str, Any]]:
    """Manifest of a session plus what the views need: state (closed | rec | open), data health, recorder statistics."""
    try:
        m = json.loads((sdir / "manifest.json").read_text())
    except (OSError, ValueError):
        return None
    out = dict(dir=sdir, id=sdir.name, manifest=m, state="closed", health=m.get("data_health"),
               stats=m.get("recorders") or {}, duration=m.get("duration_s"), bytes=m.get("total_bytes"))
    if m.get("status") == "recording":
        stats = read_stats(sdir, m.get("profiles") or [])
        now = time.time()
        newest = max([s.get("updated", 0.0) for s in stats.values()] + [m.get("start_time") or 0.0])
        out.update(state="rec" if now - newest < LIVE_TIMEOUT_S else "open", stats=stats,
                   duration=(now if now - newest < LIVE_TIMEOUT_S else newest) - (m.get("start_time") or now),
                   bytes=sum(p.stat().st_size for p in sdir.rglob("*") if p.is_file()))
        out["health"] = judge_session(sdir, m, _profiles_of(sdir), live=True) if out["state"] == "rec" else None
    return out


def _profiles_of(sdir: Path) -> Dict[str, Any]:
    """The rules this session was started with (its own copy of the logger config)."""
    import yaml
    try:
        cfg = yaml.safe_load((sdir / "config" / "agi_logger_configs.yaml").read_text())
        return cfg["agi_logger"]["flight_session"]["profiles"]
    except (OSError, KeyError, TypeError, yaml.YAMLError):
        return {}


def load_sessions(root: Path) -> List[Dict[str, Any]]:
    if not root.is_dir():
        return []
    found = (load_session(d) for d in sorted(root.iterdir(), reverse=True) if d.is_dir())
    return [s for s in found if s]


def find_session(root: Path, name: str) -> Optional[Path]:
    """'last', a session folder, or the start / a part of a session name (the newest match)."""
    if name not in ("last", "latest") and (Path(name) / "manifest.json").is_file():
        return Path(name).resolve()
    names = sorted((d.name for d in root.iterdir() if (d / "manifest.json").is_file()), reverse=True) if root.is_dir() else []
    if name not in ("last", "latest"):
        names = [n for n in names if n.startswith(name)] or [n for n in names if name in n]
    return root / names[0] if names else None


def status_of(s: Dict[str, Any]) -> Optional[str]:
    return s["state"] if s["state"] == "open" else (s["health"] or {}).get("status")


def mission_of(s: Dict[str, Any]) -> str:
    files = [Path(c["original"]).name for c in (s["manifest"].get("mission") or {}).get("config_files", [])]
    files = [f for f in files if not f.startswith("launch_params_")]
    return next((f for f in files if "mission" in f or "waypoint" in f or "explore" in f), files[0] if files else "")


# ---------------------------------------------------------------------- list
LIST_HEAD = f"{'data':<14}{'start':<21}{'length':>8}{'size':>10}  {'ended':<26}mission"


def list_line(s: Dict[str, Any]) -> Line:
    m = s["manifest"]
    text, style = badge(status_of(s))
    start = datetime.fromtimestamp(m["start_time"]).strftime("%Y-%m-%d %H:%M:%S") if m.get("start_time") else s["id"]
    line = [(f"{text:<14}", style), (f"{start:<21}{fmt_time(s['duration']):>8}{fmt_size(s['bytes']):>10}  ", "")]
    if s["state"] == "rec":
        line.append((f"{'● recording now':<26}", "bad"))
    else:
        reason = m.get("end_reason") or ("interrupted" if s["state"] == "open" else "-")
        line.append((f"{cut(reason, 25):<26}", "" if reason == "disarm" else "warning"))
    return line + [(mission_of(s), "dim")]


# ---------------------------------------------------------------------- charts
def _bins(t: List[float], v: List[Optional[float]], t_end: float, width: int) -> List[Optional[float]]:
    total, count = [0.0] * width, [0] * width
    for a, b in zip(t, v):
        if b is not None:
            i = min(width - 1, max(0, int(a / t_end * width)))
            total[i] += b
            count[i] += 1
    out = [x / n if n else None for x, n in zip(total, count)]
    for i in range(1, width):  # a slow topic has fewer samples than there are columns: hold its value, not longer
        if out[i] is None and any(x is not None for x in out[i + 1:i + 4]):
            out[i] = out[i - 1]
    return out


def chart(label: str, unit: str, t: List[float], v: List[Optional[float]], t_end: float, width: int,
          rows: int = 1) -> List[Line]:
    """Block chart over the whole flight with its range. Empty list if there is nothing to show."""
    real = [x for x in v if x is not None]
    if not real or t_end <= 0:
        return []
    lo, hi = (0.0 if abs(x) < 5e-3 else x for x in (min(real), max(real)))  # no "-0"
    scale = f"{lo:.4g} .. {hi:.4g} {unit}"
    graph = max(10, width - 12 - 24)
    levels = [None if x is None else (x - lo) / (hi - lo) * (rows * 8 - 1) + 1 if hi > lo else 1.0
              for x in _bins(t, v, t_end, graph)]
    out = []
    for row in range(rows - 1, -1, -1):
        cells = "".join(" " if x is None else BLOCKS[int(min(8, max(0, round(x) - row * 8)))] for x in levels)
        out.append([(f"{label if row == rows - 1 else '':<12}", "bold"), (cells, "accent"),
                    (f"  {scale}" if row == rows - 1 else "", "dim")])
    return out


def strip(label: str, parts: List[List[Any]], t_end: float, width: int) -> Line:
    """Named intervals [[start, name], ...] on the same time axis as the charts."""
    graph, text = max(10, width - 12 - 24), ""
    for i, (start, name) in enumerate(parts):
        end = parts[i + 1][0] if i + 1 < len(parts) else t_end
        a, b = (min(graph, max(0, round(x / t_end * graph))) for x in (start, end))
        a = max(a, len(text))
        if b > a:
            text = text.ljust(a) + ("|" + name)[:b - a].ljust(b - a)
    return [(f"{label:<12}", "bold"), (text, "accent")]


def path_map(x: List[Optional[float]], y: List[Optional[float]], width: int, height: int) -> List[Line]:
    """Top view of the path, 2 x 4 dots per character, equal scale on both axes. S = start, E = end."""
    pts = [(a, b) for a, b in zip(x, y) if a is not None and b is not None]
    if len(pts) < 2:
        return []
    x0, x1, y0, y1 = min(p[0] for p in pts), max(p[0] for p in pts), min(p[1] for p in pts), max(p[1] for p in pts)
    step = max((x1 - x0) / (width * 2 - 1), (y1 - y0) / (height * 4 - 1), 1e-3)
    height = min(height, int((y1 - y0) / step / 4) + 1)
    cells = [[0] * width for _ in range(height)]
    dots = [[0x01, 0x02, 0x04, 0x40], [0x08, 0x10, 0x20, 0x80]]

    def place(p: Tuple[float, float]) -> Tuple[int, int]:
        return int((p[0] - x0) / step), int((y1 - p[1]) / step)
    for p in pts:
        i, j = place(p)
        cells[min(height - 1, j // 4)][min(width - 1, i // 2)] |= dots[i % 2][j % 4]
    text = [[chr(0x2800 + c) if c else " " for c in row] for row in cells]
    for p, mark in ((pts[-1], "E"), (pts[0], "S")):
        i, j = place(p)
        text[min(height - 1, j // 4)][min(width - 1, i // 2)] = mark
    out: List[Line] = [[("Path, top view (north up)  ", "bold"), (f"{x1 - x0:.1f} x {y1 - y0:.1f} m, S start, E end", "dim")]]
    return out + [[("  " + "".join(row).rstrip(), "accent")] for row in text]


# ---------------------------------------------------------------------- one session
def overview(s: Dict[str, Any], summary: Optional[Dict[str, Any]], note: str = "", width: int = 100) -> List[Line]:
    """summary: flight_summary.get_summary(), or None with a note that says why there is none."""
    m, health = s["manifest"], s["health"] or {}
    text, style = badge(status_of(s))
    out: List[Line] = [[("Recorded data  ", "bold"), (text, style)]]
    if status_of(s) == "good":
        out.append([("  all required topics there, steady, nothing lost" + (" so far" if s["state"] == "rec" else ""), "dim")])
    for p in health.get("problems", []):
        at = f"  at {fmt_time(p['start'] - m['start_time'])}" if p.get("start") and m.get("start_time") else ""
        out.append([(f"  {p['severity']:<8}", p["severity"]), (p.get("topic") or p.get("profile") or "", "bold"),
                    ("  " + p["text"], ""), (at, "dim")])
    if s["state"] == "closed" and not health:
        out.append([("  recorded before the logger judged its data", "dim")])
    if s["state"] == "open":
        out.append([("  The logger was killed during this flight. It closes and repairs the session at its next start.", "warning")])
    out.append([])
    ended = "recording now" if s["state"] == "rec" else m.get("end_reason") or "interrupted"
    for label, value in (("Flight", f"{fmt_time(s['duration'])}, {ended}, {fmt_size(s['bytes'])}"),
                         ("Mission", mission_of(s) or "-"), ("Host", f"{m.get('host')} ({m.get('namespace')})"),
                         ("Folder", str(s["dir"]))):
        out.append([(f"{label:<12}", "bold"), (value, "")])
    out.append([])
    if summary is None:
        return out + ([[(note, "dim")]] if note else [])

    t_end, series, tl = float(summary["duration"] or 0.0), summary["series"], summary["timeline"]
    if t_end > 0:
        armed: List[List[Any]] = []
        for a, b in tl["arm"]:
            armed += [[a, "ARMED"], [b, ""]]
        for label, parts in (("Armed", armed), ("PX4 mode", tl["nav"]), ("Phase", tl["phase"])):
            if parts:
                out.append(strip(label, parts, t_end, width))
        for label, unit, name, key, rows in (
                ("Altitude", "m", "px4_pos", "z", 3), ("Speed", "m/s", "speed", "v", 2), ("Battery", "%", "battery", "pct", 1),
                ("CPU load", "", "health", "load1", 1), ("Temperature", "C", "health", "temp", 1),
                ("Planner", "ms", "planner", "plan_ms", 1)):
            d = series.get(name)
            if d and key in d:
                out += chart(label, unit, d["t"], d[key], t_end, width, rows)
        graph = max(10, width - 12 - 24)
        out.append([(" " * 12 + f"{'0:00':<{graph - 6}}{fmt_time(t_end):>6}", "dim")])
    pos = series.get("px4_pos") or series.get("liom_pos")
    if pos:
        out += [[]] + path_map(pos["x"], pos["y"], min(70, width - 4), 14)
    al = summary.get("liom_alignment")
    if al:
        out.append([("LIOM vs PX4 ", "bold"), (f"{al['rms_xy_m']:.2f} m RMS in x/y after fitting the two frames", "")])
    if summary.get("thumbs"):
        out.append([("Camera      ", "bold"), (f"{len(summary['thumbs'])} pictures, only on the web page (w)", "")])
    return out


def event_lines(summary: Optional[Dict[str, Any]], note: str = "", level: str = "INFO") -> List[Line]:
    if summary is None:
        return [[(note, "dim")]]
    rank = {"DEBUG": 0, "INFO": 1, "WARN": 2, "ERROR": 3, "FATAL": 3}
    events = [e for e in summary["events"] if rank.get(e["level"], 1) >= rank[level]]
    if not events:
        return [[(f"No events of level {level} or higher.", "dim")]]
    style = {"WARN": "warning", "ERROR": "bad", "FATAL": "bad"}
    return [[(f"{fmt_time(e['t']):>8}  ", "dim"), (f"{e['level']:<6}", style.get(e["level"], "dim")),
             (f"{cut(e['source'], 24):<25}", "accent"), (" ".join(e["text"].split()), "")] for e in events]


def topic_lines(s: Dict[str, Any], width: int = 200) -> List[Line]:
    """width: long topic names lose their beginning, the end says more."""
    room = max(12, width - 46)
    found = {(p["profile"], p["topic"]): p["severity"] for p in reversed((s["health"] or {}).get("problems", []))}
    out: List[Line] = []
    for profile, st in s["stats"].items():
        if out:
            out.append([])
        out.append([(f"{profile} log", "bold")])
        if not st:
            out.append([("  no statistics", "dim")])
            continue
        out.append([(f"  {'Hz in':>7}{'worst gap':>11}{'delay':>9}{'logged':>9}{'lost':>6}  topic", "dim")])
        for topic, v in sorted(st.get("topics", {}).items()):
            t = v.get("timing") or {}
            hz = (f"{t['hz']:.1f}" if t["hz"] >= 1 else f"{t['hz']:.2f}") if t.get("hz") else "-"
            gap = f"{t['worst_gap_s']:.2f} s" if t.get("received", 0) > 1 else "-"
            lag = f"{t['max_lag_s']:.2f} s" if t else "-"
            lost = str(v.get("dropped", 0)) if not v.get("overflow") else "yes"
            out.append([(f"  {hz:>7}{gap:>11}{lag:>9}{v.get('written', 0):>9}", ""), (f"{lost:>6}", "" if lost == "0" else "bad"),
                        ("  " + (topic if len(topic) <= room else "…" + topic[1 - room:]), found.get((profile, topic), ""))])
        missing = st.get("missing") or []
        if missing:
            out.append([(f"  never seen ({len(missing)}): ", "dim")])
            out += [[("    " + t, found.get((profile, t), "dim"))] for t in missing]
    return out or [[("No statistics.", "dim")]]


def setup_lines(s: Dict[str, Any]) -> List[Line]:
    m = s["manifest"]
    out: List[Line] = [[("Software", "bold")]]
    for r in m.get("software") or []:
        out.append([(f"  {Path(r['path']).name:<20}{(r.get('commit') or '-')[:10]:<12}{r.get('branch') or '-':<24}", ""),
                    ("uncommitted changes" if r.get("dirty") else "", "warning")])
    out += [[], [("Configuration files used", "bold")]]
    out += [[(f"  {c['copy']}", "")] for c in (m.get("mission") or {}).get("config_files", [])] or [[("  none", "dim")]]
    out += [[], [("Files written during the flight", "bold")]]
    out += [[(f"  {fmt_size(c.get('bytes')):>8}  {c['copy']}", "")] for c in m.get("files_collected") or []] or [[("  none", "dim")]]
    out += [[], [("Stack processes", "bold")]]
    for p in (m.get("mission") or {}).get("processes", []):
        out.append([("  " + " ".join(p["cmdline"]), "")])
        if p.get("env"):
            out.append([("      " + "  ".join(f"{k}={v}" for k, v in sorted(p["env"].items())), "dim")])
    if m.get("repairs"):
        out += [[], [("Repairs after a crash", "bold")]] + [[(f"  {r['file']}: {r['action']}", "")] for r in m["repairs"]]
    return out


# ---------------------------------------------------------------------- system status (main menu)
def logger_running() -> bool:
    """Is an autostart node (the process that waits for arming) running on this computer?"""
    for proc in Path("/proc").iterdir():
        if proc.name.isdigit() and int(proc.name) != os.getpid():
            try:
                line = (proc / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            except OSError:
                continue
            if re.search(r"python\S* \S*agi[-_]logger\S* .*\bautostart\b", line):
                return True
    return False


def status_lines(root: Path, bag: Optional[str]) -> List[Line]:
    """The state of the logger in a few lines: is it waiting, recording, and was the last flight any good?"""
    try:
        current = json.loads(CURRENT_SESSION.read_text())
    except (OSError, ValueError):
        current = {}
    running = logger_running()
    sessions = [d for d in sorted(root.iterdir(), reverse=True) if (d / "manifest.json").is_file()] if root.is_dir() else []
    out: List[Line] = []
    if running and current.get("active"):
        out.append([("Flight log   ", "bold"), ("● REC ", "bad"), (f"{fmt_time(time.time() - current['start_time'])}  {current['id']}", "")])
    elif running:
        out.append([("Flight log   ", "bold"), ("● waiting for arming", "good")])
    else:
        out.append([("Flight log   ", "bold"), ("not running here: flights are not recorded", "warning")])
    last = next((s for s in map(load_session, sessions[:3]) if s and s["state"] != "rec"), None)
    if last:
        text, style = badge(status_of(last))
        out.append([("Last flight  ", "bold"), (text, style), (f"  {last['id']}, {fmt_time(last['duration'])}", "")])
    if bag:
        out.append([("Manual bag   ", "bold"), ("● REC ", "bad"), (bag, "")])
    where = next((p for p in [root, *root.parents] if p.exists()), Path("/"))
    free = shutil.disk_usage(where).free / 1024**3
    out.append([("Disk         ", "bold"), (f"{free:.0f} GB free", "bad" if free < 2 else "warning" if free < 10 else "")])
    return out
