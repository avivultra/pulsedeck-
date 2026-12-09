"""Open-server scanner — find processes listening on TCP ports and offer
to shut them down (with confirmation, never automatically).

Typical catches: forgotten `npm run dev`, `next dev`, Django `runserver`,
`uvicorn`, XAMPP Apache/MySQL, etc.

Scan is on-demand (menu click) — no background thread, zero idle cost.
"""
from __future__ import annotations

import logging
import ntpath
import os
import time
from dataclasses import dataclass

import psutil

import i18n
from i18n import tr

log = logging.getLogger(__name__)

# Well-known dev/server ports → friendly hint shown next to the name
KNOWN_PORTS: dict[int, str] = {
    80: "HTTP", 443: "HTTPS", 3000: "React/Next dev", 3001: "dev server",
    4200: "Angular dev", 5000: "Flask", 5173: "Vite dev", 5432: "PostgreSQL",
    8000: "Django/uvicorn", 8080: "HTTP alt", 8888: "Jupyter",
    3306: "MySQL/MariaDB", 6379: "Redis", 27017: "MongoDB",
    1433: "SQL Server", 9000: "PHP-FPM", 8081: "dev server",
}

# Server-ish process names that are interesting even on unknown ports
SERVERISH_NAMES: frozenset[str] = frozenset({
    "node.exe", "node", "python.exe", "python", "pythonw.exe",
    "php.exe", "php", "httpd.exe", "httpd", "nginx.exe", "nginx",
    "mysqld.exe", "mysqld", "postgres.exe", "postgres", "redis-server",
    "java.exe", "java", "dotnet.exe", "dotnet", "ruby.exe", "ruby",
    "deno.exe", "deno", "bun.exe", "bun", "caddy.exe", "caddy",
    "mongod.exe", "mongod", "uvicorn", "gunicorn",
})

# System listeners we hide by default — killing them breaks Windows itself
SYSTEM_LISTENER_NAMES: frozenset[str] = frozenset({
    "svchost.exe", "services.exe", "lsass.exe", "wininit.exe", "system",
    "spoolsv.exe", "searchhost.exe",
})


@dataclass(frozen=True)
class ListeningServer:
    pid: int
    name: str
    ports: tuple[int, ...]
    cmdline_hint: str        # short human hint (e.g. "npm run dev", "uvicorn app:app")
    port_hint: str           # e.g. "Vite dev" for 5173
    is_system: bool


def _cmdline_hint(proc: psutil.Process) -> str:
    """Short, recognisable fragment of the command line."""
    try:
        parts = proc.cmdline()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return ""
    if not parts:
        return ""
    # Always masked (whatever redact_secrets says): flags are dropped below,
    # which would leave `--token VALUE`'s value bare.
    from ghost_sweeper import redact_args
    parts = redact_args(parts)
    # Drop the interpreter path, keep the script/args essence
    tail = [p for p in parts[1:] if not p.startswith("-")][:3]
    joined = " ".join(os.path.basename(p) if os.sep in p or "/" in p else p
                       for p in tail)
    return joined[:60]


def scan_listening_servers(include_system: bool = False) -> list[ListeningServer]:
    """Return processes that have at least one LISTEN tcp socket.

    Grouped per PID with all their listening ports. Sorted: user dev servers
    first (known dev ports), then by port number.
    """
    by_pid: dict[int, set[int]] = {}
    try:
        conns = psutil.net_connections(kind="inet")
    except (psutil.AccessDenied, OSError):
        log.exception("net_connections failed (may need elevation on this OS)")
        return []

    for c in conns:
        if c.status != psutil.CONN_LISTEN or not c.pid:
            continue
        by_pid.setdefault(c.pid, set()).add(c.laddr.port)

    self_pid = os.getpid()
    servers: list[ListeningServer] = []
    for pid, ports in by_pid.items():
        if pid == self_pid:
            continue
        try:
            proc = psutil.Process(pid)
            name = (proc.name() or "?").strip()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

        is_system = name.lower() in SYSTEM_LISTENER_NAMES
        if is_system and not include_system:
            continue

        sorted_ports = tuple(sorted(ports))
        port_hint = next((KNOWN_PORTS[p] for p in sorted_ports if p in KNOWN_PORTS), "")
        servers.append(ListeningServer(
            pid=pid, name=name, ports=sorted_ports,
            cmdline_hint=_cmdline_hint(proc),
            port_hint=port_hint,
            is_system=is_system,
        ))

    def _sort_key(s: ListeningServer):
        dev_port = any(p in KNOWN_PORTS for p in s.ports)
        serverish = s.name.lower() in SERVERISH_NAMES
        return (not serverish, not dev_port, s.ports[0] if s.ports else 0)

    servers.sort(key=_sort_key)
    return servers


