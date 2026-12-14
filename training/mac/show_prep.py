"""The live view of `train.sh prep` (what abcd.command runs): reads the JSON lines of the three steps
(mlp_tune.py fix-names / add / screen, with {"event": "step"} lines from train.sh between them) on stdin
and shows one screen with a progress bar per step, the song being worked on, what just happened to each
song and running totals. Appends a plain-text record of what was renamed / added / removed to the file
given as the first argument. Without rich or a terminal it prints plain lines instead."""
from __future__ import annotations

import json
import re
import sys
import time
from collections import Counter, deque

record = open(sys.argv[1], "a", encoding="utf-8") if len(sys.argv) > 1 else None
RECORD_NAME = sys.argv[1] if len(sys.argv) > 1 else None


def write_record(line: str) -> None:
    if record:
        record.write(line + "\n")
        record.flush()


def removed_lines(items: list) -> list[str]:
    return [f"  ✗ removed  {r['file']}{' (in the Trash)' if r.get('to') == 'Trash' else ''}: {r['why']}" for r in items]


def summary_lines(e: dict) -> list[str]:
    """The record of one finished step (same text as before the live view)."""
    k, out = e.get("event"), []
    if k == "fixed":
        out += [f"  ✓ {f['from']}  →  {f['to']}" for f in e.get("fixed", [])]
        out += removed_lines(e.get("removed", []))
        out += [f"  … kept for next time  {n}" for n in e.get("kept", [])]
        out.append(f"Names: {len(e.get('fixed', []))} fixed, {len(e.get('removed', []))} removed (no synced lyrics), "
                   f"{e.get('alreadyFixed', 0)} already fine" + (f", {len(e['kept'])} kept for next time" if e.get("kept") else "") + ".")
    elif k == "added":
        out += ["  + " + n for n in e.get("added", [])]
        out += removed_lines(e.get("removed", []))
        out.append(f"Training set: {len(e.get('added', []))} songs added" + (f", {len(e['skipped'])} skipped (already there)" if e.get("skipped") else "") + ".")
    elif k == "screened":
        out += removed_lines(e.get("removed", []))
        out += [f"  ? doubtful but kept  {d['song']} (heard {d.get('hit') or 0:.0%} of the words)" for d in e.get("doubtful", [])]
        out.append(e.get("detail", ""))
    elif k == "error":
        out.append("Problem: " + str(e.get("message")))
    return out


def events():
    for line in sys.stdin:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict):
            yield e


def hms(s: float | None) -> str:
    if s is None:
        return "–"
    s = int(s)
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


# ---------------------------------------------------------------- plain output (no rich / not a terminal)
def plain() -> None:
    for e in events():
        k = e.get("event")
        if k == "step":
            print(f"\n{e['n']}/{e['of']}  {e['title']}…", flush=True)
        elif k in ("fixing", "adding"):
            print(f"\r\033[K  {e['n']}/{e['of']}  {e['file'][:80]}", end="", flush=True)
        elif k == "screen-item":
            print(f"\r\033[K  checked {e['n']}/{e['total']}  {e['song'][:70]}", end="", flush=True)
        elif k in ("fixed", "added", "screened", "error"):
            print("\r\033[K", end="")
            for line in summary_lines(e):
                print(line, flush=True)
                write_record(line)
        elif k in ("stage", "log"):
            msg = e.get("detail") or e.get("message") or ""
            if msg:
                print("\r\033[K  " + msg, flush=True)
        elif k == "finish":
            print(f"\nDone. What happened to each song is in: {RECORD_NAME}", flush=True)


# ---------------------------------------------------------------- live view
class Step:
    def __init__(self, n: int, title: str):
        self.n, self.title = n, title
        self.status = "wait"  # wait / run / done / error
        self.done = 0
        self.total: int | None = None
        self.t0: float | None = None
        self.t1: float | None = None
        self.note = ""  # what it's doing right now (loading the model…)
        self.result = ""  # one-line summary once done

    def left(self) -> float | None:
        if self.status != "run" or not self.total or self.done < 2 or self.t0 is None:
            return None
        return (time.time() - self.t0) / self.done * (self.total - self.done)


TITLES = ["Fix names + find synced lyrics", "Add to the training songs", "Check the lyrics fit the singing"]


