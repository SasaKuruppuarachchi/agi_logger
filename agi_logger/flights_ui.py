"""`agi-logger flights`: the flight sessions in the terminal.

Interactive (curses): a list of flights, and per flight four pages: overview (verdict, charts, path), events,
topics, setup. A flight that is being recorded refreshes by itself. With --plain, or when the output is not a
terminal, the same views are printed. Charts and events come from the flight log and need ROS once; they are
cached in the session folder afterwards.
"""
from __future__ import annotations

import curses
import locale
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import flight_views as views

PAGES = ["Overview", "Events", "Topics", "Setup"]
REFRESH_MS = 2000


def load_summary(s: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], str]:
    """(summary, "") or (None, why not)."""
    if s["state"] == "rec":
        return None, "Charts and events are available after the flight; page 3 shows the topics live."
    if s["state"] == "open":
        return None, "Charts and events are available once the logger has closed this session."
    try:
        from .flight_summary import get_summary
        return get_summary(s["dir"]), ""
    except ImportError:
        return None, "Charts and events need ROS: open this flight once in the ROS container."
    except Exception as exc:  # an unreadable log must not close the browser
        return None, f"The flight log could not be read: {type(exc).__name__}: {exc}"


def print_session(s: Dict[str, Any], width: int = 110) -> None:
    summary, note = load_summary(s)
    print(f"{s['id']}\n")
    views.print_lines(views.overview(s, summary, note, width))
    warnings = views.event_lines(summary, level="WARN") if summary else []
    for title, lines in (("Warnings and errors", warnings), ("Topics", views.topic_lines(s)), ("Setup", views.setup_lines(s))):
        if lines:
            print(f"\n--- {title} ---")
            views.print_lines(lines)


def print_list(sessions: List[Dict[str, Any]], root: Path) -> None:
    if not sessions:
        print(f"No flights in {root}")
        return
    print(f"{'session':<24}{views.LIST_HEAD}")
    views.print_lines([[(f"{s['id']:<24}", "")] + views.list_line(s) for s in sessions])