# ---------- what each server is ----------

# Folder names that say nothing about the project a script belongs to.
_GENERIC_DIRS: frozenset[str] = frozenset({
    "src", "app", "bin", "scripts", "server", "servers", "dist", "build", "backend", "lib",
    "data", "pgsql", "x64", "x86", "release", "debug", "current", "api", "web", "www",
    "public", "htdocs", "site-packages", "node_modules", ".venv", "venv",
})
_SCRIPT_EXTS = (".py", ".pyw", ".js", ".mjs", ".cjs", ".ts", ".php", ".rb", ".jar")


@dataclass(frozen=True)
class ServerInfo:
    project: str        # "shop-site", "PostgreSQL 16", or "" when unknown
    clients: int        # established connections to its listening ports right now
    since: float        # process start (unix time), 0 when unknown
    service: str        # Windows service name when it (or its launcher) is one
    protected: bool     # protected by the user's rules: no stop button


def _project_from_path(path: str) -> str:
    """The first meaningful folder name walking up from `path`."""
    folder = ntpath.dirname(path.replace("/", "\\").rstrip("\\")) if ntpath.splitext(path)[1] else path
    for _ in range(6):
        folder = folder.rstrip("\\")
        name = ntpath.basename(folder)
        if not name or name.endswith(":"):
            return ""
        if name.replace(".", "").isdigit():          # "PostgreSQL\\16\\data" -> "PostgreSQL 16"
            up = ntpath.basename(ntpath.dirname(folder))
            return f"{up} {name}" if up and not up.endswith(":") else name
        if name.lower() not in _GENERIC_DIRS:
            return name
        folder = ntpath.dirname(folder)
    return ""


def project_name(parts: list[str], cwd: str = "") -> str:
    """Guess the project from a command line (script path, -D data folder) or
    the working folder. Never returns argument values other than paths."""
    args = list(parts[1:])
    for i, arg in enumerate(args):
        if arg in ("-D", "--data-dir", "--pgdata") and i + 1 < len(args):
            name = _project_from_path(ntpath.dirname(args[i + 1].rstrip("\\/")))
            if name:
                return name
    for arg in args:
        if not arg.startswith("-") and arg.lower().endswith(_SCRIPT_EXTS):
            name = _project_from_path(arg)
            if name:
                return name
    low = ntpath.normcase(cwd or "")
    win = ntpath.normcase(os.environ.get("SystemRoot", r"C:\Windows"))
    if cwd and not low.startswith(win) and ntpath.splitdrive(cwd)[1].strip("\\/"):
        return _project_from_path(cwd)
    return ""


def _service_pids() -> dict[int, str]:
    out: dict[int, str] = {}
    if os.name != "nt":
        return out
    try:
        for svc in psutil.win_service_iter():
            try:
                pid = svc.pid()
                if pid:
                    out[pid] = svc.name()
            except (psutil.Error, OSError):
                continue
    except (psutil.Error, OSError, AttributeError):
        log.debug("service list unavailable", exc_info=True)
    return out


def explain(servers: list[ListeningServer], *, conns=None, services=None,
            rules=None) -> dict[int, ServerInfo]:
    """Who each server belongs to and whether anyone uses it. Blocking (a
    connection list, the service list, a few parent walks): off the Tk thread."""
    import quiet_sessions
    from alerts import PROTECTED_NAMES
    if conns is None:
        try:
            conns = psutil.net_connections(kind="inet")
        except (psutil.AccessDenied, OSError):
            conns = []
    services = _service_pids() if services is None else services
    rules = quiet_sessions.protection() if rules is None else rules
    out: dict[int, ServerInfo] = {}
    for srv in servers:
        clients = sum(1 for c in conns if c.pid == srv.pid and c.status == psutil.CONN_ESTABLISHED
                      and getattr(c.laddr, "port", None) in srv.ports)
        project = service = cwd = cmd = ""
        since = 0.0
        try:
            proc = psutil.Process(srv.pid)
            since = float(proc.create_time())
            chain = [proc]
            try:
                chain += proc.parents()[:2]
            except psutil.Error:
                pass
            # A service host that merely launched it (Task Scheduler's svchost)
            # is not what the server is.
            service = next((services[p.pid] for p in chain if p.pid in services
                            and p.name().lower() != "svchost.exe"), "")
            for p in chain:
                try:
                    parts = p.cmdline()
                except psutil.Error:
                    continue
                try:
                    here = p.cwd()
                except psutil.Error:
                    here = ""
                if p is proc:
                    cmd, cwd = " ".join(parts), here
                project = project_name(parts, here)
                if project:
                    break
        except psutil.Error:
            pass
        # A protected path word may sit in the script path rather than the
        # working folder (a scheduled task starts in system32).
        protected = (srv.name.lower() in PROTECTED_NAMES
                     or any(w in cmd.lower() for w in getattr(rules, "path_words", ()))
                     or quiet_sessions.guarded(srv.pid, cwd, cmd, rules))
        out[srv.pid] = ServerInfo(project=project or service, clients=clients, since=since,
                                  service=service, protected=protected)
    return out


