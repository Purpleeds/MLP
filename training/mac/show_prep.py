"""Prints the steps of `train.sh prep` (JSON lines from mlp_tune.py on stdin) for people, and appends a
plain-text record of what was renamed / removed to the file given as the first argument."""
import json
import sys

record = open(sys.argv[1], "a", encoding="utf-8") if len(sys.argv) > 1 else None


def note(line: str) -> None:
    print(line, flush=True)
    if record:
        record.write(line + "\n")
        record.flush()


def why_removed(items: list) -> None:
    for r in items:
        where = " (in the Trash)" if r.get("to") == "Trash" else ""
        note(f"  ✗ removed  {r['file']}{where}: {r['why']}")


for line in sys.stdin:
    try:
        e = json.loads(line)
    except ValueError:
        continue
    k = e.get("event")
    if k in ("fixing", "adding"):
        print(f"\r\033[K  {e['n']}/{e['of']}  {e['file'][:80]}", end="", flush=True)
    elif k == "fixed":
        print("\r\033[K", end="")
        for f in e.get("fixed", []):
            note(f"  ✓ {f['from']}  →  {f['to']}")
        why_removed(e.get("removed", []))
        for n in e.get("kept", []):
            note(f"  … kept for next time  {n}")
        note(f"Names: {len(e.get('fixed', []))} fixed, {len(e.get('removed', []))} removed (no synced lyrics), "
             f"{e.get('alreadyFixed', 0)} already fine" + (f", {len(e['kept'])} kept for next time" if e.get("kept") else "") + ".")
    elif k == "added":
        print("\r\033[K", end="")
        for n in e.get("added", []):
            note("  + " + n)
        why_removed(e.get("removed", []))
        note(f"Training set: {len(e.get('added', []))} songs added" + (f", {len(e['skipped'])} skipped (already there)" if e.get("skipped") else "") + ".")
    elif k == "screen":
        print(f"\r\033[K  checked {e['done']}/{e['total']} songs ({e.get('elapsedS', 0) // 60} min)", end="", flush=True)
    elif k == "screened":
        print("\r\033[K", end="")
        why_removed(e.get("removed", []))
        for d in e.get("doubtful", []):
            note(f"  ? doubtful but kept  {d['song']} (heard {d.get('hit') or 0:.0%} of the words)")
        note(e.get("detail", ""))
    elif k == "pushed":
        note(f"Uploaded: {e['songs']} songs in {e['url']} (private). Kaggle uses them on the next run.")
    elif k in ("stage", "log"):
        msg = e.get("detail") or e.get("message") or ""
        if msg:
            print("  " + msg, flush=True)
    elif k == "error":
        note("Problem: " + str(e.get("message")))
