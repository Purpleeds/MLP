#!/usr/bin/env python3
"""Training settings: <data>/settings.json, read by `mlp_tune.py run` (and `add`'s options in train.sh).

    python train_settings.py --data DIR              # menu: change settings in the terminal
    python train_settings.py --data DIR summary      # one line with the settings that differ from the defaults
    python train_settings.py --data DIR get KEY      # one value (true / false for switches)

Only values that differ from the defaults are saved, so later versions can improve the defaults.
Command-line flags of mlp_tune.py still win over the file (e.g. `train.sh 5` = 5 hours this time).
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

BASE_MODEL = "openai/whisper-large-v3-turbo"  # same as mlp_train.BASE_MODEL (kept here so the menu starts fast)


@dataclass
class Opt:
    key: str
    label: str
    default: object
    kind: str  # float, int, choice, bool
    help: str
    choices: list = field(default_factory=list)  # [(value, label)]
    lo: float | None = None
    hi: float | None = None
    unit: str = ""
    dest: str | None = None  # mlp_tune.py run's argparse dest (None: not a run option)
    group: str = "Training"


AUTO = 0  # "0" means: the trainer picks (from the device / amount of data)

OPTS: list[Opt] = [
    Opt("hours", "Time limit", 3.0, "float", "Training stops in time to measure and save the result by then.", lo=0.1, hi=72, unit="h", dest="max_hours"),
    Opt("model", "Whisper model", BASE_MODEL, "choice", "Only large-v3-turbo can replace the app's model; the others are for quick experiments.",
        choices=[(BASE_MODEL, "large-v3-turbo (the app's model, 1.6 GB)"),
                 ("openai/whisper-medium", "medium (experiment, 1.5 GB, slower; never used by the app)"),
                 ("openai/whisper-small", "small (experiment, 0.5 GB, fast; never used by the app)")], dest="model"),
    Opt("lr", "Learning rate", 5e-5, "choice", "How big each correction is. Higher learns faster but can get worse after a while.",
        choices=[(1e-5, "1e-5 (gentle)"), (2e-5, "2e-5"), (5e-5, "5e-5 (default)"), (1e-4, "1e-4 (fast)"), (2e-4, "2e-4 (very fast, risky)")], dest="lr"),
    Opt("rank", "Adapter size (LoRA rank)", 16, "choice", "How much the model can change. Smaller copies your songs less.",
        choices=[(4, "4 (small)"), (8, "8"), (16, "16 (default)"), (32, "32"), (64, "64 (large, more memory)")], dest="rank"),
    Opt("batch", "Clips per step", AUTO, "choice", "Clips worked on at once. More uses more memory (Mac with 16 GB: 2).",
        choices=[(AUTO, "auto (2 on a Mac, 4 on an NVIDIA GPU)"), (1, "1"), (2, "2"), (4, "4"), (8, "8")], dest="batch"),
    Opt("clipsPerUpdate", "Clips per update", 8, "choice", "Clips averaged before the model changes. More = steadier, fewer updates.",
        choices=[(4, "4"), (8, "8 (default)"), (16, "16"), (32, "32")], dest="clips_per_update"),
    Opt("passes", "Passes through the songs", AUTO, "int", "0 = auto (2–8, fewer when there's more data). Early stop and the time limit can end it sooner.", lo=0, hi=100, dest="max_epochs"),
    Opt("varyLoudness", "Vary loudness while training", True, "bool", "Plays each clip a bit louder or quieter so the model copes with any player volume.", dest="vary_loudness"),
    Opt("redoLoops", "Redo clips that loop", True, "bool", "When the model gets stuck repeating a line, that clip is decoded again (like the app does) and leftover repeats are cut before scoring.", dest="redo_loops"),
    Opt("augment", "Vary the sound while training", True, "bool", "Plays clips a little faster or slower, with some room echo or hiss, so the model learns voices rather than these recordings.", dest="augment"),
    Opt("loraPart", "What the adapter changes", "both", "choice", "Encoder = only how it hears the voice (copies your lyrics less); decoder = only how it writes words.",
        choices=[("both", "both (default)"), ("encoder", "encoder: hearing"), ("decoder", "decoder: writing")], dest="lora_part"),
    Opt("startFrom", "Start from", "original", "choice", "current = build on the model you use now (its saved adapter), e.g. after adding many songs.",
        choices=[("original", "the original Whisper (default)"), ("current", "the current trained model")], dest="start_from"),
    Opt("screen", "Leave out songs with wrong lyrics", True, "bool", "The original model listens to 3 clips of each new song once; songs where it hears almost none of the lyrics are left out.", dest="screen"),
    Opt("checkSongs", "Check songs", 2, "int", "Training songs set aside and measured during training (needs 4+ training songs; 0 = no checks, no early stop).", lo=0, hi=10, dest="check_songs", group="Checks and early stop"),
    Opt("checkEvery", "Steps between checks", AUTO, "int", "0 = auto (twice per pass). Each check takes a minute or two.", lo=0, hi=10000, dest="check_every", group="Checks and early stop"),
    Opt("stopAbove", "Early stop", 30.0, "float", "Stop when a check is this many % above the best check (0 = never stop early).", lo=0, hi=500, unit="% above best", dest="stop_above", group="Checks and early stop"),
    Opt("minGain", "Use the new model only if better by", 1.0, "float", "On the test songs, compared with the original model.", lo=0, hi=50, unit="%", dest="min_gain", group="Checks and early stop"),
    Opt("testShare", "Test songs (share of new songs)", 20, "int", "Songs kept for the final test. Only songs added from now on; songs already sorted stay where they are.", lo=10, hi=50, unit="%", dest="test_share", group="Checks and early stop"),
    Opt("upload", "Upload results to Hugging Face", True, "bool", "Scores after every run, the model when it's used. Off: everything stays on this computer.", dest="upload", group="Songs and upload"),
    Opt("lookupLyrics", "Find lyrics on LRCLIB", True, "bool", "For songs dropped into add/ without a .lrc / .srt / .vtt file.", group="Songs and upload"),
    Opt("removeMissing", "Remove songs without lyrics", True, "bool", "Songs whose synced lyrics can't be found go to the Trash (off: they stay in add/).", group="Songs and upload"),
    Opt("dtype", "Number format", "auto", "choice", "auto = fp32 on a Mac (bf16 / fp16 are slower or unstable on Apple GPUs), bf16 on NVIDIA.",
        choices=[("auto", "auto"), ("fp32", "fp32"), ("bf16", "bf16"), ("fp16", "fp16")], dest="dtype", group="Advanced"),
]
BY_KEY = {o.key: o for o in OPTS}


def path_of(data: Path) -> Path:
    return Path(data).expanduser() / "settings.json"


def load(data: Path) -> dict:
    """All settings (defaults filled in); unknown keys and values of the wrong type are ignored."""
    vals = {o.key: o.default for o in OPTS}
    p = path_of(data)
    try:
        saved = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
    except (ValueError, OSError):
        saved = {}
    for k, v in (saved if isinstance(saved, dict) else {}).items():
        o = BY_KEY.get(k)
        if o and valid(o, v):
            vals[k] = v
    return vals


def valid(o: Opt, v) -> bool:
    if o.kind == "bool":
        return isinstance(v, bool)
    if o.kind == "choice":
        return any(v == c for c, _ in o.choices)
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return False
    return (o.lo is None or v >= o.lo) and (o.hi is None or v <= o.hi)


def save(data: Path, vals: dict) -> Path:
    p = path_of(data)
    p.parent.mkdir(parents=True, exist_ok=True)
    diff = {k: v for k, v in vals.items() if k in BY_KEY and v != BY_KEY[k].default}
    p.write_text(json.dumps(diff, indent=1) + "\n", encoding="utf-8")
    return p


def run_defaults(vals: dict) -> dict:
    """argparse defaults for `mlp_tune.py run` (auto = None)."""
    out = {}
    for o in OPTS:
        if not o.dest:
            continue
        v = vals[o.key]
        if o.key in ("batch", "passes", "checkEvery") and v == AUTO:
            v = None
        if o.key == "dtype" and v == "auto":
            v = None
        out[o.dest] = v
    return out


def show(o: Opt, v) -> str:
    if o.kind == "bool":
        return "on" if v else "off"
    if o.kind == "choice":
        return next((lbl for c, lbl in o.choices if c == v), str(v))
    if o.key in ("passes", "checkEvery") and v == AUTO:
        return "auto"
    if o.key == "stopAbove" and not v:
        return "never"
    num = f"{v:g}" if isinstance(v, float) else str(v)
    return f"{num} {o.unit}".strip()


def short(o: Opt, v) -> str:
    """Compact form for the one-line summary."""
    s = show(o, v)
    return s.split(" (")[0]


def summary(vals: dict) -> str:
    changed = [f"{BY_KEY[k].label} {short(BY_KEY[k], v)}" for k, v in vals.items() if v != BY_KEY[k].default and k != "hours"]
    head = f"{vals['hours']:g} h limit"
    return head + (" · " + " · ".join(changed) if changed else " · everything else default")


# ---------------------------------------------------------------- menu
def menu(data: Path, then_start: bool = False) -> int:
    """0 = closed with Enter (saved if changed), 3 = q (closed without saving)."""
    from rich.console import Console
    from rich.table import Table

    con = Console()
    vals = load(data)
    start = dict(vals)
    while True:
        con.clear()
        con.print("[bold]MLP · training settings[/]   [dim]" + str(path_of(data)) + "[/]")
        con.print("[dim]Used from the next run on. Changed values are marked ●.[/]\n")
        tbl = Table(show_header=False, box=None, padding=(0, 1))
        tbl.add_column(justify="right", style="bold cyan")
        tbl.add_column()
        tbl.add_column()
        tbl.add_column(style="dim")
        group = None
        for i, o in enumerate(OPTS, 1):
            if o.group != group:
                group = o.group
                tbl.add_row("", f"[bold underline]{group}[/]", "", "")
            v = vals[o.key]
            mark = "[yellow]●[/] " if v != o.default else "  "
            tbl.add_row(str(i), mark + o.label, f"[bold]{show(o, v)}[/]" if v != o.default else show(o, v), "" if v == o.default else f"default {short(o, o.default)}")
        con.print(tbl)
        enter = "save and start training" if then_start else "save and close"
        quit_ = "quit without training" if then_start else "close without saving"
        con.print(f"\n[bold]Number[/] = change it · [bold]Enter[/] = {enter} · [bold]d[/] = all back to defaults · [bold]q[/] = {quit_}")
        try:
            ans = input("> ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return 3
        if ans == "":
            if vals != start:
                p = save(data, vals)
                con.print(f"[green]Saved[/] ({p}). Used from the next run on.")
            else:
                con.print("Nothing changed.")
            return 0
        if ans in ("q", "quit", "exit"):
            con.print("Closed without saving." if vals != start else "Nothing changed.")
            return 3
        if ans in ("d", "defaults", "reset"):
            vals = {o.key: o.default for o in OPTS}
            continue
        if not ans.isdigit() or not 1 <= int(ans) <= len(OPTS):
            continue
        o = OPTS[int(ans) - 1]
        try:
            vals[o.key] = ask(con, o, vals[o.key])
        except (EOFError, KeyboardInterrupt):
            print()


def ask(con, o: Opt, cur):
    con.print(f"\n[bold]{o.label}[/]: {o.help}")
    if o.kind == "bool":
        return not cur  # a switch: choosing it flips it
    if o.kind == "choice":
        for i, (c, lbl) in enumerate(o.choices, 1):
            con.print(f"  [bold cyan]{i}[/] {lbl}" + ("  [green]← now[/]" if c == cur else ""))
        a = input("Pick a number (Enter = keep): ").strip()
        if a.isdigit() and 1 <= int(a) <= len(o.choices):
            return o.choices[int(a) - 1][0]
        return cur
    rng = f" ({o.lo:g}–{o.hi:g}{' ' + o.unit if o.unit else ''})" if o.lo is not None else ""
    while True:
        a = input(f"New value{rng}, now {show(o, cur)} (Enter = keep): ").strip().replace(",", ".")
        if not a:
            return cur
        try:
            v = float(a) if o.kind == "float" else int(a)
        except ValueError:
            con.print("[red]Type a number.[/]")
            continue
        if valid(o, v):
            return v
        con.print(f"[red]Between {o.lo:g} and {o.hi:g}.[/]")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", required=True)
    ap.add_argument("cmd", nargs="?", default="menu", choices=["menu", "summary", "get", "json"])
    ap.add_argument("key", nargs="?")
    ap.add_argument("--then-start", action="store_true", help="menu wording for: Enter starts training")
    a = ap.parse_args()
    data = Path(a.data).expanduser()
    if a.cmd == "menu":
        return menu(data, a.then_start)
    vals = load(data)
    if a.cmd == "summary":
        print(summary(vals))
    elif a.cmd == "json":
        print(json.dumps(vals))
    else:
        if a.key not in vals:
            print(f"unknown setting {a.key!r}; known: {', '.join(vals)}", file=sys.stderr)
            return 2
        v = vals[a.key]
        print(("true" if v else "false") if isinstance(v, bool) else v)
    return 0


if __name__ == "__main__":
    sys.exit(main())
