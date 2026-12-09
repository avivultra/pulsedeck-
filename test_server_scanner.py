"""What each open server is: project, in use or not, protected. Every process
and connection here is fake; nothing is scanned or stopped for real."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import psutil  # noqa: E402

import quiet_sessions  # noqa: E402
import server_scanner as ss  # noqa: E402


class ProjectName(unittest.TestCase):
    def test_script_path_names_the_project(self):
        self.assertEqual(ss.project_name(["node", r"E:\work\shop-site\src\server.js"]), "shop-site")
        self.assertEqual(ss.project_name(["pythonw.exe", r"E:\apps\Keeper\main.py"]), "Keeper")

    def test_data_folder_of_a_database(self):
        self.assertEqual(ss.project_name(["pg_ctl", "runservice", "-D", r"E:\tools\courses-db\data"]),
                         "courses-db")
        self.assertEqual(ss.project_name(["pg_ctl", "-D", r"C:\Program Files\PostgreSQL\16\data"]),
                         "PostgreSQL 16")

    def test_working_folder_but_never_the_windows_folder_or_a_drive_root(self):
        self.assertEqual(ss.project_name(["php", "-S", "0.0.0.0:80"], r"E:\work\blog"), "blog")
        self.assertEqual(ss.project_name(["x"], r"C:\Windows\system32"), "")
        self.assertEqual(ss.project_name(["x"], "E:\\"), "")

    def test_flag_values_are_never_taken_as_a_name(self):
        self.assertEqual(ss.project_name(["uvicorn", "--token", "s3cr3t.py"]), "")


def srv(pid, name="node.exe", ports=(3000,)):
    return ss.ListeningServer(pid=pid, name=name, ports=tuple(ports), cmdline_hint="",
                              port_hint="", is_system=False)


class FakeProc:
    def __init__(self, pid, name, cmd=(), cwd="", parents=()):
        self.pid, self._name, self._cmd, self._cwd, self._parents = pid, name, list(cmd), cwd, list(parents)

    def name(self): return self._name
    def cmdline(self): return self._cmd
    def cwd(self): return self._cwd
    def parents(self): return self._parents
    def create_time(self): return 1000.0


class Explain(unittest.TestCase):
    def run_with(self, servers, procs, conns=(), services=None, words=()):
        with mock.patch.object(ss.psutil, "Process", side_effect=lambda pid: procs[pid]), \
             mock.patch.object(quiet_sessions, "guarded", return_value=False):
            return ss.explain(servers, conns=list(conns), services=services or {},
                              rules=quiet_sessions.Protection(path_words=tuple(words)))

    def conn(self, pid, port, status=psutil.CONN_ESTABLISHED):
        return SimpleNamespace(pid=pid, status=status, laddr=SimpleNamespace(port=port))

    def test_clients_are_connections_to_its_own_ports(self):
        procs = {1: FakeProc(1, "node.exe", ["node", r"E:\work\shop\server.js"])}
        got = self.run_with([srv(1, ports=(3000,))], procs,
                            conns=[self.conn(1, 3000), self.conn(1, 3000), self.conn(1, 51000),
                                   self.conn(1, 3000, psutil.CONN_LISTEN), self.conn(2, 3000)])
        self.assertEqual(got[1].clients, 2)
        self.assertEqual(got[1].project, "shop")
        self.assertEqual(got[1].since, 1000.0)

    def test_service_comes_from_the_launcher_but_not_from_task_scheduler(self):
        pg_ctl = FakeProc(10, "pg_ctl.exe", ["pg_ctl", "-D", r"E:\tools\courses-db\data"])
        procs = {11: FakeProc(11, "postgres.exe", [], parents=[pg_ctl])}
        got = self.run_with([srv(11, "postgres.exe", (5433,))], procs, services={10: "CoursesDB"})
        self.assertEqual(got[11].service, "CoursesDB")
        self.assertEqual(got[11].project, "courses-db")

        host = FakeProc(20, "svchost.exe")
        procs = {21: FakeProc(21, "pythonw.exe", ["pythonw", r"E:\apps\Keeper\main.py"], parents=[host])}
        got = self.run_with([srv(21, "pythonw.exe", (8767,))], procs, services={20: "Schedule"})
        self.assertEqual(got[21].service, "")
        self.assertEqual(got[21].project, "Keeper")

    def test_a_protected_word_in_the_script_path_protects_it(self):
        procs = {21: FakeProc(21, "pythonw.exe", ["pythonw", r"E:\apps\Keeper\main.py"],
                              cwd=r"C:\Windows\system32")}
        got = self.run_with([srv(21, "pythonw.exe")], procs, words=("keeper",))
        self.assertTrue(got[21].protected)
        got = self.run_with([srv(21, "pythonw.exe")], procs, words=("other",))
        self.assertFalse(got[21].protected)

    def test_unreadable_process_still_gets_an_entry(self):
        def boom(pid):
            raise psutil.AccessDenied(pid)
        with mock.patch.object(ss.psutil, "Process", side_effect=boom):
            got = ss.explain([srv(5)], conns=[], services={5: "SomeSvc"},
                             rules=quiet_sessions.Protection())
        self.assertEqual(got[5].project, "")
        self.assertFalse(got[5].protected)

    def test_line_says_in_use_or_not(self):
        idle = ss.ServerInfo(project="shop", clients=0, since=0.0, service="", protected=False)
        busy = ss.ServerInfo(project="shop", clients=3, since=0.0, service="", protected=False)
        self.assertIn(ss.tr("לא בשימוש", "Not in use"), ss.describe_line(idle))
        self.assertIn("3", ss.describe_line(busy))


if __name__ == "__main__":
    unittest.main()
