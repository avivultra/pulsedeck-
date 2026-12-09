"""Load while the owner is away. Nothing real is closed or walked: the
process table, the window list, the verify step and the closer are fakes."""
from __future__ import annotations

import sys
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import idle_watch  # noqa: E402
from idle_cleanup import MIB, CleanupTarget  # noqa: E402
from idle_watch import AwaySummary, AwayTracker  # noqa: E402


def T(pid, name="chrome.exe", detail="browser with no visible window", members=(), kind="hidden"):
    return CleanupTarget(pid=pid, name=name, create_time=1.0, rss_bytes=300 * MIB, kind=kind,
                         detail=detail, member_pids=tuple(members) or (pid,))


def summary(**kw):
    base = dict(started=1000.0, ended=1000.0 + 9 * 3600, busy_seconds=8 * 3600,
                longest_busy_seconds=5 * 3600, top=[("chrome.exe", 30.2), ("dwm.exe", 8.0)])
    base.update(kw)
    return AwaySummary(**base)


# ---------------------------------------------------------------- the tally

class Tracker(unittest.TestCase):
    def setUp(self):
        self.t = AwayTracker(idle_sec=600, busy_percent=25, busy_sec=300, tick_sec=60)

    def feed(self, minutes, idle_start, cpu, programs, now0=10_000):
        out = None
        for i in range(minutes):
            out = self.t.update(now0 + i * 60, idle_start + i * 60, cpu, programs) or out
        return out

    def test_busy_while_away_is_reported_on_return(self):
        self.assertIsNone(self.feed(8, 600, 40, {"chrome.exe": 30, "dwm.exe": 8, "x.exe": 0.2}))
        back = self.t.update(20_000, 2, 10, {})
        self.assertIsNotNone(back)
        self.assertEqual(back.busy_seconds, 8 * 60)
        self.assertEqual(back.longest_busy_seconds, 8 * 60)
        self.assertEqual(back.top, [("chrome.exe", 30.0), ("dwm.exe", 8.0)])   # <1 % dropped
        self.assertAlmostEqual(back.started, 10_000 - 600)
        self.assertAlmostEqual(back.ended, 20_000 - 2)

    def test_quiet_or_short_load_is_not_reported(self):
        self.feed(30, 600, 5, {"chrome.exe": 5})          # away but quiet
        self.assertIsNone(self.t.update(50_000, 1, 5, {}))
        self.feed(4, 600, 90, {"chrome.exe": 80})         # 4 busy minutes < 5
        self.assertIsNone(self.t.update(60_000, 1, 5, {}))

    def test_busy_minutes_must_be_in_a_row(self):
        for i in range(12):                               # busy, quiet, busy, quiet …
            self.t.update(10_000 + i * 60, 600 + i * 60, 90 if i % 2 == 0 else 5, {"a.exe": 80})
        self.assertIsNone(self.t.update(30_000, 1, 5, {}))

    def test_load_while_the_user_works_is_ignored(self):
        for i in range(30):                               # input every few seconds
            self.t.update(10_000 + i * 60, 5, 95, {"chrome.exe": 90})
        self.assertIsNone(self.t.update(50_000, 1, 95, {}))

    def test_no_idle_reading_changes_nothing(self):
        self.assertIsNone(self.t.update(1, None, 99, {"a.exe": 99}))
        self.assertIsNone(self.t.away_since)

    def test_a_new_away_period_starts_clean(self):
        self.feed(8, 600, 40, {"chrome.exe": 30})
        self.t.update(20_000, 2, 10, {})
        self.feed(8, 600, 40, {"node.exe": 30}, now0=30_000)
        back = self.t.update(40_000, 2, 10, {})
        self.assertEqual([n for n, _c in back.top], ["node.exe"])


