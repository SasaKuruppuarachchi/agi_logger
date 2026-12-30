"""Was the data any good? Timing rules per topic and one verdict per flight session. No ROS dependency.

Rules are optional keys of a profile topic (cfg/configs.yaml, flight_session.profiles.<name>.topics):
  min_hz       lowest acceptable rate, checked over windows of RATE_WINDOW_S
  max_gap_s    longest acceptable silence; a topic that dies in flight counts until the end of the log
  required     true, or a glob matched against the stack's command lines ("required while this process runs")

The rules are checked on every message that arrives, before the recorder's rate limit, so a 20 Hz log of a
200 Hz topic is still judged on the 200 Hz stream. Times are the publisher's send times: a busy or stalled
recorder is not mistaken for a silent publisher, and steps of the computer clock are taken out.
"""
from __future__ import annotations

import fnmatch
from typing import Any, Dict, List, Optional

RATE_WINDOW_S = 5.0
MAX_VIOLATIONS = 50        # kept per topic; all are counted
STARTUP_GRACE_S = 5.0      # recorder start-up + discovery before "started late" is reported


def topic_specs(profile_cfg: Any, namespace: str) -> List[Dict[str, Any]]:
    """Normalise a profile's topic list: entries are a topic string or a dict with `topic` and options.
    `{ns}` in a topic is replaced by the drone namespace."""
    specs = []
    for entry in (profile_cfg or {}).get("topics", []):
        spec = {"topic": entry} if isinstance(entry, str) else dict(entry)
        spec["topic"] = str(spec["topic"]).replace("{ns}", namespace)
        spec.setdefault("max_hz", 0.0)
        specs.append(spec)
    return specs


class TopicTiming:
    """Arrival statistics and rule violations of one topic. add() is called for every message: keep it cheap."""
    __slots__ = ("min_hz", "max_gap", "received", "first", "last", "worst_gap", "worst_gap_at", "low_hz",
                 "max_lag", "violations", "n_violations", "_off", "_wn", "_wt")

    def __init__(self, spec: Optional[Dict[str, Any]] = None) -> None:
        spec = spec or {}
        self.min_hz = float(spec.get("min_hz") or 0.0)
        self.max_gap = float(spec.get("max_gap_s") or 0.0)
        self.received = 0
        self.first: Optional[float] = None
        self.last: Optional[float] = None
        self.worst_gap = 0.0
        self.worst_gap_at: Optional[float] = None
        self.low_hz: Optional[float] = None
        self.max_lag = 0.0
        self.violations: List[Dict[str, Any]] = []
        self.n_violations = 0
        self._off = 0.0
        self._wn, self._wt = 0, 0.0

    def add(self, stamp: float, clock_offset: float) -> None:
        """stamp: send time (s, wall clock). clock_offset: wall clock minus monotonic clock, now."""
        self.received += 1
        if self.last is None:
            self.first = self.last = stamp
            self._off = clock_offset
            return
        gap = stamp - self.last - (clock_offset - self._off)
        start, self.last, self._off = self.last, stamp, clock_offset
        if gap > self.worst_gap:
            self.worst_gap, self.worst_gap_at = gap, start
        if self.max_gap and gap > self.max_gap:
            self._violation("gap", start, gap)
            self._wn, self._wt = 0, 0.0  # already reported: do not also call it a low rate
            return
        self._wn += 1
        self._wt += gap
        if self._wt >= RATE_WINDOW_S:
            hz = self._wn / self._wt
            if self.low_hz is None or hz < self.low_hz:
                self.low_hz = hz
            if self.min_hz and hz < self.min_hz:
                self._violation("rate", stamp - self._wt, self._wt, hz)
            self._wn, self._wt = 0, 0.0

    def _violation(self, kind: str, start: float, duration: float, hz: Optional[float] = None) -> None:
        self.n_violations += 1
        if len(self.violations) < MAX_VIOLATIONS:
            v = dict(kind=kind, start=round(start, 3), duration_s=round(duration, 3))
            if hz is not None:
                v["hz"] = round(hz, 2)
            self.violations.append(v)

    def snapshot(self, now: float, clock_offset: float) -> Dict[str, Any]:
        """Statistics up to `now`, including the silence since the last message."""
        out = dict(received=self.received, first=self.first, last=self.last, hz=None,
                   low_hz=None if self.low_hz is None else round(self.low_hz, 2), worst_gap_s=round(self.worst_gap, 4),
                   worst_gap_at=self.worst_gap_at, max_lag_s=round(self.max_lag, 4),
                   violations=list(self.violations), n_violations=self.n_violations)
        if self.last is None:
            return out
        if self.received > 1 and self.last > self.first:
            out["hz"] = round((self.received - 1) / (self.last - self.first), 2)
        silent = now - self.last - (clock_offset - self._off)
        if silent > self.worst_gap:
            out["worst_gap_s"], out["worst_gap_at"] = round(silent, 4), self.last
        if self.max_gap and silent > self.max_gap:
            out["n_violations"] += 1
            out["violations"].append(dict(kind="gap", start=round(self.last, 3), duration_s=round(silent, 3),
                                          until_end=True))
        return out


