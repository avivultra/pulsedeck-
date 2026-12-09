"""Load while the owner is away from the machine, and who caused it.

A Tk timer looks once a minute at how long the keyboard and mouse have been
untouched (GetLastInputInfo, microseconds). After `idle_minutes` without
input the user counts as away; from then on each minute adds the sampler's
per-program CPU to a tally. When input comes back and the CPU was above
`busy_percent` for at least `busy_minutes` in a row while away, PulseDeck:

* writes a line to today's spike report (who, how long, how much), and
* shows a corner card: "While you were away, Chrome used 30% for 9 h",
  listing programs that run with no visible window (a hidden or headless
  browser, a forgotten script), each with a "Close" button.

Nothing closes without the user's click, and the never-touched rules of
"Clean all" apply (system, servers, PulseDeck, protected chats, anything
with a window you can see). No thread between minutes; the one process
walk happens off the Tk thread when the card is built.
"""
from __future__ import annotations

import logging
import ntpath
import os
import time
from dataclasses import dataclass, field
from typing import Callable

from i18n import ANCHOR, JUSTIFY, SIDE, SIDE_END, bidi, ltr, tr

log = logging.getLogger(__name__)

TICK_SEC = 60
DEFAULTS = {"enabled": True, "idle_minutes": 10, "busy_percent": 25, "busy_minutes": 5}
BROWSERS = frozenset({"chrome.exe", "msedge.exe", "brave.exe", "firefox.exe", "opera.exe",
                      "vivaldi.exe", "chromium.exe"})
HIDDEN_MIN_CPU = 3.0        # % of the machine while away to be listed as a hidden culprit
TOP_N = 5
RESTORE_DELAY_SEC = 20      # after a restart, re-show an unanswered card once the sampler is warm
RESTORE_MAX_AGE_SEC = 12 * 3600


# ---------------------------------------------------------------- settings / input

def settings() -> dict:
    try:
        import config
        section = config.load_config().get("idle_watch", {})
    except Exception:
        log.debug("idle watch settings unavailable", exc_info=True)
        section = {}
    out = dict(DEFAULTS)
    for k, v in section.items():
        if k in out:
            out[k] = v
    return out