class View:
    def __init__(self):
        self.t0 = time.time()
        self.steps = [Step(i + 1, t) for i, t in enumerate(TITLES)]
        self.cur: Step | None = None
        self.now = ""
        self.recent: deque = deque(maxlen=60)
        self.tot = Counter()
        self.errors: list[str] = []
        self.finished = False

    # -------- events
    def feed(self, e: dict) -> None:
        k = e.get("event")
        if k == "step":
            if self.cur and self.cur.status == "run":
                self.cur.status, self.cur.t1 = "done", time.time()
            i = max(0, min(len(self.steps) - 1, int(e.get("n", 1)) - 1))
            if e.get("title"):
                self.steps[i].title = e["title"]
            self.cur = self.steps[i]
            self.cur.status, self.cur.t0, self.now = "run", time.time(), ""
        elif k in ("fixing", "adding"):
            if self.cur:
                self.cur.total = e["of"]
            self.now = e["file"]
        elif k == "fix-item":
            self.tick()
            r, f = e["result"], e["file"]
            if r == "fixed":
                self.tot["renamed"] += 1
                self.say("green", "✓", f"{f}  →  {e.get('to')}")
            elif r == "removed":
                self.tot["trash"] += 1
                self.say("red", "✗", f"{f}  ({e.get('why')}){' → Trash' if e.get('to') == 'Trash' else ''}")
            elif r == "kept":
                self.tot["kept"] += 1
                self.say("yellow", "…", f"{f}  (kept for next time: {e.get('why')})")
            else:
                self.tot["fine"] += 1
        elif k == "add-item":
            self.tick()
            r, f, why = e["result"], e["file"], str(e.get("why") or "")
            if r == "added":
                self.tot["added"] += 1
                self.say("cyan", "+", f"{e.get('name') or f}")
            elif r == "removed":
                self.tot["trash"] += 1
                self.say("red", "✗", f"{f}  ({why}){' → Trash' if e.get('to') == 'Trash' else ''}")
            elif why.startswith("already in"):
                self.tot["already"] += 1
            else:
                self.tot["kept"] += 1
                self.say("yellow", "…", f"{f}  ({why})")
        elif k == "stage":
            if self.cur:
                self.cur.note = e.get("detail") or ""
                m = re.search(r"(\d+) new songs", self.cur.note)
                if e.get("stage") == "screen" and m:
                    self.cur.total = int(m.group(1))
        elif k == "screen-item":
            if self.cur:
                self.cur.total, self.cur.done, self.cur.note = e["total"], e["n"], ""
            self.now = e["song"]
            self.tot["checked"] += 1
            hit = e.get("hit")
            heard = f"heard {hit:.0%} of the words" if hit is not None else "no words to compare"
            if e.get("wrong"):
                self.tot["wrong"] += 1
                self.say("red", "✗", f"{e['song']}  (wrong lyrics: {heard}) → Trash")
            elif (e.get("error") or 0) >= 0.6:
                self.tot["doubtful"] += 1
                self.say("yellow", "?", f"{e['song']}  (doubtful, kept: {heard})")
            else:
                self.say("dim", "✓", f"{e['song']}  ({heard})")
        elif k in ("fixed", "added", "screened"):
            for line in summary_lines(e):
                write_record(line)
            if self.cur:
                self.cur.result = self.step_result(e)
                self.cur.status, self.cur.t1, self.cur.note = "done", time.time(), ""
                if self.cur.total is not None:
                    self.cur.done = self.cur.total
            self.now = ""
        elif k == "error":
            msg = str(e.get("message"))
            self.errors.append(msg)
            write_record("Problem: " + msg)
            if self.cur:
                self.cur.status, self.cur.t1 = "error", time.time()
            self.say("bold red", "!", msg)
        elif k == "finish":
            for s in self.steps:
                if s.status == "run":
                    s.status, s.t1 = "done", time.time()
            self.finished, self.now = True, ""

    def tick(self) -> None:
        if self.cur:
            self.cur.done += 1

    def say(self, style: str, icon: str, text: str) -> None:
        self.recent.append((style, icon, text))

    @staticmethod
    def step_result(e: dict) -> str:
        k = e.get("event")
        if k == "fixed":
            parts = [f"{len(e.get('fixed', []))} renamed", f"{e.get('alreadyFixed', 0)} already fine"]
            if e.get("removed"):
                parts.append(f"{len(e['removed'])} to the Trash")
            if e.get("kept"):
                parts.append(f"{len(e['kept'])} kept for next time")
            return " · ".join(parts)
        if k == "added":
            already = sum(1 for s in e.get("skipped", []) if ": already in" in s)
            parts = [f"{len(e.get('added', []))} added", f"{already} already there"]
            if e.get("removed"):
                parts.append(f"{len(e['removed'])} to the Trash")
            other = len(e.get("skipped", [])) - already
            if other:
                parts.append(f"{other} skipped")
            return " · ".join(parts)
        if k == "screened":
            if not e.get("checked"):
                return "every song was checked already"
            return f"{e['checked']} checked · {len(e.get('removed', []))} wrong lyrics → Trash · {len(e.get('doubtful', []))} doubtful (kept)"
        return ""

    # -------- drawing
    def render(self, height: int):
        from rich.console import Group
        from rich.panel import Panel
        from rich.progress_bar import ProgressBar
        from rich.table import Table
        from rich.text import Text

        head = Text()
        head.append("abcd", style="bold magenta")
        head.append("  ·  getting your new songs ready for training", style="bold")
        head.append(f"   {hms(time.time() - self.t0)}", style="dim")

        def grid():
            g = Table.grid(padding=(0, 1), expand=True)
            g.add_column(width=40, no_wrap=True)
            g.add_column(width=31)
            g.add_column(ratio=1, no_wrap=True, overflow="ellipsis")
            return g

        steps = []
        for s in self.steps:
            icon = {"wait": ("○", "dim"), "run": ("▶", "bold yellow"), "done": ("✓", "bold green"), "error": ("✗", "bold red")}[s.status]
            title = Text.assemble(icon, " ", (f"{s.n}. {s.title}", "bold" if s.status == "run" else ("dim" if s.status == "wait" else "")))
            if s.status == "wait":
                bar, info = Text(""), Text("waiting", style="dim")
            else:
                total = s.total or 0
                done = min(s.done, total) if total else 0
                pulse = s.status == "run" and not total
                bar = ProgressBar(total=max(total, 1), completed=done if total else (1 if s.status != "run" else 0), width=30, pulse=pulse,
                                  complete_style="green" if s.status == "done" else ("red" if s.status == "error" else "yellow"),
                                  finished_style="green")
                took = (s.t1 or time.time()) - (s.t0 or time.time())
                if s.status == "run":
                    info = Text(f"{done}/{total}  {done / total:.0%}" if total else "starting…", style="bold")
                    left = s.left()
                    info.append(f"   {hms(took)} so far" + (f" · about {hms(left)} left" if left is not None else ""), style="dim")
                else:
                    info = Text("done" if s.status == "done" else "stopped", style="bold green" if s.status == "done" else "bold red")
                    info.append(f"   took {hms(took)}", style="dim")
            row = grid()
            row.add_row(title, bar, info)
            steps.append(row)
            sub = s.note if s.status == "run" else (s.result if s.status == "done" else "")
            if sub:
                steps.append(Text("    " + sub, style="italic dim" if s.status == "run" else "green", overflow="ellipsis", no_wrap=True))

        now = Text()
        if self.now and not self.finished:
            now.append("Now  ", style="bold yellow")
            now.append(self.now)

        rows = max(4, height - 16 - (1 if self.errors else 0))
        log = Text()
        items = list(self.recent)[-rows:]
        if not items:
            log.append("Nothing yet.", style="dim")
        for i, (style, icon, text) in enumerate(items):
            log.append(f"{icon} ", style=style if style != "dim" else "green")
            log.append(text, style="dim" if style == "dim" else "")
            if i < len(items) - 1:
                log.append("\n")

        t = self.tot
        chips = Text()
        for label, n, style in (("renamed", t["renamed"], "green"), ("added", t["added"], "cyan"), ("checked", t["checked"], "white"),
                                ("to the Trash", t["trash"] + t["wrong"], "red"), ("kept for next time", t["kept"], "yellow"),
                                ("doubtful", t["doubtful"], "yellow")):
            if n or label in ("renamed", "added", "to the Trash"):
                chips.append(f" {n} ", style=f"bold black on {style}" if n else "bold on grey23")
                chips.append(f" {label}   ")

        parts = [Panel(Group(head, Text(""), *steps), border_style="magenta", padding=(0, 1))]
        if now.plain:
            parts.append(now)
        parts.append(Panel(log, title="What happened", title_align="left", border_style="grey50", padding=(0, 1)))
        parts.append(chips)
        if self.errors:
            parts.append(Text(f"Problem: {self.errors[-1]}", style="bold red"))
        return Group(*parts)

    def closing(self):
        from rich.panel import Panel
        from rich.text import Text

        t = self.tot
        msg = Text()
        if self.errors:
            msg.append("Finished with a problem: ", style="bold red")
            msg.append(self.errors[-1] + "\n")
        else:
            msg.append("All done.  ", style="bold green")
        msg.append(f"{t['added']} new songs are ready for training")
        msg.append(f" ({t['trash'] + t['wrong']} went to the Trash, {t['kept']} kept for next time).\n")
        msg.append("Nothing was uploaded. Tell Claude when you want them sent for Kaggle.\n", style="bold")
        if RECORD_NAME:
            msg.append(f"What happened to each song: {RECORD_NAME}", style="dim")
        return Panel(msg, border_style="green" if not self.errors else "red", padding=(0, 1))


def live() -> None:
    import threading

    from rich.console import Console
    from rich.live import Live

    console = Console()
    view, lock = View(), threading.Lock()

    def draw():
        with lock:
            return view.render(console.height)

    # Live redraws 4 times a second on its own thread, so the clocks keep going while a step is quiet
    with Live(get_renderable=draw, console=console, refresh_per_second=4, transient=False, vertical_overflow="crop"):
        for e in events():
            with lock:
                view.feed(e)
        with lock:
            view.feed({"event": "finish"})
    console.print(view.closing())


if __name__ == "__main__":
    try:
        import rich  # noqa: F401

        fancy = sys.stdout.isatty()
    except ImportError:
        fancy = False
    live() if fancy else plain()