def is_required(spec: Dict[str, Any], cmdlines: List[str]) -> bool:
    req = spec.get("required", False)
    if isinstance(req, str):
        return any(fnmatch.fnmatch(c, req) for c in cmdlines)
    return bool(req)


def topic_problems(spec: Dict[str, Any], timing: Dict[str, Any], required: bool, started: Optional[float] = None,
                   live: bool = False) -> List[Dict[str, Any]]:
    """Rule violations of one topic as [{severity, topic, kind, text}]. Required topics are "bad", others "warning"."""
    topic, sev = spec["topic"], "bad" if required else "warning"
    if not timing.get("received"):
        return [dict(severity="bad", topic=topic, kind="missing",
                     text="nothing received yet" if live else "never received")] if required else []
    out = []
    if required and started and timing.get("first") is not None:
        late = timing["first"] - started
        if late > STARTUP_GRACE_S + float(spec.get("max_gap_s") or 0.0):
            out.append(dict(severity=sev, topic=topic, kind="late", text=f"first message {late:.1f} s after the log started"))
    vs = timing.get("violations") or []
    gaps = [v for v in vs if v["kind"] == "gap"]
    rates = [v for v in vs if v["kind"] == "rate"]
    if gaps:
        w = max(gaps, key=lambda v: v["duration_s"])
        text = f"{len(gaps)} gap{'s' if len(gaps) > 1 else ''} over {spec['max_gap_s']:g} s, longest {w['duration_s']:.2f} s"
        silent = " (still silent)" if live else " (silent until the end)"
        out.append(dict(severity=sev, topic=topic, kind="gap", start=w["start"],
                        text=text + (silent if w.get("until_end") else "")))
    if rates:
        w = min(rates, key=lambda v: v["hz"])
        out.append(dict(severity=sev, topic=topic, kind="rate", start=w["start"],
                        text=f"rate down to {w['hz']:g} Hz (minimum {spec['min_hz']:g} Hz)"))
    return out


def evaluate(profile: str, specs: List[Dict[str, Any]], stats: Dict[str, Any], cmdlines: List[str],
             file_counts: Optional[Dict[str, int]] = None, live: bool = False) -> List[Dict[str, Any]]:
    """Problems of one recorded profile.

    stats: the recorder's recorder_<profile>_stats.json. file_counts: messages per topic according to the closed
    log itself; compared with what the recorder says it wrote (None: not comparable, e.g. after a repair).
    live: the recording is still running."""
    if not stats:
        return [] if live else [dict(severity="bad", profile=profile, topic=None, kind="unfinished",
                                     text="the recorder left no statistics")]
    if live and stats["updated"] - stats["started"] < STARTUP_GRACE_S:
        return []
    out = []
    if not live and not stats.get("final"):
        out.append(dict(severity="bad", topic=None, kind="unfinished", text="the recorder did not finish: the end of the log may be missing"))
    topics = stats.get("topics") or {}
    for spec in specs:
        st = topics.get(spec["topic"]) or {}
        if "timing" not in st and st:
            continue  # statistics of an older recorder: nothing to judge
        out += topic_problems(spec, st.get("timing") or {}, is_required(spec, cmdlines), stats.get("started"),
                              live)
        if st.get("overflow") and not spec.get("thumbnail") and not spec.get("latched"):
            out.append(dict(severity="bad", topic=spec["topic"], kind="overflow",
                            text=f"the recorder fell behind {st['overflow']} time(s): messages were lost"))
        if st.get("dropped"):
            out.append(dict(severity="bad", topic=spec["topic"], kind="dropped",
                            text=f"the recorder dropped {st['dropped']} messages"))
        if file_counts is not None and stats.get("final"):
            name = spec["topic"].rstrip("/") + "/thumbnail" if spec.get("thumbnail") else spec["topic"]
            if file_counts.get(name, 0) != st.get("written", 0):
                out.append(dict(severity="bad", topic=spec["topic"], kind="file",
                                text=f"the file holds {file_counts.get(name, 0)} of {st.get('written', 0)} written messages"))
    return [dict(p, profile=profile) for p in out]


def verdict(problems: List[Dict[str, Any]]) -> Dict[str, Any]:
    """{status: good | warning | bad, problems: [...]}, worst first."""
    order = {"bad": 0, "warning": 1}
    problems = sorted(problems, key=lambda p: order[p["severity"]])
    return dict(status=problems[0]["severity"] if problems else "good", problems=problems)