def _ago(since: float) -> str:
    if not since:
        return ""
    minutes = int(max(0.0, time.time() - since) // 60)
    if minutes < 60:
        return tr(f"רץ {minutes} דק'", f"running {minutes} min")
    hours = minutes // 60
    if hours < 48:
        return tr(f"רץ {hours} שע'", f"running {hours} h")
    return tr(f"רץ {hours // 24} ימים", f"running {hours // 24} days")


def describe_line(info: ServerInfo) -> str:
    """The card's second line: project · in use or not · since when."""
    bits = []
    if info.project:
        bits.append(tr(f"פרויקט: {i18n.ltr(info.project)}", f"Project: {info.project}"))
    bits.append(tr(f"בשימוש עכשיו ({info.clients} חיבורים)", f"In use now ({info.clients} connections)")
                if info.clients else tr("לא בשימוש עכשיו", "Not in use right now"))
    ago = _ago(info.since)
    if ago:
        bits.append(ago)
    return i18n.bidi("  ·  ".join(bits))


# ---------- UI panel ----------

def open_servers_panel(parent) -> "object":
    """Toplevel listing listening servers with per-row stop buttons."""
    import tkinter as tk
    from tkinter import messagebox

    from alerts import try_terminate  # reuses confirmation + protection logic

    BG, PANEL, PANEL_HI = "#0d1117", "#161b22", "#1c2230"
    BORDER, FG, DIM = "#30363d", "#e6edf3", "#7d8590"
    GREEN, BAD, BLUE = "#3fb950", "#ff5c6c", "#58a6ff"

    win = tk.Toplevel(parent) if parent is not None else tk.Tk()
    win.title(tr("שרתים פתוחים", "Open servers"))
    win.geometry("620x480")
    win.configure(bg=BG)
    try:
        win.attributes("-topmost", True)
    except tk.TclError:
        pass

    hdr = tk.Frame(win, bg=PANEL, padx=18, pady=12)
    hdr.pack(fill="x")
    tk.Label(hdr, text=tr("🌐 שרתים פתוחים במחשב", "🌐 Open servers on this PC"), bg=PANEL, fg=BLUE,
             font=("Segoe UI", 14, "bold"), anchor=i18n.ANCHOR()).pack(fill="x")
    subtitle_var = tk.StringVar(value=tr("סורק…", "Scanning…"))
    tk.Label(hdr, textvariable=subtitle_var, bg=PANEL, fg=DIM,
             font=("Segoe UI", 9), anchor=i18n.ANCHOR()).pack(fill="x", pady=(2, 0))

    # Scrollable body
    body_holder = tk.Frame(win, bg=BG)
    body_holder.pack(fill="both", expand=True)
    canvas = tk.Canvas(body_holder, bg=BG, highlightthickness=0, bd=0)
    scrollbar = tk.Scrollbar(body_holder, orient="vertical", command=canvas.yview)
    body = tk.Frame(canvas, bg=BG)
    body.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
    canvas.create_window((0, 0), window=body, anchor="nw", width=580)
    canvas.configure(yscrollcommand=scrollbar.set)
    canvas.pack(side="left", fill="both", expand=True, padx=(10, 0), pady=8)
    scrollbar.pack(side="right", fill="y")

    infos: dict[int, ServerInfo] = {}

    def _stop_server(srv: ListeningServer) -> None:
        info = infos.get(srv.pid)
        if info is not None and info.protected:
            return                      # no button is drawn; belt and braces
        # try_terminate already asks confirmation + blocks protected names
        if try_terminate(srv.pid, srv.name, win):
            _refresh()

    def _refresh() -> None:
        from ghost_panel import _run_in_background
        subtitle_var.set(tr("סורק…", "Scanning…"))

        def work():
            found = scan_listening_servers()
            return found, explain(found)

        _run_in_background(win, work, _show)

    def _show(result) -> None:
        for child in body.winfo_children():
            child.destroy()
        if isinstance(result, BaseException):
            subtitle_var.set(tr("הסריקה נכשלה", "The scan failed"))
            return
        servers, found_infos = result
        infos.clear()
        infos.update(found_infos)
        subtitle_var.set(
            tr(f"{len(servers)} תהליכים מאזינים לפורטים  ·  לחץ ✕ לכיבוי (עם אישור)",
               f"{len(servers)} processes listening on ports  ·  click ✕ to stop (with confirmation)")
        )
        if not servers:
            tk.Label(body, text=tr("לא נמצאו שרתים פתוחים (או שנדרשת הרשאת מנהל לסריקה)",
                                    "No open servers found (or scanning needs administrator rights)"),
                     bg=BG, fg=DIM, font=("Segoe UI", 10), pady=30).pack(fill="x")
            return

        for srv in servers:
            outer = tk.Frame(body, bg=BORDER)
            outer.pack(fill="x", pady=3, padx=4)
            inner = tk.Frame(outer, bg=PANEL_HI)
            inner.pack(fill="both", expand=True, padx=1, pady=1)
            stripe = tk.Frame(inner, bg=GREEN if srv.port_hint else BLUE, width=3)
            stripe.pack(side="left", fill="y")
            content = tk.Frame(inner, bg=PANEL_HI, padx=12, pady=8)
            content.pack(side="left", fill="both", expand=True)

            top = tk.Frame(content, bg=PANEL_HI)
            top.pack(fill="x")
            ports_str = ", ".join(str(p) for p in srv.ports[:6])
            if len(srv.ports) > 6:
                ports_str += f" (+{len(srv.ports) - 6})"
            tk.Label(top, text=f":{ports_str}", bg=PANEL_HI, fg=GREEN,
                     font=("Cascadia Mono", 11, "bold")).pack(side="left")
            tk.Label(top, text=srv.name, bg=PANEL_HI, fg=FG,
                     font=("Segoe UI", 11, "bold"), anchor=i18n.ANCHOR()
                     ).pack(side="right", fill="x", expand=True)

            meta_bits = [f"PID {srv.pid}"]
            if srv.port_hint:
                meta_bits.append(srv.port_hint)
            if srv.cmdline_hint:
                meta_bits.append(srv.cmdline_hint)
            tk.Label(content, text="  ·  ".join(meta_bits), bg=PANEL_HI, fg=DIM,
                     font=("Segoe UI", 9), anchor=i18n.ANCHOR()).pack(fill="x", pady=(2, 0))
            info = infos.get(srv.pid)
            if info is not None:
                tk.Label(content, text=describe_line(info), bg=PANEL_HI,
                         fg=GREEN if info.clients else FG, font=("Segoe UI", 9),
                         anchor=i18n.ANCHOR()).pack(fill="x", pady=(2, 0))
                if info.service:
                    tk.Label(content, text=i18n.bidi(tr(
                        f"שירות Windows ({i18n.ltr(info.service)}) · עולה מחדש עם המחשב",
                        f"Windows service ({info.service}) · starts again with the PC")),
                        bg=PANEL_HI, fg=DIM, font=("Segoe UI", 8),
                        anchor=i18n.ANCHOR()).pack(fill="x")

            action = tk.Frame(content, bg=PANEL_HI)
            action.pack(fill="x", pady=(5, 0))
            if info is not None and info.protected:
                tk.Label(action, text=i18n.bidi(tr("🛡 מוגן לפי ההגדרות שלך · לא מציעים לכבות",
                                                   "🛡 Protected by your settings · not offered")),
                         bg=PANEL_HI, fg=DIM, font=("Segoe UI", 9)).pack(side="left")
                continue
            tk.Button(action, text=tr("✕  כבה שרת", "✕  Stop server"), bg=PANEL_HI, fg=BAD,
                      font=("Segoe UI", 9, "bold"), relief="flat", bd=0,
                      activebackground=BAD, activeforeground="white",
                      cursor="hand2", padx=10, pady=2,
                      command=lambda s=srv: _stop_server(s)).pack(side="left")

    ftr = tk.Frame(win, bg=PANEL, padx=14, pady=10)
    ftr.pack(fill="x", side="bottom")
    tk.Button(ftr, text=tr("🔄 רענן", "🔄 Refresh"), bg=PANEL_HI, fg=FG,
              font=("Segoe UI", 9), relief="flat", bd=0, cursor="hand2",
              padx=12, pady=5, command=_refresh).pack(side="left")
    tk.Button(ftr, text=tr("סגור", "Close"), bg=PANEL_HI, fg=FG,
              font=("Segoe UI", 9), relief="flat", bd=0, cursor="hand2",
              padx=12, pady=5, command=win.destroy).pack(side="right")

    _refresh()
    return win