class Helpers(unittest.TestCase):
    def test_programs_are_summed_across_processes(self):
        from process_monitor import ProcessInfo

        def p(pid, name, cpu):
            return ProcessInfo(pid=pid, name=name, cpu_percent=cpu, cpu_percent_raw=cpu,
                               rss_bytes=1, process_uptime_seconds=1, last_active_seconds_ago=0)
        s = mock.Mock()
        s.snapshot.return_value = [p(1, "chrome.exe", 10), p(2, "Chrome.exe", 5), p(3, "a.exe", 1)]
        total, programs = idle_watch.programs_now(s)
        self.assertEqual(total, 16)
        self.assertEqual(programs, {"chrome.exe": 15, "a.exe": 1})
        self.assertEqual(idle_watch.programs_now(None), (0, {}))

    @unittest.skipUnless(sys.platform == "win32", "Windows API")
    def test_input_idle_time_reads(self):
        v = idle_watch.seconds_since_input()
        self.assertIsInstance(v, float)
        self.assertGreaterEqual(v, 0)

    def test_report_entry_names_and_numbers_only(self):
        s = summary()
        lines = "\n".join(idle_watch.report_lines(s, [T(5)]))
        self.assertIn("1. `chrome.exe` — 30.2%", lines)
        self.assertIn("`chrome.exe`", lines.split("\n")[-3])
        with tempfile.TemporaryDirectory() as d:
            idle_watch.write_report(s, [], d)
            idle_watch.write_report(s, [], d)
            text = next(Path(d).glob("spikes-*.md")).read_text(encoding="utf-8")
        self.assertEqual(text.count("## 🌙"), 2)

    def test_settings_default_and_override(self):
        with mock.patch("config.load_config", return_value={"idle_watch": {"busy_percent": 40,
                                                                           "junk": 1}}):
            cfg = idle_watch.settings()
        self.assertEqual(cfg["busy_percent"], 40)
        self.assertEqual(cfg["idle_minutes"], 10)
        self.assertNotIn("junk", cfg)


# ---------------------------------------------------------------- hidden culprits

class FakeProc:
    def __init__(self, pid, name, *, parent=None, exe=r"C:\Apps\x.exe", cmd="", user="me",
                 rss=100 * MIB, kids=()):
        self.pid, self._name, self._parent = pid, name, parent
        self._exe, self._cmd, self._user, self._rss = exe, cmd, user, rss
        self.kids = list(kids)
        self.info = {"pid": pid, "name": name}

    def name(self): return self._name
    def parent(self): return self._parent
    def children(self, recursive=False): return self.kids
    def username(self): return self._user
    def exe(self): return self._exe
    def cmdline(self): return self._cmd.split()
    def cwd(self): return r"D:\work"
    def create_time(self): return 1.0
    def memory_info(self): return mock.Mock(rss=self._rss)


class Hidden(unittest.TestCase):
    def run_with(self, procs, culprits, windowed=(), listening=(), talking=(), ancestors=None):
        import psutil
        import quiet_sessions
        conns = ([mock.Mock(pid=p, status=psutil.CONN_LISTEN) for p in listening]
                 + [mock.Mock(pid=p, status=psutil.CONN_ESTABLISHED) for p in talking])
        with mock.patch("psutil.process_iter", return_value=procs), \
             mock.patch("psutil.net_connections", return_value=conns), \
             mock.patch("idle_cleanup.visible_window_pids", return_value=set(windowed)), \
             mock.patch("idle_cleanup._self_and_ancestors", return_value={1}), \
             mock.patch("idle_cleanup._ancestor_pids",
                        side_effect=lambda pid: (ancestors or {}).get(pid, [])), \
             mock.patch("idle_cleanup._windows_dir", return_value="c:\\windows\\"), \
             mock.patch("ghost_sweeper._is_current_user", side_effect=lambda u: u == "me"), \
             mock.patch("pulsedeck_mcp._server_dirs", return_value=()), \
             mock.patch.object(quiet_sessions, "protection", return_value=None), \
             mock.patch.object(quiet_sessions, "guarded", return_value=False):
            return idle_watch.hidden_targets(culprits)

    def test_finds_hidden_browsers_and_busy_windowless_programs(self):
        chrome = FakeProc(10, "chrome.exe")
        renderer = FakeProc(11, "chrome.exe", parent=chrome)
        chrome.kids = [renderer]
        headless = FakeProc(20, "msedge.exe", cmd="msedge.exe --headless=new")
        app = FakeProc(30, "helper.exe")
        lazy = FakeProc(31, "quiet.exe")
        server = FakeProc(33, "server.exe")               # listens on a port
        got = self.run_with([chrome, renderer, headless, app, lazy, server],
                            {"chrome.exe": 30.0, "helper.exe": 12.0, "quiet.exe": 1.0,
                             "server.exe": 40.0}, listening={33})
        names = [t.name for t in got]
        self.assertEqual(names, ["chrome.exe", "helper.exe", "msedge.exe"])   # busiest first
        self.assertEqual(got[0].member_pids, (10, 11))
        self.assertIn("headless", got[2].detail.lower())
        self.assertTrue(all(t.kind == "hidden" for t in got))

    def test_a_busy_forgotten_script_is_offered_but_bots_and_helpers_are_not(self):
        loop = FakeProc(40, "node.exe", cmd="node loop.js")
        bot = FakeProc(41, "python.exe", cmd="python bot.py")              # talks to the network
        elevated = FakeProc(42, "pythonw.exe", cmd="")                     # cmdline unreadable
        quiet = FakeProc(43, "deno.exe", cmd="deno run x.ts")              # not busy
        chat = FakeProc(44, "claude.exe", cmd="claude --resume abc", exe=r"C:\Apps\claude-code\claude.exe")
        got = self.run_with([loop, bot, elevated, quiet, chat],
                            {"node.exe": 20.0, "python.exe": 30.0, "pythonw.exe": 40.0,
                             "deno.exe": 1.0, "claude.exe": 25.0}, talking={41})
        self.assertEqual([t.name for t in got], ["node.exe"])
        self.assertIn(idle_watch.tr("סקריפט", "script"), got[0].detail)

    def test_never_offers_what_the_user_can_see_or_must_keep(self):
        seen = FakeProc(10, "chrome.exe")
        system = FakeProc(20, "busy.exe", exe=r"C:\Windows\System32\busy.exe")
        other_user = FakeProc(30, "node.exe", user="SYSTEM")
        me = FakeProc(1, "pythonw.exe")
        guard = FakeProc(40, "MsMpEng.exe")
        got = self.run_with([seen, system, other_user, me, guard],
                            {"busy.exe": 50, "node.exe": 50, "pythonw.exe": 50, "MsMpEng.exe": 50},
                            windowed={10})
        self.assertEqual(got, [])


