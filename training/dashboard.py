#!/usr/bin/env python3
"""Live view of a training run: reads the trainer's JSON-lines log and redraws as it grows.

    python dashboard.py LOG            # follow a log (Ctrl+C closes the view; training keeps going)
    python dashboard.py LOG --once     # draw once and exit (e.g. for a finished run)

Works with logs of mlp_tune.py (checks, best, early stop) and of mlp_train.py (the app's trainer).
"""
from __future__ import annotations

import argparse
import json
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
        self.measures: dict = {}
        self.early: dict | None = None
        self.result: dict | None = None
        self.error: str | None = None
        self.messages: list[str] = []
        self.removed: list[dict] = []
        self.started = time.time()
        self.last_event = 0.0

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
        elif ev == "measure":
            self.measures[e.get("which", "?")] = e
        elif ev == "early-stop":
            self.early = e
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
    return f"{h} h {m:02d} min" if h else f"{m} min {s % 60:02d} s"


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
def header(s: State) -> Panel:
    st = s.setup
    bits = []
    if st:
        dev = {"mps": "Apple GPU (MPS)", "cuda": "NVIDIA GPU (CUDA)", "cpu": "CPU"}.get(st.get("device"), st.get("device"))
        bits.append(f"{dev} · {st.get('dtype')} · {str(st.get('model', '')).split('/')[-1]}")
        bits.append(f"{len(st.get('trainSongs', []))} training songs · {len(st.get('checkSongs', []))} check · {len(st.get('testSongs', []))} test")
    stage_style = {"failed": "bold red", "done": "bold green"}.get(s.stage, "bold cyan")
    t = Text()
    t.append("MLP · Train on my songs   ", style="bold")
    t.append(s.stage.upper(), style=stage_style)
    t.append(f"   {s.detail}\n", style="")
    t.append("   ".join(bits), style="dim")
    return Panel(t, padding=(0, 1))


def now_panel(s: State) -> Panel:
    p = s.progress
    tbl = Table.grid(padding=(0, 1))
    tbl.add_column(style="dim", justify="right")
    tbl.add_column()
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
        tbl.add_row("Elapsed", dur(p.get("elapsedS")))
        eta = p.get("etaS")
        by = p.get("etaBy")
        tbl.add_row("Time left", Text(dur(eta)) + Text(f"  ({by})" if by else "", style="dim") if s.stage == "train" else Text("–"))
        if p.get("memGB"):
            tbl.add_row("GPU memory", f"{p['memGB']:.1f} GB")
    else:
        tbl.add_row("", Text("Training hasn't started yet (loading the model and measuring the original first).", style="dim"))
    st = s.setup
    if st:
        names = lambda k: ", ".join(st.get(k, [])) or "none"  # noqa: E731
        tbl.add_row("", "")
        tbl.add_row("Learning from", f"{len(st.get('trainSongs', []))} songs, {st.get('trainClips')} clips")
        tbl.add_row("Check songs", Text(names("checkSongs"), overflow="ellipsis", no_wrap=True))
        tbl.add_row("Test songs", Text(names("testSongs"), overflow="ellipsis", no_wrap=True))
        tbl.add_row("Time limit", f"{st.get('maxHours')} h · {st.get('batch')} clips × {st.get('accum')} per step")
    tbl.add_row("", "")
    tbl.add_row("", Text("Ctrl+C closes this view; training keeps going.", style="dim"))
    return Panel(tbl, title="Now", title_align="left", padding=(0, 1))


def checks_panel(s: State, width: int, height: int) -> Panel:
    orig = s.checks[0]["error"] if s.checks and s.checks[0].get("original") else None
    last = s.checks[-1] if s.checks else {}
    best = last.get("best")
    limit = last.get("stopAbove")
    if best is None and s.checks:
        best = min(c["error"] for c in s.checks)
    stop_pct = s.setup.get("stopAbovePct", 30)
    if limit is None and best is not None:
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
                why.append("it isn't at least 1 % better than the original")
            if not r.get("enoughToJudge"):
                why.append("too few test songs to judge (need 3)")
            if r.get("smoke"):
                why.append("this was a smoke test")
            if r.get("note"):
                why.append(r["note"])
            t.append("Not adopted: " + ("; ".join(why) or "see the log") + ". The original model stays.\n", style="yellow")
        t.append(f"{r.get('steps')} steps, {r.get('checks', 0)} checks, stopped by: {r.get('stopped')}, {r.get('hours')} h", style="dim")
        if r.get("exportError"):
            t.append(f"\nExport failed: {r['exportError']}", style="red")
        if r.get("published"):
            t.append(f"\nSent to https://huggingface.co/{r['published']}" + (" (model + scores): the PC app downloads it by itself." if r.get("publishedModel") else " (scores)."), style="green")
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


def render(s: State, console: Console) -> Layout:
    w, h = console.size
    lay = Layout()
    rem_rows = min(len(s.removed), 6, max(1, h // 6)) if s.removed else 0
    parts = [Layout(header(s), size=4), Layout(name="mid"), Layout(bottom_panel(s), size=6)]
    if rem_rows:
        parts.append(Layout(removed_panel(s, rem_rows), size=rem_rows + 2 + (len(s.removed) > rem_rows)))
    lay.split_column(*parts)
    mid_h = max(10, h - 10 - (rem_rows + 3 if rem_rows else 0))
    if w >= 110:
        lay["mid"].split_row(Layout(now_panel(s), size=58), Layout(checks_panel(s, w - 58, mid_h)))
    else:
        lay["mid"].split_column(Layout(now_panel(s), size=10), Layout(checks_panel(s, w, mid_h - 10)))
    return lay


def follow(path: Path, s: State, once: bool) -> None:
    console = Console()
    if once:
        if path.is_file():
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                s.feed(line)
        console.print(render(s, console), height=console.size.height)
        return
    pos = 0
    buf = ""
    with Live(render(s, console), console=console, screen=True, refresh_per_second=2) as live:
        while True:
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
            time.sleep(1)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("log", help="the trainer's log (JSON lines)")
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args()
    try:
        follow(Path(a.log).expanduser(), State(), a.once)
    except KeyboardInterrupt:
        print("Closed the view. Training keeps running; reopen it with the same command.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
