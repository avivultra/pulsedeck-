"""
Append human-readable spike hints to history/spike_reports.md when metrics
jump sharply. Lists top processes by RSS (good RAM spike suspects).
"""

from __future__ import annotations

from pathlib import Path

import psutil

from i18n import tr
from monitor import Snapshot

# A spike is only reported when the machine is *entering* a load condition.
# A drop in CPU/RAM is good news, not an alert — we no longer fire on it.
RAM_JUMP_PCT = 6.0       # min positive RAM jump
CPU_JUMP_PCT = 12.0      # min positive CPU jump
# Plus, the *post-jump* value must be in a meaningful zone:
CPU_JUMP_FLOOR = 60.0    # only alert if curr CPU >= 60% after the jump
RAM_JUMP_FLOOR = 80.0    # only alert if curr RAM >= 80% after the jump
# Sustained-high thresholds — alert even without a jump
CPU_HIGH_ABS = 88.0
RAM_HIGH_ABS = 92.0

# One entry per load episode. While CPU stays above CPU_HIGH_ABS the
# sustained-high rule matches on EVERY tick; without this gate the reporter
# wrote an entry — and walked the whole process table on the dock's Tk thread —
# once per second. On 2026-09-20 that was 2,002 entries in a day, and under
# 100 % CPU the dock starved itself until Windows killed it as "not responding".
_MIN_ENTRY_INTERVAL_SEC = 60.0
_last_event: dict = {"timestamp": 0.0}  # module-level state (monotonic clock)


def _fmt_mib(rss: int) -> str:
    return f"{rss / (1024 * 1024):.0f} MiB"


def _top_by_rss(limit: int = 8) -> list[tuple[str, int]]:
    """Top processes by RSS, preferring the background sampler's snapshot.

    The sampler already walks the process table on its own thread; reusing its
    list keeps this call — which runs on the dock's Tk thread — a sort, not a
    scan. Falls back to a direct scan only when no sampler is running
    (console mode, tests).
    """
    try:
        from process_monitor import peek_default_sampler
        sampler = peek_default_sampler()
        cached = sampler.top_by_rss(limit) if sampler is not None else []
    except Exception:
        cached = []
    if cached:
        return [(p.name[:48], p.rss_bytes) for p in cached]
    return _scan_top_by_rss(limit)


def _top_by_cpu(limit: int = 5) -> list[tuple[str, float, int]]:
    """Programs using the most CPU right now, as (name, % of the machine,
    process count): every process of one program summed, so twelve chrome.exe
    at 3% each read as "chrome.exe 36%". From the sampler's snapshot only (no
    scan on the Tk thread); empty when no sampler runs."""
    try:
        from process_monitor import peek_default_sampler
        sampler = peek_default_sampler()
        snap = sampler.snapshot() if sampler is not None else []
    except Exception:
        snap = []
    totals: dict[str, list] = {}
    for p in snap:
        row = totals.setdefault(p.name.lower(), [p.name[:48], 0.0, 0])
        row[1] += p.cpu_percent
        row[2] += 1
    ranked = sorted(totals.values(), key=lambda r: r[1], reverse=True)
    return [(n, cpu, k) for n, cpu, k in ranked[:limit] if cpu >= 0.5]


def _scan_top_by_rss(limit: int = 8) -> list[tuple[str, int]]:
    rows: list[tuple[str, int, int]] = []
    for p in psutil.process_iter(["pid", "name", "memory_info"]):
        try:
            info = p.info
            mi = info.get("memory_info")
            if mi is None:
                continue
            rss = int(mi.rss)
            name = (info.get("name") or "?")[:48]
            pid = int(info.get("pid") or 0)
            rows.append((name, rss, pid))
        except (psutil.NoSuchProcess, psutil.AccessDenied, TypeError, ValueError, AttributeError):
            continue
    rows.sort(key=lambda x: x[1], reverse=True)
    out: list[tuple[str, int]] = []
    seen_pid: set[int] = set()
    for name, rss, pid in rows:
        if pid in seen_pid:
            continue
        seen_pid.add(pid)
        out.append((name, rss))
        if len(out) >= limit:
            break
    return out


def detect_spike(prev: Snapshot, curr: Snapshot) -> tuple[bool, str, str]:
    """Return (is_spike, reason_text, trigger). trigger is 'cpu' | 'ram' | 'both' | ''."""
    ok, reason = _should_report(prev, curr)
    if not ok:
        return False, "", ""
    has_cpu = "CPU" in reason
    has_ram = "RAM" in reason
    if has_cpu and has_ram:
        trig = "both"
    elif has_cpu:
        trig = "cpu"
    else:
        trig = "ram"
    return True, reason, trig


