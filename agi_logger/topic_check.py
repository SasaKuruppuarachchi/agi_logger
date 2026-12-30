"""`agi-logger check`: are the topics a flight log needs there, fast enough and steady, before recording?

Applies the same rules as the in-flight judgement (data_health.py) to a few seconds of live data, and looks at
the disk and at whether the flight logger is running. It only reads and only advises: nothing waits for it.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import rclpy
from rclpy.serialization import deserialize_message
from rosidl_runtime_py.utilities import get_message

from .config import load_raw_config, resolve_logger_paths
from .data_health import is_required, topic_problems, topic_specs, verdict
from .flight_session import process_snapshot
from .system_monitor import (BOLD, CRITICAL_STORAGE_GB, GREEN, LIGHT_GRAY, RED, RESET, WARN_STORAGE_GB, YELLOW,
                             get_system_resources)
from .topic_tap import POLL_S, TopicTap

COLORS = {"good": GREEN, "warning": YELLOW, "bad": RED}


class _CheckTap(TopicTap):
    def __init__(self, specs: List[Dict[str, Any]]) -> None:
        super().__init__("agi_logger_check", specs)
        self.newest: Dict[str, Any] = {}

    def on_messages(self, topic: str, batch: List[Any]) -> None:
        self.newest[topic] = (batch[-1][0], time.time())

    def header_age(self, topic: str) -> Optional[float]:
        """Age of the newest message by its own header stamp: shows a sensor whose clock is not synchronised."""
        if topic not in self.newest:
            return None
        data, arrival = self.newest[topic]
        msg_cls = get_message(self._types[topic])
        if "header" not in msg_cls.get_fields_and_field_types():
            return None
        stamp = deserialize_message(data, msg_cls).header.stamp
        seconds = stamp.sec + stamp.nanosec * 1e-9
        return arrival - seconds if seconds else None


def run_check(config_path: Path, seconds: float = 10.0, diagnostic: bool = False, namespace: Optional[str] = None,
              session_path: Optional[str] = None) -> int:
    config = load_raw_config(config_path)
    cfg = config["agi_logger"].get("flight_session") or {}
    namespace = namespace or str(cfg.get("namespace", "drone0"))
    specs: Dict[str, Dict[str, Any]] = {}
    for profile in ["flight"] + (["diagnostic"] if diagnostic else []):
        for spec in topic_specs((cfg.get("profiles") or {}).get(profile), namespace):
            specs.setdefault(spec["topic"], spec)
    cmdlines = [" ".join(p["cmdline"]) for p in
                process_snapshot(list((cfg.get("manifest") or {}).get("processes", [])), [])]

    rclpy.init()
    tap = _CheckTap(list(specs.values()))
    problems: List[Dict[str, Any]] = []
    try:
        print(f"Watching {len(specs)} topics for {seconds:g} s ...")
        started = time.time()
        end = time.monotonic() + seconds
        while time.monotonic() < end and rclpy.ok():
            tap.poll()
            time.sleep(POLL_S)
        now, offset = tap.clock()
        print(f"{BOLD}{'topic':<46}{'Hz':>8}{'worst gap':>11}{'header age':>12}  result{RESET}")
        for topic, spec in specs.items():
            timing = tap._timing[topic].snapshot(now, offset)
            required = is_required(spec, cmdlines)
            found = topic_problems(spec, timing, required, started)
            problems += found
            age = tap.header_age(topic)
            judged = bool(required or spec.get("min_hz") or spec.get("max_gap_s"))
            result = "; ".join(p["text"] for p in found) or ("ok" if judged and timing["received"] else
                                                             "not published" if not timing["received"] else "-")
            color = COLORS[verdict(found)["status"]] if judged and (found or timing["received"]) else LIGHT_GRAY
            hz = "" if timing["hz"] is None else f"{timing['hz']:.1f}"
            gap = f"{timing['worst_gap_s']:.2f} s" if timing["received"] > 1 else ""
            # simulation time, or a sensor that stamps with its time since power-on
            shown_age = "" if age is None else f"{age:.3f} s" if abs(age) < 3600 else "other clock"
            print(f"{topic:<46}{hz:>8}{gap:>11}{shown_age:>12}  {color}{result}{RESET}")

        root = session_path or str(cfg.get("session_path", "~/agi_flights"))
        disk = get_system_resources(root)[3]
        if disk < WARN_STORAGE_GB:
            problems.append(dict(severity="bad" if disk < CRITICAL_STORAGE_GB else "warning", topic=None,
                                 text=f"only {disk:.1f} GB free in {root}"))
        if not tap.count_publishers(f"/{namespace}/logger/session"):
            problems.append(dict(severity="bad", topic=None, text="the flight logger is not running"))
        bag_topics = resolve_logger_paths(config, Path(config_path)).get("topics") or []
        absent = [t for t in bag_topics if not tap.count_publishers(t)]
    finally:
        tap.destroy_node()
        rclpy.try_shutdown()

    result = verdict(problems)
    print(f"\nDisk: {disk:.0f} GB free in {root}")
    if absent:
        print(f"{LIGHT_GRAY}Manual bag recording: nobody publishes {len(absent)} of its {len(bag_topics)} topics: "
              f"{', '.join(absent)}{RESET}")
    for p in result["problems"]:
        print(f"{COLORS[p['severity']]}{p['severity']:<8}{RESET}{(p['topic'] + ': ') if p['topic'] else ''}{p['text']}")
    print(f"{BOLD}{COLORS[result['status']]}Data health: {result['status']}{RESET}")
    return 1 if result["status"] == "bad" else 0
