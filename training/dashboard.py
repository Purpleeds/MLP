#!/usr/bin/env python3
"""Live view of a training run: reads the trainer's JSON-lines log and redraws as it grows.

    python dashboard.py LOG            # follow a log
    python dashboard.py LOG --once     # draw once and exit (e.g. for a finished run)

Keys: S (twice) = stop training early: the trainer tests the best version so far on the test songs, saves
it when it's better and uploads the result, as at the planned end. Ctrl+C (twice) and closing the window
do the same. Q closes only the view; training keeps going (reopen it with the same command).

Works with logs of mlp_tune.py (checks, best, early stop) and of mlp_train.py (the app's trainer).
With a big enough window (about 135 × 40) it also shows each song's error, the computer's load (memory,
CPU, heat, battery) and the run's settings. `psutil` adds memory / CPU / battery; without it those show "–".
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

from rich.console import Console, Group
from rich.layout import Layout
from rich.live import Live
from rich.panel import Panel
from rich.progress_bar import ProgressBar
from rich.table import Table
from rich.text import Text

BLOCKS = "▁▂▃▄▅▆▇█"


class State:
    def __init__(self) -> None:
        self.setup: dict = {}
        self.stage = "starting"
        self.detail = "Waiting for the trainer…"
        self.train: dict = {}
        self.progress: dict = {}
        self.losses: list[float] = []
        self.checks: list[dict] = []
        self.bests: list[dict] = []
        self.measures: dict = {}
        self.early: dict | None = None
        self.result: dict | None = None
        self.error: str | None = None
        self.messages: list[str] = []
        self.removed: list[dict] = []
        self.started = time.time()
        self.last_event = 0.0
        self.stop_sent = False
        self.prompt = ""
        self.prompt_until = 0.0

    def feed(self, line: str) -> None:
        line = line.strip()
        if not line:
            return
        try:
            e = json.loads(line)
        except ValueError:
            self.messages.append(line[-200:])
            return
        if not isinstance(e, dict):
            return
        self.last_event = time.time()
        ev = e.get("event")
        if ev == "setup":
            self.setup = e
        elif ev == "stage":
            self.stage, self.detail = e.get("stage", self.stage), e.get("detail", "")
            if e.get("stage") == "train":
                self.train = e
        elif ev == "progress":
            self.progress = e
            if isinstance(e.get("loss"), (int, float)):
                self.losses.append(float(e["loss"]))
        elif ev in ("check", "validate"):  # "validate": earlier hand-run trainer on the Windows PC
            err = e.get("error", e.get("wer", e.get("cer")))
            if isinstance(err, (int, float)):
                err = err / 100 if err > 1.5 else err
                self.checks.append({**e, "error": err})
        elif ev == "best":
            self.bests.append(e)
        elif ev == "measure":
            self.measures[e.get("which", "?")] = e
        elif ev == "early-stop":
            self.early = e
        elif ev == "stopping":
            self.stage, self.detail = "stopping", e.get("detail", "Stopping early…")
        elif ev == "result":
            self.result = e
            self.stage, self.detail = "done", "Finished."
        elif ev == "error":
            self.error = e.get("message", "error")
            self.stage = "failed"
        elif ev == "removed":
            self.removed += [r for r in e.get("songs", []) if isinstance(r, dict)]
        elif ev == "log":
            self.messages.append(str(e.get("message", ""))[-200:])
        self.messages = self.messages[-6:]


# ---------------------------------------------------------------- drawing helpers
def pct(x) -> str:
    return "–" if x is None else f"{x * 100:.1f} %"


def dur(s) -> str:
    if s is None:
        return "–"
    s = int(s)
    h, m = divmod(s // 60, 60)
    if h:
        return f"{h} h {m:02d} min"
    return f"{m} min {s % 60:02d} s" if m else f"{s} s"


def sparkline(vals: list[float], width: int) -> Text:
    if not vals:
        return Text("–", style="dim")
    if len(vals) > width:  # average into `width` buckets
        k = len(vals) / width
        vals = [sum(vals[int(i * k) : max(int(i * k) + 1, int((i + 1) * k))]) / max(1, len(vals[int(i * k) : max(int(i * k) + 1, int((i + 1) * k))])) for i in range(width)]
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1
    return Text("".join(BLOCKS[min(7, int((v - lo) / span * 7.999))] for v in vals), style="cyan")


def chart(checks: list[dict], original: float | None, limit: float | None, width: int, height: int) -> Text:
    """Check-song error over the checks: ● each check, ★ best, ┄ stop line, · original model."""
    pts = [c["error"] for c in checks]
    if not pts:
        return Text("No checks yet. The first one comes after a few training steps.", style="dim")
    width = max(10, width - 9)
    if len(pts) > width:  # keep the latest points
        pts_idx = list(range(len(pts) - width, len(pts)))
    else:
        pts_idx = list(range(len(pts)))
    shown = [pts[i] for i in pts_idx]
    best_i = min(range(len(pts)), key=lambda i: pts[i])
    refs = [v for v in (original, limit) if v is not None]
    lo = min(shown + refs) * 0.97
    hi = max(shown + refs) * 1.03
    span = (hi - lo) or 1

    def row_of(v: float) -> int:
        return min(height - 1, max(0, int(round((hi - v) / span * (height - 1)))))

    step = max(1, width // max(1, len(shown)))
    cols = len(shown) * step
    grid = [[(" ", "") for _ in range(cols)] for _ in range(height)]
    for v, ch, style in ((limit, "┄", "red"), (original, "·", "yellow")):
        if v is not None:
            r = row_of(v)
            for c in range(cols):
                grid[r][c] = (ch, style)
    prev = None
    for k, (i, v) in enumerate(zip(pts_idx, shown)):
        c = k * step
        r = row_of(v)
        if prev is not None:  # vertical connector between neighbouring points
            a, b = sorted((prev, r))
            for rr in range(a + 1, b):
                grid[rr][c] = ("│", "blue")
        is_best = i == best_i
        grid[r][c] = ("★" if is_best else "●", "bold green" if is_best else ("bright_blue" if i == len(pts) - 1 else "blue"))
        prev = r
    out = Text()
    for r in range(height):
        v = hi - r * span / (height - 1)
        out.append(f"{v * 100:6.1f} % ┤" if r in (0, height // 2, height - 1) else "         │", style="dim")
        for ch, style in grid[r]:
            out.append(ch, style=style)
        out.append("\n")
    first = checks[pts_idx[0]].get("check", pts_idx[0])
    last = checks[pts_idx[-1]].get("check", pts_idx[-1])
    out.append(f"          check {first}".ljust(cols // 2 + 9) + f"check {last}".rjust(max(0, cols - cols // 2)), style="dim")
    return out


# ---------------------------------------------------------------- panels
def header(s: State, hint: bool = False) -> Panel:
    st = s.setup
    bits = []
    if st:
        dev = {"mps": "Apple GPU (MPS)", "cuda": "NVIDIA GPU (CUDA)", "cpu": "CPU"}.get(st.get("device"), st.get("device"))
        bits.append(f"{dev} · {st.get('dtype')} · {str(st.get('model', '')).split('/')[-1]}")
        bits.append(f"{len(st.get('trainSongs', []))} training songs · {len(st.get('checkSongs', []))} check · {len(st.get('testSongs', []))} test")
    stage_style = {"failed": "bold red", "done": "bold green", "stopping": "bold yellow"}.get(s.stage, "bold cyan")
    t = Text(no_wrap=True, overflow="ellipsis")
    t.append("MLP · Train on my songs   ", style="bold")
    t.append(s.stage.upper(), style=stage_style)
    t.append(f"   {s.detail}", style="")
    t2 = Text("   ".join(bits), style="dim", no_wrap=True, overflow="ellipsis")
    if s.prompt and time.time() < s.prompt_until:
        t2 = Text(s.prompt, style="bold yellow", no_wrap=True, overflow="ellipsis")
    elif s.stop_sent and s.stage not in ("done", "failed", "stopping"):
        t2 = Text("Stop asked: training stops after this step, then it tests the best version and uploads it.", style="bold yellow", no_wrap=True, overflow="ellipsis")
    if hint:
        t2.append("   · a bigger window shows more", style="dim italic")
    return Panel(Group(t, t2), padding=(0, 1))


def now_panel(s: State, compact: bool = False) -> Panel:
    p = s.progress
    tbl = Table.grid(padding=(0, 1))
    tbl.add_column(style="dim", justify="right", no_wrap=True, min_width=17)
    tbl.add_column(no_wrap=True, overflow="ellipsis")
    steps = p.get("steps") or s.train.get("steps")
    if p:
        bar = ProgressBar(total=steps or 1, completed=p.get("step", 0), width=26)
        tbl.add_row("Step", Group(Text(f"{p.get('step')} / {steps}"), bar))
        ep, eps = p.get("epoch"), p.get("epochs")
        tbl.add_row("Pass through data", f"{ep:.2f} of {eps}" if isinstance(ep, (int, float)) else f"{ep} of {eps}")
        loss = p.get("loss")
        trend = ""
        if len(s.losses) >= 10:
            a, b = sum(s.losses[:5]) / 5, sum(s.losses[-5:]) / 5
            trend = f"  ({'down' if b < a else 'up'} {abs(b - a) / a * 100:.0f} % since start)" if a else ""
        tbl.add_row("Train loss", Text(f"{loss:.3f}" if isinstance(loss, (int, float)) else "–") + Text(trend, style="dim"))
        tbl.add_row("", sparkline(s.losses, 34))
        lr = p.get("lr")
        if isinstance(lr, (int, float)):
            warm = s.train.get("warmSteps") or 0
            phase = "warming up" if p.get("step", 0) <= warm else "easing off"
            tbl.add_row("Learning rate", Text(f"{lr:.2e}") + Text(f"  ({phase})", style="dim"))
        sps = p.get("secPerStep")
        if sps:
            per_update = (s.setup.get("batch") or 1) * (s.setup.get("accum") or 1)
            tbl.add_row("Speed", Text(f"{sps:.1f} s per step") + Text(f"  ({per_update / sps * 60:.0f} clips a minute)", style="dim"))
        seen, total = p.get("clipsSeen"), p.get("clipsTotal")
        if seen is not None and total:
            tbl.add_row("Clips heard", Text(f"{seen:,}") + Text(f"  ({seen / total:.1f} × each clip)", style="dim"))
        nxt = p.get("nextCheck")
        if nxt and s.stage == "train":
            took = p.get("checkS")
            tbl.add_row("Next check", Text(f"in {nxt} step{'s' if nxt != 1 else ''}") + Text(f"  (~{dur(nxt * (sps or 0))}; check takes {dur(took)})" if sps and took else "", style="dim"))
        if p.get("skipped"):
            tbl.add_row("Skipped", Text(f"{p['skipped']} batches (loss wasn't a number)", style="yellow"))
        tbl.add_row("Elapsed", dur(p.get("elapsedS")))
        eta = p.get("etaS")
        by = p.get("etaBy")
        tbl.add_row("Time left", Text(dur(eta)) + Text(f"  ({by})" if by else "", style="dim") if s.stage == "train" else Text("–"))
        if compact and p.get("memGB"):
            tbl.add_row("GPU memory", f"{p['memGB']:.1f} GB")
    else:
        tbl.add_row("", Text("Training hasn't started yet (loading the model and measuring the original first).", style="dim"))
    st = s.setup
    if st and compact:
        names = lambda k: ", ".join(st.get(k, [])) or "none"  # noqa: E731
        tbl.add_row("", "")
        tbl.add_row("Learning from", f"{len(st.get('trainSongs', []))} songs, {st.get('trainClips')} clips")
        tbl.add_row("Check songs", Text(names("checkSongs"), overflow="ellipsis", no_wrap=True))
        tbl.add_row("Test songs", Text(names("testSongs"), overflow="ellipsis", no_wrap=True))
        tbl.add_row("Time limit", f"{st.get('maxHours')} h · {st.get('batch')} clips × {st.get('accum')} per step")
    elif st:
        tbl.add_row("Learning from", f"{len(st.get('trainSongs', []))} songs, {st.get('trainClips')} clips")
    tbl.add_row("", Text("S: stop early + upload · Q: close view only", style="dim"))
    return Panel(tbl, title="Now", title_align="left", padding=(0, 1))


def checks_panel(s: State, width: int, height: int) -> Panel:
    orig = s.checks[0]["error"] if s.checks and s.checks[0].get("original") else None
    last = s.checks[-1] if s.checks else {}
    best = last.get("best")
    limit = last.get("stopAbove")
    if best is None and s.checks:
        best = min(c["error"] for c in s.checks)
    stop_pct = s.setup.get("stopAbovePct", 30)
    if limit is None and best is not None and stop_pct:
        limit = best * (1 + stop_pct / 100)
    body = [chart(s.checks, orig, limit, width - 4, max(5, height - 8))]
    info = Table.grid(padding=(0, 1))
    info.add_column(style="dim", justify="right")
    info.add_column()
    if s.checks:
        real = [c for c in s.checks if not c.get("original")]
        info.add_row("Last check", f"{pct(last.get('error'))}  (check {last.get('check', len(s.checks))})" if real else "–")
        bc = last.get("bestCheck")
        info.add_row("Best so far", Text(pct(best), style="bold green") + Text(f"  (check {bc})" if bc else ("  (the original model)" if bc == 0 else ""), style="dim"))
        if orig is not None:
            info.add_row("Original model", pct(orig))
    if s.early:
        info.add_row("Early stop", Text(f"STOPPED · {s.early.get('detail', '')}", style="bold red"))
    elif limit is not None and s.checks:
        room = limit - (last.get("error") or 0)
        info.add_row("Early stop", Text(f"stops if a check goes above {pct(limit)} (best + {stop_pct:g} %)", style="") + Text(f" · {room * 100:.1f} points of room now", style="green" if room > 0 else "red"))
    elif not s.setup.get("checkSongs") and s.setup:
        info.add_row("Early stop", Text("off (fewer than 4 training songs, so no check songs)", style="dim"))
    elif s.setup and not stop_pct:
        info.add_row("Early stop", Text("off (settings); runs until the planned passes or the time limit", style="dim"))
    if len(s.checks) > 1 and s.checks[-1].get("seconds"):
        info.add_row("Each check", Text(f"takes {dur(s.checks[-1]['seconds'])}", style="dim"))
    body.append(info)
    metric = last.get("metric", "WER")
    title = f"Check songs · {'character' if metric == 'CER' else 'word'} error (lower is better)"
    return Panel(Group(*body), title=title, title_align="left", padding=(0, 1))


def bottom_panel(s: State) -> Panel:
    if s.error:
        return Panel(Text(s.error, style="red"), title="Failed", title_align="left", border_style="red")
    r = s.result
    if r:
        t = Text()
        t.append(f"Test songs ({r.get('heldOutSongs')} songs the model never trained on): ")
        t.append(f"original {pct(r.get('baseError'))} → tuned {pct(r.get('tunedError'))}\n", style="bold")
        if r.get("adopted"):
            t.append("ADOPTED: MLP will write AI lyrics with your tuned model.\n", style="bold green")
        else:
            why = []
            if not r.get("better"):
                why.append(f"it isn't at least {r.get('minGainPct', 1):g} % better than the original")
            if not r.get("enoughToJudge"):
                why.append("too few test songs to judge (need 3)")
            if r.get("smoke"):
                why.append("this was a smoke test")
            if r.get("note"):
                why.append(r["note"].rstrip("."))
            t.append("Not adopted: " + ("; ".join(why) or "see the log") + ". The original model stays.\n", style="yellow")
        t.append(f"{r.get('steps')} steps, {r.get('checks', 0)} checks, stopped by: {r.get('stopped')}, {r.get('hours')} h", style="dim")
        if r.get("exportError"):
            t.append(f"\nExport failed: {r['exportError']}", style="red")
        if r.get("published"):
            if r.get("publishedModel"):
                t.append(f"\nUploaded the model + scores to https://huggingface.co/{r['published']}: MLP downloads it from there.", style="green")
            else:
                t.append(f"\nUploaded this run's scores to https://huggingface.co/{r['published']}. The model itself wasn't uploaded: it isn't better than the one in use.", style="yellow")
        elif r.get("uploadOff"):
            t.append("\nUpload to Hugging Face is off in the settings; everything stayed on this computer.", style="dim")
        elif r.get("publishError"):
            t.append(f"\nUpload to Hugging Face failed ({r['publishError'][:120]}). Try again: bash train.sh upload", style="red")
        return Panel(t, title="Result", title_align="left", border_style="green" if r.get("adopted") else "yellow")
    m = s.measures.get("original")
    t = Text()
    if m:
        t.append(f"Original model on the test songs: {pct(m.get('error'))} ({m.get('units')} {'characters' if m.get('metric') == 'CER' else 'words'}). ")
        t.append("The tuned model is measured on them at the end and only used if it's better.\n", style="dim")
    for msg in s.messages[-3:]:
        t.append(msg + "\n", style="dim")
    if s.last_event and s.stage not in ("done", "failed") and time.time() - s.last_event > 900:
        t.append(f"No news from the trainer for {dur(time.time() - s.last_event)}. Is it still running?", style="yellow")
    return Panel(t or Text("–", style="dim"), title="Test songs and messages", title_align="left")


def removed_panel(s: State, rows: int) -> Panel:
    tbl = Table.grid(padding=(0, 1))
    tbl.add_column(style="red", no_wrap=True)
    tbl.add_column(style="bold", no_wrap=True, overflow="ellipsis", max_width=48)
    tbl.add_column(style="dim", no_wrap=True, overflow="ellipsis")
    for r in s.removed[:rows]:
        tbl.add_row("✕", str(r.get("file", "")), str(r.get("why", "")))
    if len(s.removed) > rows:
        tbl.add_row("", Text(f"… and {len(s.removed) - rows} more (listed in Terminal above this view)", style="dim"), "")
    where = "moved to the Trash" if any(r.get("to") == "Trash" for r in s.removed) else "deleted"
    return Panel(tbl, title=f"Couldn't find lyrics for {len(s.removed)} song{'s' if len(s.removed) != 1 else ''}: {where}", title_align="left", border_style="red")


# ---------------------------------------------------------------- this computer
HEAT = {0: ("normal", "green"), 1: ("warm", "yellow"), 2: ("hot: the Mac slows down to cool off", "bold red"), 3: ("critical", "bold red")}


class System:
    """Memory, CPU, heat, battery and disk, sampled at most every 3 s (heat every 15 s)."""

    def __init__(self) -> None:
        self.at = 0.0
        self.info: dict = {}
        self.proc = None
        self.pid = None
        self.heat_at = 0.0
        self.heat = None
        self._therm = None

    def sample(self, pid, data_dir) -> dict:
        if time.time() - self.at < 3:
            return self.info
        self.at = time.time()
        i: dict = {}
        try:
            import psutil

            vm = psutil.virtual_memory()
            i["ramUsed"], i["ramTotal"] = vm.total - vm.available, vm.total
            i["swap"] = psutil.swap_memory().used
            i["cpu"] = psutil.cpu_percent(interval=None)
            if pid and pid != self.pid:
                self.pid, self.proc = pid, None
                try:
                    self.proc = psutil.Process(pid)
                    self.proc.cpu_percent(interval=None)
                except psutil.Error:
                    self.proc = None
            if self.proc is not None:
                try:
                    with self.proc.oneshot():
                        i["procCpu"] = self.proc.cpu_percent(interval=None) / max(1, psutil.cpu_count() or 1)
                        i["procRss"] = self.proc.memory_info().rss
                except psutil.Error:
                    i["procGone"] = True
            b = psutil.sensors_battery() if hasattr(psutil, "sensors_battery") else None
            if b is not None:
                i["battery"], i["plugged"] = b.percent, b.power_plugged
        except ImportError:
            i["noPsutil"] = True
        if sys.platform == "darwin" and time.time() - self.heat_at > 15:
            self.heat_at = time.time()
            self.heat = self.mac_heat()
        i["heat"] = self.heat
        try:
            i["diskFree"] = shutil.disk_usage(data_dir or Path.home()).free
        except OSError:
            pass
        self.info = i
        return i

    def mac_heat(self):
        """NSProcessInfo.thermalState (0 nominal … 3 critical) through the Objective-C runtime; no extra packages."""
        try:
            if self._therm is None:
                import ctypes
                import ctypes.util

                objc = ctypes.cdll.LoadLibrary(ctypes.util.find_library("objc") or "/usr/lib/libobjc.A.dylib")
                ctypes.cdll.LoadLibrary("/System/Library/Frameworks/Foundation.framework/Foundation")
                objc.objc_getClass.restype = ctypes.c_void_p
                objc.objc_getClass.argtypes = [ctypes.c_char_p]
                objc.sel_registerName.restype = ctypes.c_void_p
                objc.sel_registerName.argtypes = [ctypes.c_char_p]
                addr = ctypes.cast(objc.objc_msgSend, ctypes.c_void_p).value
                get_obj = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(addr)
                get_int = ctypes.CFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)(addr)
                info = get_obj(objc.objc_getClass(b"NSProcessInfo"), objc.sel_registerName(b"processInfo"))
                sel = objc.sel_registerName(b"thermalState")
                self._therm = lambda: get_int(info, sel)
            v = int(self._therm())
            return v if v in HEAT else None
        except Exception:
            self._therm = False if self._therm is None else self._therm
            return None


SYSTEM = System()


def gb(b) -> str:
    return "–" if b is None else f"{b / 1e9:.1f} GB"


def meter(frac: float, width: int = 10) -> Text:
    frac = max(0.0, min(1.0, frac))
    n = round(frac * width)
    style = "green" if frac < 0.75 else ("yellow" if frac < 0.9 else "red")
    return Text("█" * n, style=style) + Text("░" * (width - n), style="dim")


def system_panel(s: State) -> Panel:
    i = SYSTEM.sample(s.setup.get("pid"), s.setup.get("dataDir"))
    t = Table.grid(padding=(0, 1))
    t.add_column(style="dim", justify="right", no_wrap=True)
    t.add_column(no_wrap=True, overflow="ellipsis")
    if i.get("noPsutil"):
        t.add_row("Memory", Text("– (needs psutil: bash train.sh setup)", style="dim"))
    elif "ramTotal" in i:
        frac = i["ramUsed"] / i["ramTotal"]
        t.add_row("Memory", meter(frac) + Text(f" {gb(i['ramUsed'])} of {gb(i['ramTotal'])}"))
        swap = i.get("swap") or 0
        t.add_row("Swap", Text(gb(swap)) + (Text("  memory is tight: close other apps", style="yellow") if swap > 2e9 else Text("")))
        if i.get("procGone"):
            t.add_row("Trainer", Text("not running", style="yellow" if s.stage not in ("done", "failed") else "dim"))
        elif "procRss" in i:
            t.add_row("Trainer", f"{gb(i['procRss'])} · CPU {i.get('procCpu', 0):.0f} %")
        t.add_row("All CPUs", f"{i.get('cpu', 0):.0f} %")
    mem = s.progress.get("memGB")
    if mem:
        t.add_row("GPU memory", f"{mem:.1f} GB" + (" (shared with the Mac)" if s.setup.get("device") == "mps" else ""))
    h = i.get("heat")
    if h is not None:
        word, style = HEAT[h]
        t.add_row("Heat", Text(word, style=style))
    elif sys.platform == "darwin":
        t.add_row("Heat", Text("–", style="dim"))
    if "battery" in i:
        if i.get("plugged"):
            t.add_row("Power", f"plugged in · {i['battery']:.0f} %")
        else:
            t.add_row("Power", Text(f"ON BATTERY · {i['battery']:.0f} %: plug in, training drains it fast", style="bold yellow"))
    if "diskFree" in i:
        free = i["diskFree"]
        t.add_row("Disk free", Text(gb(free)) + (Text("  low: the model export needs ~3 GB", style="red") if free < 5e9 else Text("")))
    return Panel(t, title="This computer", title_align="left", padding=(0, 1))


SETTING_ROWS = [  # (label, settings.json key, how to show it)
    ("Model", "model", lambda st, x: str(st.get("model", "")).split("/")[-1]),
    ("Time limit", "hours", lambda st, x: f"{st.get('maxHours')} h"),
    ("Learning rate", "lr", lambda st, x: f"{x.get('lr', 5e-5):g}"),
    ("Adapter size", "rank", lambda st, x: f"rank {x.get('rank', 16)}"),
    ("Clips per step", "batch", lambda st, x: f"{st.get('batch')} ({(st.get('batch') or 0) * (st.get('accum') or 0)} per update)"),
    ("Passes", "passes", lambda st, x: str(x.get("passes", "auto")) + (f" ({st['_epochs']})" if x.get("passes") == "auto" and st.get("_epochs") else "")),
    ("Checks", "checkEvery", lambda st, x: f"{len(st.get('checkSongs') or [])} songs, every {st.get('_checkEvery') or x.get('checkEvery', 'auto')} steps" if st.get("checkSongs") else "off"),
    ("Early stop", "stopAbove", lambda st, x: f"{st.get('stopAbovePct'):g} % above best" if st.get("stopAbovePct") else "never"),
    ("Use if better by", "minGain", lambda st, x: f"{x.get('minGainPct', 1):g} % on the test songs"),
    ("Vary loudness", "varyLoudness", lambda st, x: "on" if x.get("varyLoudness", True) else "off"),
    ("Number format", "dtype", lambda st, x: str(st.get("dtype"))),
    ("Upload", "upload", lambda st, x: "to Hugging Face" if x.get("upload", True) else "off (stays here)"),
]


def settings_panel(s: State) -> Panel:
    st = {**s.setup, "_epochs": s.train.get("epochs"), "_checkEvery": s.train.get("checkEvery")}
    x = s.setup.get("settings") or {}
    changed = set(st.get("changed") or [])
    t = Table.grid(padding=(0, 1))
    t.add_column(style="dim", justify="right", no_wrap=True, min_width=16)
    t.add_column(no_wrap=True, overflow="ellipsis")
    if not s.setup:
        t.add_row("", Text("Shown once the trainer starts.", style="dim"))
    else:
        for label, key, fmt in SETTING_ROWS:
            if key == "clipsPerUpdate":
                continue
            on = key in changed or (key == "batch" and "clipsPerUpdate" in changed)
            try:
                val = fmt(st, x)
            except Exception:
                val = "–"
            t.add_row(label, Text(val, style="bold yellow") + Text(" ●", style="yellow") if on else Text(val))
    foot = Text("● changed · change for the next run: bash train.sh settings", style="dim")
    return Panel(Group(t, foot), title="Settings", title_align="left", padding=(0, 1))


def _err_cell(v, ref=None) -> Text:
    if v is None:
        return Text("–", style="dim")
    style = ""
    if ref is not None:
        style = "green" if v < ref - 0.0005 else ("red" if v > ref + 0.0005 else "")
    return Text(pct(v), style=style)


def song_errors(e: dict | None) -> dict:
    return {r.get("song"): r.get("error") for r in (e or {}).get("songs", []) if isinstance(r, dict)}


def clock(ms) -> str:
    sec = int((ms or 0) // 1000)
    return f"{sec // 60}:{sec % 60:02d}"


def training_songs_panel(s: State, rows: int) -> Panel:
    """Each training song this pass: clips done of its clips, times each clip was heard, recent loss; ▶ = in the current step."""
    p = s.progress
    per = p.get("perSong") or []
    if not per:
        return Panel(Text("Each training song's progress shows once training starts.", style="dim"), title="Training songs", title_align="left", padding=(0, 1))
    now = {}
    for c in p.get("now") or []:
        now.setdefault(c.get("song"), []).append(f"{clock(c.get('from'))}–{clock(c.get('to'))}")
    rows_ = [{"song": r[0], "done": r[1], "clips": r[2], "heard": r[3], "loss": r[4]} for r in per if isinstance(r, list) and len(r) >= 5]
    for r in rows_:
        r["state"] = 0 if r["song"] in now else (1 if 0 < r["done"] < r["clips"] else (2 if r["done"] == 0 else 3))
    rows_.sort(key=lambda r: (r["state"], -r["done"] / max(1, r["clips"]), r["song"] or ""))
    done = sum(r["done"] >= r["clips"] for r in rows_)
    waiting = sum(r["done"] == 0 for r in rows_)
    losses = sorted(r["loss"] for r in rows_ if isinstance(r["loss"], (int, float)))
    mid = losses[len(losses) // 2] if losses else None
    t = Table.grid(padding=(0, 1))
    t.add_column(no_wrap=True)
    t.add_column(no_wrap=True, overflow="ellipsis", max_width=24, min_width=12)
    t.add_column(no_wrap=True)
    t.add_column(no_wrap=True, justify="right")
    t.add_column(no_wrap=True, justify="right")
    t.add_column(no_wrap=True, overflow="ellipsis")
    t.add_row(Text(""), Text("song", style="dim"), Text("this pass", style="dim"), Text("heard", style="dim"), Text("loss", style="dim"), Text("", style="dim"))
    show = rows_[: max(1, rows - 2)]
    for r in show:
        frac = r["done"] / max(1, r["clips"])
        mark = {0: Text("▶", style="bold cyan"), 1: Text("·", style="cyan"), 2: Text(" "), 3: Text("✓", style="green")}[r["state"]]
        bar = Text("█" * round(frac * 8), style="cyan" if frac < 1 else "green") + Text("░" * (8 - round(frac * 8)), style="dim")
        loss = r["loss"]
        ls = "" if mid is None or loss is None else ("yellow" if loss > mid * 1.5 else ("green" if loss < mid * 0.67 else ""))
        extra = Text(" ".join(now.get(r["song"], [])), style="cyan") if r["state"] == 0 else Text("")
        t.add_row(mark, Text(r["song"] or "?", style="bold" if r["state"] == 0 else ""), bar + Text(f" {r['done']}/{r['clips']}"), f"×{r['heard'] / max(1, r['clips']):.1f}",
                  Text("–" if loss is None else f"{loss:.2f}", style=ls), extra)
    if len(rows_) > len(show):
        t.add_row("", Text(f"… {len(rows_) - len(show)} more", style="dim"), "", "", "", "")
    title = f"Training songs · this pass: {done} done, {len(rows_) - done - waiting} started, {waiting} waiting"
    return Panel(t, title=title, title_align="left", padding=(0, 1))


def songs_panel(s: State, rows: int) -> Panel:
    tuned = s.measures.get("tuned")
    if tuned and tuned.get("songs"):  # the end: every test song, original → tuned
        orig = song_errors(s.measures.get("original"))
        t = Table(box=None, padding=(0, 1), show_edge=False, header_style="dim")
        t.add_column("Test song", no_wrap=True, overflow="ellipsis", max_width=30)
        t.add_column("original", justify="right")
        t.add_column("tuned", justify="right")
        t.add_column("change", justify="right")
        items = sorted(song_errors(tuned).items(), key=lambda kv: (kv[1] or 0) - (orig.get(kv[0]) or 0))
        for name, v in items[: max(1, rows - 1)]:
            o = orig.get(name)
            d = None if v is None or o is None else v - o
            t.add_row(name, _err_cell(o), _err_cell(v, o), Text("–" if d is None else f"{d * 100:+.1f}", style="green" if (d or 0) < 0 else ("red" if (d or 0) > 0 else "")))
        if len(items) > rows - 1:
            t.add_row(Text(f"… {len(items) - rows + 1} more", style="dim"), "", "", "")
        return Panel(t, title="Each test song (lower is better)", title_align="left", padding=(0, 1))
    body = []
    real = [c for c in s.checks if not c.get("original")]
    if s.checks and any(c.get("songs") for c in s.checks):
        first = song_errors(s.checks[0]) if s.checks[0].get("original") else {}
        last = song_errors(real[-1]) if real else {}
        bc = real[-1].get("bestCheck") if real else None
        best = next((song_errors(c) for c in s.checks if c.get("check") == bc), {}) if bc else {}
        t = Table(box=None, padding=(0, 1), show_edge=False, header_style="dim")
        t.add_column("Check song", no_wrap=True, overflow="ellipsis", max_width=26)
        t.add_column("original", justify="right")
        t.add_column(f"best (#{bc})" if bc else "best", justify="right")
        t.add_column("last", justify="right")
        for name in (first or last):
            o = first.get(name)
            t.add_row(name, _err_cell(o), _err_cell(best.get(name), o) if best else Text("–", style="dim"), _err_cell(last.get(name), o))
        body.append(t)
    elif s.setup and not s.setup.get("checkSongs"):
        body.append(Text("No check songs (needs 4 or more training songs).", style="dim"))
    else:
        body.append(Text("Each check song's error shows after the first measurement.", style="dim"))
    if s.bests:
        h = Text()
        h.append("\nBest versions so far\n", style="dim")
        for b in s.bests[-max(1, min(4, rows - 6)) :]:
            h.append("★ ", style="bold green")
            h.append(f"check {b.get('check')} · step {b.get('step')} · {pct(b.get('error'))}")
            if b.get("elapsedS"):
                h.append(f" · after {dur(b['elapsedS'])}", style="dim")
            h.append("\n")
        body.append(h)
    o = s.measures.get("original")
    if o and o.get("songs"):
        names = sorted(song_errors(o).items(), key=lambda kv: kv[0] or "")
        line = Text("Test songs, original model: ", style="dim")
        line.append(" · ".join(f"{n} {pct(v)}" for n, v in names[:6]) + (f" · +{len(names) - 6}" if len(names) > 6 else ""))
        body.append(line)
    return Panel(Group(*body), title="Songs", title_align="left", padding=(0, 1))


def render(s: State, console: Console) -> Layout:
    w, h = console.size
    lay = Layout()
    rem_rows = min(len(s.removed), 6, max(1, h // 8)) if s.removed else 0
    rem_h = rem_rows + 2 + (len(s.removed) > rem_rows) if rem_rows else 0
    extra_h = 14  # songs / this computer / settings
    full = w >= 110 and h - 4 - 6 - rem_h - extra_h >= 16
    parts = [Layout(header(s, hint=not full), size=4), Layout(name="mid")]
    if full:
        parts.append(Layout(name="extra", size=extra_h))
    parts.append(Layout(bottom_panel(s), size=6))
    if rem_rows:
        parts.append(Layout(removed_panel(s, rem_rows), size=rem_h))
    lay.split_column(*parts)
    mid_h = h - 4 - 6 - rem_h - (extra_h if full else 0)
    if w >= 110:
        left = Layout(name="left", size=62)
        lay["mid"].split_row(left, Layout(checks_panel(s, w - 62, mid_h)))
        now_h = 15 if s.progress else 6
        if full and s.progress.get("perSong") and mid_h - now_h >= 6:
            left.split_column(Layout(now_panel(s, compact=False), size=now_h), Layout(training_songs_panel(s, mid_h - now_h - 2)))
        else:
            left.update(now_panel(s, compact=not full))
    else:
        lay["mid"].split_column(Layout(now_panel(s, compact=True), size=10), Layout(checks_panel(s, w, mid_h - 10)))
    if full:
        cols = [Layout(songs_panel(s, extra_h - 3), ratio=5), Layout(system_panel(s), ratio=4)]
        if w >= 134:
            cols.append(Layout(settings_panel(s), ratio=4))
        lay["extra"].split_row(*cols)
    return lay


class Keys:
    """Single key presses without Enter (macOS / Linux: cbreak mode; Windows: msvcrt)."""

    def __init__(self) -> None:
        self.saved = None

    def __enter__(self):
        if os.name != "nt" and sys.stdin.isatty():
            import termios
            import tty

            self.saved = termios.tcgetattr(sys.stdin.fileno())
            tty.setcbreak(sys.stdin.fileno())  # Ctrl+C still sends SIGINT
        return self

    def __exit__(self, *exc) -> None:
        if self.saved is not None:
            import termios

            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, self.saved)

    def read(self, timeout: float) -> str | None:
        if os.name == "nt":
            import msvcrt

            end = time.time() + timeout
            while time.time() < end:
                if msvcrt.kbhit():
                    return msvcrt.getwch()
                time.sleep(0.05)
            return None
        if not sys.stdin.isatty():
            time.sleep(timeout)
            return None
        import select

        r, _, _ = select.select([sys.stdin], [], [], timeout)
        return sys.stdin.read(1) if r else None


def trainer_running(s: State) -> bool:
    if s.stage in ("done", "failed") or not s.setup:
        return False
    pid = s.setup.get("pid")
    try:
        import psutil

        return bool(pid) and psutil.pid_exists(pid)
    except ImportError:
        return True


def request_stop(s: State, stop: Path) -> bool:
    """Ask the trainer to stop early (it then tests + uploads). False when nothing is running."""
    if not trainer_running(s):
        return False
    try:
        stop.parent.mkdir(parents=True, exist_ok=True)
        stop.write_text(time.strftime("%Y-%m-%dT%H:%M:%S"), encoding="utf-8")
    except OSError:
        return False
    s.stop_sent = True
    return True


def ask_twice(s: State, what: str) -> bool:
    """First press: a prompt for 5 s; second press within that time: True."""
    if s.prompt and time.time() < s.prompt_until:
        s.prompt, s.prompt_until = "", 0.0
        return True
    s.prompt, s.prompt_until = f"Press {what} again within 5 s to stop training early (it then tests the best version and uploads it). Q closes only this view.", time.time() + 5
    return False


def follow(path: Path, s: State, once: bool, stop: Path | None = None) -> None:
    console = Console()
    if once:
        if path.is_file():
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                s.feed(line)
        console.print(render(s, console), height=console.size.height)
        return
    stop = stop or path.parent / "stop"
    import signal

    def hangup(signum, frame):  # noqa: ARG001  the window was closed: stop + upload, then go
        request_stop(s, stop)
        os._exit(0)

    for name in ("SIGHUP", "SIGBREAK"):  # macOS / Linux terminal closed; Windows console closed
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), hangup)
    pos = 0
    buf = ""
    with Keys() as keys, Live(render(s, console), console=console, screen=True, refresh_per_second=2) as live:
        while True:
            try:
                if path.is_file():
                    size = path.stat().st_size
                    if size < pos:  # a new run replaced the log
                        pos, buf = 0, ""
                        s.__init__()
                    if size > pos:
                        with path.open("rb") as f:
                            f.seek(pos)
                            chunk = f.read()
                        pos += len(chunk)
                        buf += chunk.decode("utf-8", errors="replace")
                        *lines, buf = buf.split("\n")
                        for line in lines:
                            s.feed(line)
                live.update(render(s, console))
                key = keys.read(1.0)
                if key in ("q", "Q"):
                    return
                if key in ("s", "S") and trainer_running(s) and not s.stop_sent and ask_twice(s, "S"):
                    request_stop(s, stop)
            except KeyboardInterrupt:
                if not trainer_running(s) or s.stop_sent:
                    return
                if ask_twice(s, "Ctrl+C"):
                    request_stop(s, stop)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("log", help="the trainer's log (JSON lines)")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--stop-file", help="where to ask the trainer to stop (default: 'stop' next to the log)")
    a = ap.parse_args()
    s = State()
    try:
        follow(Path(a.log).expanduser(), s, a.once, Path(a.stop_file).expanduser() if a.stop_file else None)
    except KeyboardInterrupt:
        pass
    if not a.once:
        if s.stop_sent:
            print("Stopping early: the trainer finishes the current step, tests the best version and uploads it (this can take a while).")
        elif trainer_running(s):
            print("Closed the view. Training keeps running; reopen it with the same command.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