def seconds_since_input() -> float | None:
    """Seconds since the last keyboard or mouse input, or None off Windows."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

        info = LASTINPUTINFO(ctypes.sizeof(LASTINPUTINFO), 0)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return None
        now = ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF
        return ((now - info.dwTime) & 0xFFFFFFFF) / 1000.0     # wraps every 49.7 days
    except Exception:
        log.debug("GetLastInputInfo failed", exc_info=True)
        return None


def programs_now(sampler) -> tuple[float, dict[str, float]]:
    """(machine CPU %, {program: CPU %}) from the sampler's snapshot, every
    process of a program summed. Program names keep their case and '.exe'."""
    snap = sampler.snapshot() if sampler is not None else []
    by_name: dict[str, list] = {}
    for p in snap:
        row = by_name.setdefault(p.name.lower(), [p.name, 0.0])
        row[1] += p.cpu_percent
    programs = {name: cpu for name, cpu in by_name.values()}
    return sum(programs.values()), programs


# ---------------------------------------------------------------- the tally

@dataclass
class AwaySummary:
    started: float               # unix time the last input happened
    ended: float
    busy_seconds: float          # minutes above the threshold, in seconds
    longest_busy_seconds: float
    top: list[tuple[str, float]] = field(default_factory=list)   # (program, avg CPU % while busy)

    @property
    def away_seconds(self) -> float:
        return self.ended - self.started


class AwayTracker:
    """Pure bookkeeping, one call a minute; no Tk, no psutil."""

    def __init__(self, idle_sec: float, busy_percent: float, busy_sec: float,
                 tick_sec: float = TICK_SEC) -> None:
        self.idle_sec, self.busy_percent, self.busy_sec = idle_sec, busy_percent, busy_sec
        self.tick_sec = tick_sec
        self.away_since: float | None = None
        self._reset()

    def _reset(self) -> None:
        self.busy_ticks = 0
        self.streak = 0
        self.longest = 0
        self.sums: dict[str, float] = {}

    def update(self, now: float, idle_for: float | None, total_cpu: float,
               programs: dict[str, float]) -> AwaySummary | None:
        """Feed one minute. Returns a summary when the user comes back after
        an away period that held enough load; otherwise None."""
        if idle_for is None:
            return None
        if idle_for >= self.idle_sec:
            if self.away_since is None:
                self.away_since = now - idle_for
                self._reset()
            if total_cpu >= self.busy_percent:
                self.busy_ticks += 1
                self.streak += 1
                self.longest = max(self.longest, self.streak)
                for name, cpu in programs.items():
                    self.sums[name] = self.sums.get(name, 0.0) + cpu
            else:
                self.streak = 0
            return None
        if self.away_since is None:
            return None
        started, self.away_since = self.away_since, None
        if self.longest * self.tick_sec < self.busy_sec:
            return None
        ticks = max(1, self.busy_ticks)
        top = sorted(((n, s / ticks) for n, s in self.sums.items()), key=lambda r: r[1], reverse=True)
        return AwaySummary(started=started, ended=now - idle_for,
                           busy_seconds=self.busy_ticks * self.tick_sec,
                           longest_busy_seconds=self.longest * self.tick_sec,
                           top=[(n, round(c, 1)) for n, c in top[:TOP_N] if c >= 1.0])


# ---------------------------------------------------------------- texts

def fmt_duration(seconds: float) -> str:
    minutes = int(seconds // 60)
    if minutes < 60:
        return tr(f"{minutes} דק'", f"{minutes} min")
    h, m = divmod(minutes, 60)
    return tr(f"{h} שע' {m} דק'", f"{h} h {m} min") if m else tr(f"{h} שע'", f"{h} h")


def headline(s: AwaySummary) -> str:
    """Two short lines, each laid out on its own (see i18n.bidi)."""
    return "\n".join((
        bidi(tr("🌙 עומס בזמן שלא היית ליד המחשב", "🌙 Load while you were away")),
        bidi(tr(f"המעבד היה עמוס {fmt_duration(s.busy_seconds)} "
                f"מתוך {fmt_duration(s.away_seconds)}",
                f"The CPU was busy {fmt_duration(s.busy_seconds)} "
                f"of {fmt_duration(s.away_seconds)}"))))


def top_lines(s: AwaySummary) -> list[str]:
    return [bidi(tr(f"• {ltr(name)} — {cpu:.0f}% מהמעבד בממוצע",
                    f"• {name} — {cpu:.0f}% of the CPU on average"))
            for name, cpu in s.top]


def report_lines(s: AwaySummary, hidden: list) -> list[str]:
    """The spike-report entry: names and numbers only."""
    from datetime import datetime
    t0 = datetime.fromtimestamp(s.started).strftime("%H:%M")
    t1 = datetime.fromtimestamp(s.ended).strftime("%H:%M")
    lines = ["", tr(f"## 🌙 {t0}–{t1} — עומס בזמן שלא היית ליד המחשב",
                    f"## 🌙 {t0}–{t1} — load while you were away"), "",
             tr(f"- **המעבד מעל הסף:** {fmt_duration(s.busy_seconds)} "
                f"(הרצף הארוך: {fmt_duration(s.longest_busy_seconds)})",
                f"- **CPU above the threshold:** {fmt_duration(s.busy_seconds)} "
                f"(longest run: {fmt_duration(s.longest_busy_seconds)})"), ""]
    lines += [f"{i}. `{name}` — {cpu:.1f}%" for i, (name, cpu) in enumerate(s.top, 1)]
    if hidden:
        lines += ["", tr("**רצים בלי חלון גלוי:** ", "**Running with no visible window:** ")
                  + ", ".join(f"`{t.name}`" for t in hidden)]
    lines += ["", "---"]
    return lines


def write_report(s: AwaySummary, hidden: list, spikes_dir=None) -> None:
    from datetime import datetime
    from pathlib import Path
    if spikes_dir is None:
        from metric_history import DEFAULT_SPIKES_DIR as spikes_dir
    d = Path(spikes_dir)
    d.mkdir(parents=True, exist_ok=True)
    with (d / f"spikes-{datetime.now():%Y-%m-%d}.md").open("a", encoding="utf-8") as f:
        f.write("\n".join(report_lines(s, hidden)) + "\n")


# ---------------------------------------------------------------- hidden culprits

def hidden_targets(culprits: dict[str, float], *, sampler=None) -> list:
    """Programs that ran with no visible window while the user was away:
    every browser without a window (or started --headless), and any other
    program that held at least HIDDEN_MIN_CPU % while away. Same protections
    as "Clean all". A non-browser that listens on a port is a server and is
    skipped. A runtime (node, python …) is offered only when it was busy,
    its command line is readable (an elevated helper's is not), it is not
    a Claude Code process, and it holds no live connection: a bot or a
    bridge talks to the network, a forgotten loop does not. Blocking (a
    process walk): call it off the Tk thread."""
    import psutil

    import quiet_sessions
    from alerts import PROTECTED_NAMES
    from claude_sessions import is_claude_code
    from ghost_sweeper import INTERESTING_NAMES, NEVER_REPORT, _is_current_user, protected_dir_of
    from idle_cleanup import (KEEP_NAMES, CleanupTarget, _ancestor_pids, _read_or_blank,
                              _self_and_ancestors, _windows_dir, visible_window_pids)
    try:
        from pulsedeck_mcp import _server_dirs
        server_dirs = _server_dirs()
    except Exception:
        server_dirs = ()

    busy = {n.lower(): c for n, c in culprits.items()}
    rules = quiet_sessions.protection()
    skip = NEVER_REPORT | PROTECTED_NAMES | KEEP_NAMES
    exclude = _self_and_ancestors()
    windowed = visible_window_pids()
    listening: set[int] = set()
    talking: set[int] = set()
    try:
        for c in psutil.net_connections(kind="inet"):
            if c.pid and c.status == psutil.CONN_LISTEN:
                listening.add(c.pid)
            elif c.pid and c.status == psutil.CONN_ESTABLISHED:
                talking.add(c.pid)
    except (psutil.AccessDenied, OSError):
        log.debug("net_connections unavailable", exc_info=True)
    win_dir = _windows_dir()
    out = []
    for proc in psutil.process_iter(["pid", "name"]):
        low = (proc.info["name"] or "").lower()
        if not low or low in skip or proc.pid in exclude:
            continue
        try:
            parent = proc.parent()
            if parent is not None and parent.name().lower() == low:
                continue                      # judged with its family's root
            cmdline = _read_or_blank(proc, "cmdline")
            headless = "--headless" in cmdline
            if not (low in BROWSERS or headless or busy.get(low, 0.0) >= HIDDEN_MIN_CPU):
                continue
            runtime = low in INTERESTING_NAMES and not headless
            if runtime and not cmdline:
                continue                      # unreadable: elevated or not ours
            exe_raw = proc.exe() or ""
            if is_claude_code(proc.info["name"], exe_raw, cmdline):
                continue
            family = [proc] + [c for c in proc.children(recursive=True) if c.name().lower() == low]
            members = tuple(m.pid for m in family)
            own_window = any(m in windowed for m in members)
            if not own_window and any(p in windowed for p in _ancestor_pids(proc.pid)):
                continue                      # started from an open terminal or editor
            if own_window and busy.get(low, 0.0) < HIDDEN_MIN_CPU:
                continue                      # open in a window and not the culprit
            if low not in BROWSERS and not headless and any(m in listening for m in members):
                continue
            if runtime and any(m in talking for m in members):
                continue
            if not _is_current_user(proc.username()):
                continue
            exe = ntpath.normcase(exe_raw)
            if not exe or exe.startswith(win_dir):
                continue
            cwd = _read_or_blank(proc, "cwd")
            if protected_dir_of(cwd, cmdline, server_dirs):
                continue
            if quiet_sessions.guarded(proc.pid, cwd, cmdline, rules):
                continue
            rss = sum(m.memory_info().rss for m in family)
            create_time = proc.create_time()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        why = (tr("פתוח בחלון שאתה רואה", "open in a window you can see") if own_window
               else tr("דפדפן במצב נסתר (headless)", "headless browser") if headless
               else tr("דפדפן בלי חלון גלוי", "browser with no visible window") if low in BROWSERS
               else tr("סקריפט שרץ בלי חלון גלוי", "script running with no visible window")
               if runtime
               else tr("רץ בלי חלון גלוי", "running with no visible window"))
        cpu = busy.get(low)
        if cpu:
            why += tr(f" · {cpu:.0f}% מהמעבד בזמן שלא היית", f" · {cpu:.0f}% CPU while you were away")
        out.append(CleanupTarget(pid=proc.pid, name=proc.info["name"], create_time=create_time,
                                 rss_bytes=rss, kind="windowed" if own_window else "hidden",
                                 detail=why, member_pids=members,
                                 cwd=cwd, cmdline=cmdline))
    out.sort(key=lambda t: (busy.get(t.name.lower(), 0.0), t.rss_bytes), reverse=True)
    return out


def verify_hidden(targets: list) -> tuple[list, list]:
    """Right before closing: still the same process, and (for a hidden one)
    still no window. A windowed one was confirmed in a dialog instead."""
    import psutil
    from idle_cleanup import _ancestor_pids, visible_window_pids
    windowed = visible_window_pids()
    ok, skipped = [], []
    for t in targets:
        try:
            if abs(psutil.Process(t.pid).create_time() - t.create_time) > 1.0:
                raise psutil.NoSuchProcess(t.pid)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            skipped.append((t, tr("כבר לא רץ", "no longer running")))
            continue
        if t.kind != "windowed" and any(p in windowed for p in (*t.member_pids,
                                                                  *_ancestor_pids(t.pid))):
            skipped.append((t, tr("נפתח לו חלון", "it opened a window")))
            continue
        ok.append(t)
    return ok, skipped


def outcome_text(result) -> str:
    if isinstance(result, BaseException):
        return tr(f"הסגירה נכשלה: {result}", f"Closing failed: {result}")
    closed, skipped = result
    done = sum(o in ("closed", "already_gone") for _t, o in closed)
    failed = len(closed) - done
    parts = [tr(f"✓ נסגרו {done}", f"✓ Closed {done}")]
    if skipped:
        parts.append(tr(f"⏸ {len(skipped)} לא נסגרו: " + ", ".join(w for _t, w in skipped),
                        f"⏸ {len(skipped)} not closed: " + ", ".join(w for _t, w in skipped)))
    if failed:
        parts.append(tr(f"✕ {failed} מוגנים או בלי הרשאה", f"✕ {failed} protected or no access"))
    return "\n".join(parts)


def bring_to_front(pids) -> bool:
    """Restore and raise the first visible titled window of these processes."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        wanted = set(pids)
        found: list[int] = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _cb(hwnd, _l):
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if (pid.value in wanted and user32.IsWindowVisible(hwnd)
                    and user32.GetWindowTextLengthW(hwnd) > 0):
                found.append(hwnd)
                return False
            return True

        user32.EnumWindows(_cb, 0)
        if not found:
            return False
        user32.ShowWindow(found[0], 9)          # SW_RESTORE
        user32.SetForegroundWindow(found[0])
        return True
    except Exception:
        log.debug("Could not raise the window", exc_info=True)
        return False


def _confirm_windowed(parent, t) -> bool:
    from tkinter import messagebox
    return messagebox.askyesno(
        tr("לסגור תוכנה עם חלון פתוח?", "Close a program with an open window?"),
        tr(f"ל-{t.name} יש חלון פתוח.\nלסגור אותו? מה שלא נשמר בו ייסגר "
           f"(Chrome מציע לשחזר את הטאבים בפתיחה הבאה).",
           f"{t.name} has an open window.\nClose it? Anything unsaved in it is lost "
           f"(Chrome offers to restore the tabs next time)."),
        parent=parent)


def _default_close(targets):
    from idle_cleanup import close_targets
    return close_targets(targets)


# ---------------------------------------------------------------- the card

class AwayCard:
    """Corner card shown when the user is back. Only *asks*; every close is
    a click (per row, or "Close all")."""

    def __init__(self, root, summary: AwaySummary, hidden: list, *, verify=verify_hidden,
                 closer=_default_close, on_gone: Callable[[], object] = lambda: None,
                 area: tuple[int, int, int, int] | None = None,
                 confirm=_confirm_windowed, raise_window=bring_to_front) -> None:
        import tkinter as tk

        from cleanup_offer import _mb, _screen_area
        from ghost_panel import BAD, BG, BORDER, CLEAN, DIM, FG, PANEL, PANEL_HI, WARN_FG

        self.root, self.summary, self.hidden = root, summary, list(hidden)
        self._verify, self._closer, self._on_gone = verify, closer, on_gone
        self._confirm, self._raise = confirm, raise_window
        self.gone = False
        self.closed: set[int] = set()

        win = self.win = tk.Toplevel(root)
        win.withdraw()
        win.overrideredirect(True)
        try:
            win.attributes("-topmost", True)
        except tk.TclError:
            pass
        win.configure(bg=BORDER)
        frame = tk.Frame(win, bg=BG, padx=14, pady=10)
        frame.pack(fill="both", expand=True, padx=1, pady=1)

        top = tk.Frame(frame, bg=BG)
        top.pack(fill="x")
        x = tk.Label(top, text="✕", bg=BG, fg=DIM, font=("Segoe UI", 10), cursor="hand2")
        x.pack(side=SIDE_END())
        x.bind("<Button-1>", lambda _e: self.dismiss())
        tk.Label(top, text=headline(summary), bg=BG, fg=WARN_FG, font=("Segoe UI", 11, "bold"),
                 anchor=ANCHOR(), justify=JUSTIFY()).pack(side=SIDE(), fill="x")

        tk.Label(frame, text=bidi(tr("מי העמיס", "Who caused it")), bg=BG, fg=DIM,
                 font=("Segoe UI", 9), anchor=ANCHOR()).pack(fill="x", pady=(6, 0))
        for line in top_lines(summary):
            tk.Label(frame, text=line, bg=BG, fg=FG, font=("Segoe UI", 9),
                     anchor=ANCHOR(), justify=JUSTIFY()).pack(fill="x")

        self.rows: dict[int, tuple] = {}
        self.windowed = [t for t in self.hidden if t.kind == "windowed"]
        self.hidden = [t for t in self.hidden if t.kind != "windowed"]
        sections = ((self.hidden, tr("רצים בלי חלון שאתה רואה — אפשר לסגור",
                                     "Running with no window you can see — can be closed")),
                    (self.windowed, tr("פתוחים בחלון ועמוסים", "Open in a window and busy")))
        for group, title in sections:
            if not group:
                continue
            tk.Label(frame, text=bidi(title), bg=BG, fg=CLEAN, font=("Segoe UI", 9, "bold"),
                     anchor=ANCHOR()).pack(fill="x", pady=(8, 2))
            for t in group:
                row = tk.Frame(frame, bg=PANEL_HI, padx=8, pady=4)
                row.pack(fill="x", pady=1)
                btn = tk.Button(row, text=tr("סגור", "Close"), bg=BAD, fg="white", relief="flat",
                                bd=0, font=("Segoe UI", 8, "bold"), cursor="hand2", padx=8,
                                activebackground=BAD, activeforeground="white",
                                command=lambda t=t: self.close_one(t))
                btn.pack(side=SIDE_END())
                if t.kind == "windowed":
                    tk.Button(row, text=tr("הצג", "Show"), bg=PANEL, fg=FG, relief="flat", bd=0,
                              font=("Segoe UI", 8), cursor="hand2", padx=8,
                              activebackground=PANEL,
                              command=lambda t=t: self.show(t)).pack(side=SIDE_END(), padx=4)
                text = bidi(f"{ltr(t.name)} · {_mb(t.rss_bytes)}") + "\n" + bidi(t.detail)
                lbl = tk.Label(row, text=text, bg=PANEL_HI, fg=FG, font=("Segoe UI", 8),
                               anchor=ANCHOR(), justify=JUSTIFY())
                lbl.pack(side=SIDE(), fill="x")
                self.rows[t.pid] = (btn, lbl)

        self.status = tk.StringVar(value="\n".join((
            bidi(tr("שום דבר לא נסגר בלי לחיצה שלך.", "Nothing closes without your click.")),
            bidi(tr("לפני הסגירה נבדק שוב שאין לו חלון גלוי.",
                    "Each one is checked again for a window first."))))
            if self.hidden else "")
        tk.Label(frame, textvariable=self.status, bg=BG, fg=DIM, font=("Segoe UI", 8),
                 anchor=ANCHOR(), justify=JUSTIFY(), wraplength=360).pack(fill="x", pady=(6, 0))

        btns = tk.Frame(frame, bg=BG)
        btns.pack(fill="x", pady=(8, 0))
        pad = (0, 6) if SIDE() == "left" else (6, 0)
        self.close_all_btn = None
        if len(self.hidden) > 1:
            self.close_all_btn = tk.Button(btns, text=tr("סגור את כולם", "Close them all"),
                                           command=self.close_all, bg=BAD, fg="white",
                                           relief="flat", bd=0, font=("Segoe UI", 9, "bold"),
                                           cursor="hand2", padx=10, pady=4,
                                           activebackground=BAD, activeforeground="white")
            self.close_all_btn.pack(side=SIDE(), padx=pad)
        self.ok_btn = tk.Button(btns, text=tr("הבנתי", "Got it"), command=self.dismiss,
                                bg=PANEL, fg=FG, relief="flat", bd=0, font=("Segoe UI", 9),
                                cursor="hand2", padx=10, pady=4, activebackground=PANEL)
        self.ok_btn.pack(side=SIDE(), padx=pad)

        win.update_idletasks()
        w, h = win.winfo_reqwidth(), win.winfo_reqheight()
        left, top_y, right, bottom = area or _screen_area(root)
        win.geometry(f"+{max(left, right - w - 16)}+{max(top_y, bottom - h - 16)}")
        win.deiconify()

    def _run(self, targets: list) -> None:
        from ghost_panel import _run_in_background
        for t in targets:
            btn, _lbl = self.rows[t.pid]
            btn.config(state="disabled", text="…")
        if self.close_all_btn is not None:
            self.close_all_btn.config(state="disabled")

        def work():
            ok, skipped = self._verify(targets)
            return self._closer(ok), skipped

        _run_in_background(self.win, work, self._show_outcome)

    def close_one(self, t) -> None:
        """The user pressed "Close" on one row. A program with an open window
        asks once more: closing it loses what is open in it."""
        if t.kind == "windowed" and not self._confirm(self.win, t):
            return
        self._run([t])

    def show(self, t) -> None:
        """The user pressed "Show": raise its window, close nothing."""
        self._raise(t.member_pids or (t.pid,))

    def close_all(self) -> None:
        """The user pressed "Close them all": the windowless ones only. A
        program with a window is closed from its own row."""
        self._run([t for t in self.hidden if t.pid not in self.closed])

    def _show_outcome(self, result) -> None:
        if self.gone:
            return
        self.status.set(outcome_text(result))
        if isinstance(result, BaseException):
            return
        closed, skipped = result
        for t, outcome in closed:
            btn, lbl = self.rows[t.pid]
            if outcome in ("closed", "already_gone"):
                self.closed.add(t.pid)
                btn.config(text="✓", state="disabled")
            else:
                btn.config(text="✕", state="disabled")
        for t, _why in skipped:
            btn, _lbl = self.rows[t.pid]
            btn.config(text="⏸", state="disabled")

    def dismiss(self) -> None:
        if self.gone:
            return
        self.gone = True
        try:
            self.win.destroy()
        except Exception:
            pass
        self._on_gone()


# ---------------------------------------------------------------- the timer

class IdleWatch:
    """One Tk timer a minute. Reads the idle time (microseconds) always; sums
    the sampler's snapshot only while the user is away."""

    def __init__(self, root, *, idle_reader=seconds_since_input, sampler_getter=None,
                 card=AwayCard, find_hidden=hidden_targets, report=write_report,
                 tick_sec: float = TICK_SEC, clock=time.time, pending_path=None,
                 restore_delay: float = RESTORE_DELAY_SEC) -> None:
        if sampler_getter is None:
            from process_monitor import peek_default_sampler as sampler_getter
        self.root, self._idle, self._sampler = root, idle_reader, sampler_getter
        self._card, self._find_hidden, self._report = card, find_hidden, report
        self.tick_sec, self._clock = tick_sec, clock
        cfg = settings()
        self.enabled = bool(cfg["enabled"])
        self.tracker = AwayTracker(float(cfg["idle_minutes"]) * 60, float(cfg["busy_percent"]),
                                   float(cfg["busy_minutes"]) * 60, tick_sec)
        self.current = None
        if pending_path is None:
            from metric_history import DEFAULT_SPIKES_DIR
            pending_path = DEFAULT_SPIKES_DIR.parent / "away_card.json"
        self.pending_path = pending_path
        self._job = root.after(int(tick_sec * 1000), self.tick)
        self._restore_job = root.after(int(restore_delay * 1000), self.restore)

    def tick(self) -> None:
        self._job = self.root.after(int(self.tick_sec * 1000), self.tick)
        if not self.enabled:
            return
        try:
            idle_for = self._idle()
            away = idle_for is not None and idle_for >= self.tracker.idle_sec
            total, programs = programs_now(self._sampler()) if away else (0.0, {})
            summary = self.tracker.update(self._clock(), idle_for, total, programs)
        except Exception:
            log.exception("Idle watch tick failed")
            return
        if summary is not None:
            self._back(summary)

    def _back(self, summary: AwaySummary, *, report: bool = True) -> None:
        from ghost_panel import _run_in_background
        culprits = dict(summary.top)

        def work():
            hidden = self._find_hidden(culprits)
            if report:
                try:
                    self._report(summary, hidden)
                except Exception:
                    log.exception("Could not write the away entry")
            return hidden

        def done(result) -> None:
            hidden = [] if isinstance(result, BaseException) else result
            if self.current is not None and not self.current.gone:
                self.current.dismiss()
            self._save_pending(summary)
            self.current = self._card(self.root, summary, hidden, on_gone=self._clear_pending)

        _run_in_background(self.root, work, done)

    # An unanswered card survives a restart: names and numbers, kept locally.
    def _save_pending(self, summary: AwaySummary) -> None:
        import json
        try:
            self.pending_path.write_text(json.dumps({
                "started": summary.started, "ended": summary.ended,
                "busy_seconds": summary.busy_seconds,
                "longest_busy_seconds": summary.longest_busy_seconds,
                "top": summary.top}), encoding="utf-8")
        except OSError:
            log.debug("Could not remember the away card", exc_info=True)

    def _clear_pending(self) -> None:
        try:
            self.pending_path.unlink()
        except OSError:
            pass

    def restore(self) -> None:
        """At start: re-show the card PulseDeck was showing when it stopped,
        if it is recent. The hidden list is found again, not trusted from disk."""
        import json
        try:
            raw = json.loads(self.pending_path.read_text(encoding="utf-8"))
            summary = AwaySummary(started=float(raw["started"]), ended=float(raw["ended"]),
                                  busy_seconds=float(raw["busy_seconds"]),
                                  longest_busy_seconds=float(raw["longest_busy_seconds"]),
                                  top=[(str(n), float(c)) for n, c in raw["top"]])
        except (OSError, ValueError, KeyError, TypeError):
            return
        if not self.enabled or self._clock() - summary.ended > RESTORE_MAX_AGE_SEC:
            self._clear_pending()
            return
        self._back(summary, report=False)

    def stop(self) -> None:
        for job in (self._job, self._restore_job):
            try:
                self.root.after_cancel(job)
            except Exception:
                pass


def start(root) -> IdleWatch:
    return IdleWatch(root)