def _should_report(prev: Snapshot, curr: Snapshot) -> tuple[bool, str]:
    """Only report when the machine is entering a load condition.

    Rules (all gated by a floor on the *current* value so we don't fire on
    benign fluctuations from 5% → 20%):
      - CPU jumped up by ≥ CPU_JUMP_PCT AND curr.cpu_percent ≥ CPU_JUMP_FLOOR
      - RAM jumped up by ≥ RAM_JUMP_PCT AND curr.ram_percent ≥ RAM_JUMP_FLOOR
      - Sustained CPU ≥ CPU_HIGH_ABS (regardless of jump)
      - Sustained RAM ≥ RAM_HIGH_ABS with at least a small uptick

    Drops in CPU/RAM are NOT alerts — load decreasing is good news.
    """
    d_ram = curr.ram_percent - prev.ram_percent
    d_cpu = curr.cpu_percent - prev.cpu_percent
    reasons: list[str] = []

    # Upward jumps — only when the post-jump value is in the "concerning" zone
    if d_cpu >= CPU_JUMP_PCT and curr.cpu_percent >= CPU_JUMP_FLOOR:
        reasons.append(
            tr(f"CPU עלה ב־{d_cpu:+.1f}% (מ־{prev.cpu_percent:.1f}% ל־{curr.cpu_percent:.1f}%)",
               f"CPU rose {d_cpu:+.1f}% (from {prev.cpu_percent:.1f}% to {curr.cpu_percent:.1f}%)")
        )
    if d_ram >= RAM_JUMP_PCT and curr.ram_percent >= RAM_JUMP_FLOOR:
        reasons.append(
            tr(f"RAM עלה ב־{d_ram:+.1f}% (מ־{prev.ram_percent:.1f}% ל־{curr.ram_percent:.1f}%)",
               f"RAM rose {d_ram:+.1f}% (from {prev.ram_percent:.1f}% to {curr.ram_percent:.1f}%)")
        )

    # Sustained-high conditions (no jump required, the machine is hot)
    if curr.cpu_percent >= CPU_HIGH_ABS:
        reasons.append(tr(f"CPU גבוה במיוחד: {curr.cpu_percent:.1f}%",
                          f"CPU very high: {curr.cpu_percent:.1f}%"))
    if curr.ram_percent >= RAM_HIGH_ABS and d_ram >= 2.0:
        reasons.append(tr(f"RAM גבוה: {curr.ram_percent:.1f}%",
                          f"RAM high: {curr.ram_percent:.1f}%"))

    if not reasons:
        return False, ""
    return True, " · ".join(reasons)


def maybe_append_spike_report(prev: Snapshot, curr: Snapshot, report_path: Path) -> None:
    """Append a spike entry. `report_path` may be a directory or a file:
    - If a directory: write to `<dir>/spikes-YYYY-MM-DD.md` (per-day grouping).
    - If a file: append directly (legacy behavior).
    """
    ok, reason = _should_report(prev, curr)
    if not ok:
        return
    from datetime import datetime as _dt
    import time as _time

    # One entry per episode — see _MIN_ENTRY_INTERVAL_SEC.
    now_mono = _time.monotonic()
    last = _last_event.get("timestamp", 0.0)
    if last and now_mono - last < _MIN_ENTRY_INTERVAL_SEC:
        return
    _last_event["timestamp"] = now_mono

    p = Path(report_path)
    if p.suffix == "" or p.is_dir():
        p.mkdir(parents=True, exist_ok=True)
        today = _dt.now().strftime("%Y-%m-%d")
        target = p / f"spikes-{today}.md"
    else:
        target = p
    target.parent.mkdir(parents=True, exist_ok=True)

    # If today's file is brand new, start with a date heading
    is_new_file = not target.exists() or target.stat().st_size == 0

    now_str = _dt.now().strftime("%H:%M:%S")
    top = _top_by_rss(8)
    parts: list[str] = []
    if is_new_file:
        parts.extend([
            tr(f"# דוח חריגות — {_dt.now().strftime('%Y-%m-%d')}",
               f"# Spike report — {_dt.now().strftime('%Y-%m-%d')}"),
            "",
            tr("כל אירוע מתועד עם שעה, סיבה, ומועמדים אפשריים מבין התהליכים.",
               "Each event is logged with its time, reason, and likely suspects among the processes."),
            "",
            "---",
        ])
    parts.extend([
        "",
        f"## ⚠ {now_str} — {reason}",
        "",
        f"- **CPU:** {prev.cpu_percent:.1f}% → {curr.cpu_percent:.1f}%",
        f"- **RAM:** {prev.ram_percent:.1f}% → {curr.ram_percent:.1f}%",
    ])
    if curr.disk_percent is not None:
        parts.append(tr(f"- **דיסק:** {curr.disk_percent:.1f}%",
                        f"- **Disk:** {curr.disk_percent:.1f}%"))
    if curr.temp_celsius is not None:
        parts.append(tr(f"- **טמפרטורה:** {curr.temp_celsius:.1f}°C",
                        f"- **Temperature:** {curr.temp_celsius:.1f}°C"))
    by_cpu = _top_by_cpu(5)
    if by_cpu:
        parts.extend(["", tr("**מי תופס את המעבד עכשיו** (כל התהליכים של תוכנה ביחד):",
                             "**Using the CPU right now** (all processes of a program together):"), ""])
        for i, (name, cpu, count) in enumerate(by_cpu, 1):
            many = tr(f" · {count} תהליכים", f" · {count} processes") if count > 1 else ""
            parts.append(f"{i}. `{name}` — {cpu:.1f}%{many}")
    parts.extend(
        [
            "",
            tr("**תהליכים עם זיכרון (RSS) גבוה** (מועמדים עיקריים לעומס RAM):",
               "**Processes with high memory (RSS)** (main suspects for RAM load):"),
            "",
        ]
    )
    parts.extend(f"{i}. `{name}` — {_fmt_mib(rss)}" for i, (name, rss) in enumerate(top, 1))
    parts.extend(
        [
            "",
            tr("*סיכום אוטומטי — לעומסי CPU קצרים מומלץ גם Task Manager.*",
               "*Automatic summary — for short CPU spikes, Task Manager is also recommended.*"),
            "",
            "---",
        ]
    )
    with target.open("a", encoding="utf-8") as f:
        f.write("\n".join(parts) + "\n")