class FlightsUI:
    """State of the browser. run() returns an action that needs the normal terminal, or None to leave."""

    def __init__(self, root: Path, open_session: Optional[Path] = None) -> None:
        self.root = root
        self.sessions: List[Dict[str, Any]] = []
        self.index = 0
        self.marked: set = set()
        self.current: Optional[Dict[str, Any]] = None
        self.page = 0
        self.scroll = [0] * len(PAGES)
        self.level = "INFO"
        self.summary: Tuple[Optional[Dict[str, Any]], str] = (None, "")
        self._pending = open_session
        self.reload()

    # ------------------------------------------------------------------ data
    def reload(self) -> None:
        keep = self.sessions[self.index]["id"] if self.sessions else None
        self.sessions = views.load_sessions(self.root)
        ids = [s["id"] for s in self.sessions]
        self.index = ids.index(keep) if keep in ids else min(self.index, max(0, len(ids) - 1))
        self.marked &= set(ids)

    def open(self, sdir: Path) -> None:
        self.current = views.load_session(sdir)
        self.page, self.scroll = 0, [0] * len(PAGES)
        ids = [s["id"] for s in self.sessions]
        if sdir.name in ids:
            self.index = ids.index(sdir.name)

    def _read_summary(self, scr: Any) -> None:
        self._put(scr, 4, 2, "Reading the flight log ...", curses.A_BOLD)
        scr.refresh()
        saved = os.dup(2)  # rosbag2 writes to stderr, which would garble the screen
        null = os.open(os.devnull, os.O_WRONLY)
        os.dup2(null, 2)
        try:
            self.summary = load_summary(self.current)
        finally:
            os.dup2(saved, 2)
            os.close(saved)
            os.close(null)

    def selected_dirs(self) -> List[Path]:
        if self.current:
            return [self.current["dir"]]
        marked = [s["dir"] for s in self.sessions if s["id"] in self.marked]
        return marked or ([self.sessions[self.index]["dir"]] if self.sessions else [])

    # ------------------------------------------------------------------ drawing
    def _put(self, scr: Any, y: int, x: int, text: str, attr: int = 0) -> None:
        h, w = scr.getmaxyx()
        if 0 <= y < h and 0 <= x < w - 1:
            try:
                scr.addstr(y, x, text[:w - 1 - x], attr)
            except curses.error:
                pass

    def _line(self, scr: Any, y: int, line: views.Line, extra: int = 0) -> None:
        x = 0
        for text, style in line:
            self._put(scr, y, x, text, self.styles.get(style, 0) | extra)
            x += len(text)
        if extra:
            self._put(scr, y, x, " " * scr.getmaxyx()[1], extra)

    def _frame(self, scr: Any, title: str, keys: str) -> int:
        """Title and key line; returns the number of lines in between."""
        h, w = scr.getmaxyx()
        self._put(scr, 0, 0, title.ljust(w), curses.A_REVERSE | curses.A_BOLD)
        self._put(scr, h - 1, 0, keys.ljust(w), curses.A_REVERSE)
        return h

    def draw_list(self, scr: Any) -> None:
        marked = f"  {len(self.marked)} marked" if self.marked else ""
        h = self._frame(scr, f" Flights  {self.root}  ({len(self.sessions)}){marked}",
                        " Enter open  Space mark  s send  p play  w web page  c folder  q back")
        if not self.sessions:
            self._put(scr, 2, 2, "No flights here yet. Every arm to disarm becomes one while the flight logger runs.")
            self._put(scr, 3, 2, "Press c for another folder, q to go back.")
            return
        self._put(scr, 1, 2, views.LIST_HEAD, self.styles["dim"])
        room = max(1, h - 3)
        first = max(0, min(self.index - room // 2, len(self.sessions) - room))
        for row, s in enumerate(self.sessions[first:first + room]):
            i = first + row
            mark = "x " if s["id"] in self.marked else "  "
            self._line(scr, 2 + row, [(mark, "accent")] + views.list_line(s), curses.A_REVERSE if i == self.index else 0)

    def page_lines(self, width: int) -> List[views.Line]:
        s, (summary, note) = self.current, self.summary
        if self.page == 0:
            return views.overview(s, summary, note, min(width - 2, 160))
        if self.page == 2:
            return views.topic_lines(s, width - 3)
        return views.wrap(views.event_lines(summary, note, self.level) if self.page == 1 else views.setup_lines(s), width - 3)

    def draw_session(self, scr: Any) -> None:
        s = self.current
        keys = " 1-4 page  ↑↓ scroll  n/b other flight" + ("  l level" if self.page == 1 else "") + \
               "  s send  p play  w web  q back"
        h = self._frame(scr, f" {s['id']}   {views.badge(views.status_of(s))[0]}", keys)
        x = 1
        for i, name in enumerate(PAGES):
            if i == 1 and self.level != "INFO":
                name += f" ({self.level}+)"
            self._put(scr, 1, x, f" {i + 1} {name} ", curses.A_REVERSE if i == self.page else self.styles["dim"])
            x += len(name) + 5
        lines = self.page_lines(scr.getmaxyx()[1])
        room = max(1, h - 4)
        top = self.scroll[self.page] = max(0, min(self.scroll[self.page], len(lines) - room))
        for row, line in enumerate(lines[top:top + room]):
            self._line(scr, 3 + row, [(" ", "")] + line)
        if len(lines) > room:
            where = f" {top + 1}-{min(top + room, len(lines))} of {len(lines)} "
            self._put(scr, 1, scr.getmaxyx()[1] - len(where) - 1, where, self.styles["dim"])

    # ------------------------------------------------------------------ keys
    def _move(self, key: int, value: int, page: int, last: int) -> int:
        step = {curses.KEY_UP: -1, ord("k"): -1, curses.KEY_DOWN: 1, ord("j"): 1, curses.KEY_PPAGE: -page,
                curses.KEY_NPAGE: page, curses.KEY_HOME: -10**9, curses.KEY_END: 10**9, ord("g"): -10**9, ord("G"): 10**9}
        return max(0, min(last, value + step.get(key, 0)))

    def run(self, scr: Any) -> Optional[str]:
        curses.curs_set(0)
        curses.use_default_colors()
        for i, color in enumerate((curses.COLOR_GREEN, curses.COLOR_YELLOW, curses.COLOR_RED, curses.COLOR_CYAN), start=1):
            curses.init_pair(i, color, -1)
        self.styles = dict(good=curses.color_pair(1), warning=curses.color_pair(2), bad=curses.color_pair(3),
                           accent=curses.color_pair(4), bold=curses.A_BOLD, dim=curses.A_DIM)
        scr.timeout(REFRESH_MS)
        if self._pending:
            self.open(self._pending)
            self._pending = None
        shown: Optional[str] = None  # session whose summary is loaded
        while True:
            scr.erase()
            if self.current and shown != f"{self.current['id']} {self.current['state']}":
                self._frame(scr, f" {self.current['id']}", "")
                self._read_summary(scr)
                shown = f"{self.current['id']} {self.current['state']}"
                scr.erase()
            self.draw_session(scr) if self.current else self.draw_list(scr)
            scr.refresh()
            key = scr.getch()
            page = max(1, scr.getmaxyx()[0] - 5)
            if key == -1:  # nothing pressed: refresh what can change
                if self.current is None:
                    self.reload()
                elif self.current["state"] == "rec":
                    self.current = views.load_session(self.current["dir"]) or self.current
                continue
            if key in (ord("s"), ord("p"), ord("w")) and self.selected_dirs():
                return {ord("s"): "send", ord("p"): "play", ord("w"): "web"}[key]
            if self.current is None:
                if key in (ord("q"), ord("Q"), 27):
                    return None
                if key == ord("c"):
                    return "folder"
                if key == ord("r"):
                    self.reload()
                elif self.sessions and key in (curses.KEY_ENTER, 10, 13, curses.KEY_RIGHT):
                    self.open(self.sessions[self.index]["dir"])
                elif self.sessions and key == ord(" "):
                    self.marked ^= {self.sessions[self.index]["id"]}
                    self.index = min(len(self.sessions) - 1, self.index + 1)
                else:
                    self.index = self._move(key, self.index, page, max(0, len(self.sessions) - 1))
                continue
            if key in (ord("q"), ord("Q"), 27, curses.KEY_BACKSPACE, 127):
                self.current = None
                self.reload()
            elif ord("1") <= key < ord("1") + len(PAGES):
                self.page = key - ord("1")
            elif key in (9, curses.KEY_RIGHT):
                self.page = (self.page + 1) % len(PAGES)
            elif key in (curses.KEY_BTAB, curses.KEY_LEFT):
                self.page = (self.page - 1) % len(PAGES)
            elif key == ord("l") and self.page == 1:
                self.level = views.LEVELS[(views.LEVELS.index(self.level) + 1) % len(views.LEVELS)]
            elif key in (ord("n"), ord("b")) and self.sessions:  # n: older (down the list), b: newer
                at = max(0, min(len(self.sessions) - 1, self.index + (1 if key == ord("n") else -1)))
                page_now = self.page
                self.open(self.sessions[at]["dir"])
                self.page = page_now
            else:
                self.scroll[self.page] = self._move(key, self.scroll[self.page], page, 10**9)


def start_screen(ui: FlightsUI) -> Optional[str]:
    """Run the curses part; returns the action to do in the normal terminal."""
    try:
        locale.setlocale(locale.LC_ALL, "")
        if "utf" not in locale.getpreferredencoding(False).lower():
            locale.setlocale(locale.LC_CTYPE, "C.UTF-8")  # charts and marks are not ASCII
    except locale.Error:
        pass
    os.environ.setdefault("ESCDELAY", "25")
    return curses.wrapper(ui.run)


def is_interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty() and os.environ.get("TERM", "dumb") != "dumb"