class VerifyHidden(unittest.TestCase):
    def test_a_window_or_a_new_process_cancels_the_close(self):
        alive = mock.Mock()
        alive.create_time.return_value = 1.0
        reborn = mock.Mock()
        reborn.create_time.return_value = 99.0
        procs = {1: alive, 2: alive, 3: reborn}
        with mock.patch("psutil.Process", side_effect=lambda pid: procs[pid]), \
             mock.patch("idle_cleanup.visible_window_pids", return_value={2}), \
             mock.patch("idle_cleanup._ancestor_pids", return_value=[]):
            ok, skipped = idle_watch.verify_hidden([T(1), T(2), T(3)])
        self.assertEqual([t.pid for t in ok], [1])
        self.assertEqual([t.pid for t, _w in skipped], [2, 3])


# ---------------------------------------------------------------- Tk

class _TkTest(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as e:
            self.skipTest(f"no display: {e}")
        self.root.withdraw()
        self.addCleanup(self.root.destroy)

    def wait_for(self, cond, timeout=5.0):
        import time
        end = time.time() + timeout
        while not cond() and time.time() < end:
            self.root.update()
            time.sleep(0.02)
        self.assertTrue(cond())


AREA = (0, 0, 1920, 1040)


class Card(_TkTest):
    def make(self, hidden, **kw):
        self.verified, self.closed = [], []

        def verify(ts):
            self.verified.append([t.pid for t in ts])
            return list(ts), []

        def closer(ts):
            self.closed.append([t.pid for t in ts])
            return [(t, "closed") for t in ts]
        return idle_watch.AwayCard(self.root, summary(), hidden, verify=verify, closer=closer,
                                   area=AREA, **kw)

    def test_showing_the_card_closes_nothing(self):
        card = self.make([T(1), T(2, name="node.exe")])
        self.root.update()
        self.assertEqual(self.closed, [])
        self.assertTrue(card.win.winfo_ismapped())
        card.dismiss()
        self.assertEqual(self.closed, [])

    def test_close_one_verifies_and_closes_only_that_row(self):
        card = self.make([T(1), T(2, name="node.exe")])
        card.close_one(card.hidden[1])
        self.wait_for(lambda: card.closed)
        self.assertEqual(self.verified, [[2]])
        self.assertEqual(self.closed, [[2]])
        self.assertEqual(card.closed, {2})

    def test_close_all_skips_what_is_already_closed(self):
        card = self.make([T(1), T(2, name="node.exe")])
        card.close_one(card.hidden[0])
        self.wait_for(lambda: card.closed)
        card.close_all()
        self.wait_for(lambda: len(self.closed) == 2)
        self.assertEqual(self.closed, [[1], [2]])

    def test_no_hidden_programs_means_no_close_buttons(self):
        card = self.make([])
        self.assertEqual(card.rows, {})
        self.assertIsNone(card.close_all_btn)


class Watch(_TkTest):
    def test_return_after_busy_absence_shows_one_card_and_closes_nothing(self):
        idle = iter([700, 760, 820, 880, 940, 1000, 3])
        clock = iter(range(10_000, 20_000, 60))
        sampler = mock.Mock()
        sampler.snapshot.return_value = []
        cards, asked, reports = [], [], []
        patcher = mock.patch("idle_cleanup.close_targets")
        closer = patcher.start()
        self.addCleanup(patcher.stop)

        gone_hooks = []

        def card(root, s, hidden, on_gone=None):
            c = mock.Mock(gone=False)
            cards.append((s, hidden))
            gone_hooks.append(on_gone)
            return c

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        pending = Path(tmp.name) / "away_card.json"

        with mock.patch.object(idle_watch, "programs_now",
                               return_value=(40.0, {"chrome.exe": 33.0})):
            w = idle_watch.IdleWatch(self.root, idle_reader=lambda: next(idle),
                                     sampler_getter=lambda: sampler, card=card,
                                     find_hidden=lambda c: asked.append(c) or [T(9)],
                                     report=lambda s, h: reports.append(h),
                                     tick_sec=3600, clock=lambda: next(clock),
                                     pending_path=pending, restore_delay=3600)
            self.addCleanup(w.stop)
            w.enabled = True
            for _ in range(7):
                w.tick()
        self.wait_for(lambda: cards)
        self.assertTrue(pending.exists())                 # an unanswered card is remembered
        gone_hooks[0]()
        self.assertFalse(pending.exists())                # answered: forgotten
        self.assertEqual(len(cards), 1)
        self.assertEqual(asked, [{"chrome.exe": 33.0}])
        self.assertEqual(len(reports), 1)
        self.assertEqual([t.pid for t in cards[0][1]], [9])
        self.root.update()
        closer.assert_not_called()

    def test_switched_off_reads_nothing(self):
        reader = mock.Mock(return_value=9999)
        with tempfile.TemporaryDirectory() as d:
            w = idle_watch.IdleWatch(self.root, idle_reader=reader, sampler_getter=lambda: None,
                                     tick_sec=3600, pending_path=Path(d) / "p.json",
                                     restore_delay=3600)
        self.addCleanup(w.stop)
        w.enabled = False
        w.tick()
        reader.assert_not_called()


class Restore(_TkTest):
    def make(self, raw, now):
        cards, reports = [], []
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        pending = Path(tmp.name) / "away_card.json"
        if raw is not None:
            import json
            pending.write_text(json.dumps(raw), encoding="utf-8")
        w = idle_watch.IdleWatch(self.root, idle_reader=lambda: 0, sampler_getter=lambda: None,
                                 card=lambda r, s, h, on_gone=None: cards.append((s, h)) or mock.Mock(gone=False),
                                 find_hidden=lambda c: [T(4)], report=lambda s, h: reports.append(s),
                                 tick_sec=3600, clock=lambda: now, pending_path=pending,
                                 restore_delay=3600)
        self.addCleanup(w.stop)
        return w, cards, reports, pending

    RAW = {"started": 1000.0, "ended": 5000.0, "busy_seconds": 600.0,
           "longest_busy_seconds": 600.0, "top": [["chrome.exe", 25.0]]}

    def test_an_unanswered_card_comes_back_after_a_restart_without_a_second_report(self):
        w, cards, reports, pending = self.make(self.RAW, now=6000.0)
        w.restore()
        self.wait_for(lambda: cards)
        self.assertEqual(cards[0][0].top, [("chrome.exe", 25.0)])
        self.assertEqual([t.pid for t in cards[0][1]], [4])   # found again, not read from disk
        self.assertEqual(reports, [])

    def test_an_old_or_broken_note_is_dropped(self):
        w, cards, _r, pending = self.make(self.RAW, now=5000.0 + idle_watch.RESTORE_MAX_AGE_SEC + 1)
        w.restore()
        self.root.update()
        self.assertEqual(cards, [])
        self.assertFalse(pending.exists())
        w, cards, _r, pending = self.make({"started": "x"}, now=6000.0)
        w.restore()
        self.root.update()
        self.assertEqual(cards, [])


class Windowed(_TkTest):
    def test_busy_program_with_a_window_gets_show_and_a_confirmed_close(self):
        verified, closed, raised, asked = [], [], [], []
        win_t = T(7, detail="open in a window", kind="windowed")
        answers = iter([False, True])
        card = idle_watch.AwayCard(
            self.root, summary(), [T(1), win_t],
            verify=lambda ts: (verified.append([t.pid for t in ts]) or (list(ts), [])),
            closer=lambda ts: (closed.append([t.pid for t in ts]) or [(t, "closed") for t in ts]),
            confirm=lambda parent, t: asked.append(t.pid) or next(answers),
            raise_window=lambda pids: raised.append(tuple(pids)), area=AREA)
        self.assertEqual([t.pid for t in card.windowed], [7])
        self.assertEqual([t.pid for t in card.hidden], [1])
        card.show(card.windowed[0])
        self.assertEqual(raised, [(7,)])
        self.assertEqual(closed, [])
        card.close_one(card.windowed[0])                  # declined
        self.root.update()
        self.assertEqual(closed, [])
        card.close_one(card.windowed[0])                  # confirmed
        self.wait_for(lambda: closed)
        self.assertEqual(closed, [[7]])
        self.assertEqual(asked, [7, 7])

    def test_close_all_never_includes_a_windowed_program(self):
        closed = []
        win_t = T(7, kind="windowed")
        card = idle_watch.AwayCard(
            self.root, summary(), [T(1), T(2, name="node.exe"), win_t],
            verify=lambda ts: (list(ts), []),
            closer=lambda ts: (closed.append([t.pid for t in ts]) or [(t, "closed") for t in ts]),
            confirm=lambda parent, t: True, raise_window=lambda pids: None, area=AREA)
        card.close_all()
        self.wait_for(lambda: closed)
        self.assertEqual(closed, [[1, 2]])

    def test_windowed_targets_selected_only_when_busy(self):
        busy_chrome = FakeProc(10, "chrome.exe")
        idle_app = FakeProc(20, "editor.exe")
        from_terminal = FakeProc(30, "worker.exe")
        h = Hidden()
        got = h.run_with([busy_chrome, idle_app, from_terminal],
                         {"chrome.exe": 25.0, "editor.exe": 0.5, "worker.exe": 30.0},
                         windowed={10, 20, 99}, ancestors={30: [99]})
        self.assertEqual([(t.name, t.kind) for t in got], [("chrome.exe", "windowed")])

    def test_verify_does_not_cancel_a_windowed_close_for_its_window(self):
        alive = mock.Mock()
        alive.create_time.return_value = 1.0
        t = T(1, kind="windowed")
        with mock.patch("psutil.Process", return_value=alive), \
             mock.patch("idle_cleanup.visible_window_pids", return_value={1}), \
             mock.patch("idle_cleanup._ancestor_pids", return_value=[]):
            ok, skipped = idle_watch.verify_hidden([t])
        self.assertEqual([x.pid for x in ok], [1])


class NeverClosesOnItsOwn(unittest.TestCase):
    """Every close is the user's click: only the card's button handlers
    reach a closer."""

    def test_only_the_buttons_reach_the_closer(self):
        import ast
        tree = ast.parse((HERE / "idle_watch.py").read_text(encoding="utf-8"))
        callers = set()
        for fn in ast.walk(tree):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for node in ast.walk(fn):
                    if isinstance(node, ast.Attribute) and node.attr in ("_closer", "_run"):
                        callers.add(fn.name)
                    if isinstance(node, ast.Name) and node.id in (
                            "close_targets", "terminate_process", "_default_close"):
                        callers.add(fn.name)
        self.assertEqual(callers, {"__init__", "_run", "work", "close_one", "close_all",
                                   "_default_close"})


if __name__ == "__main__":
    unittest.main()
