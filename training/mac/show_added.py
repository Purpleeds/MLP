"""Prints `mlp_tune.py add` progress (JSON lines on stdin) for people, and writes what happened as events
for the live view (dashboard.py): a summary line and the list of songs that were removed."""
import json
import sys

summary_path = sys.argv[1]
for line in sys.stdin:
    try:
        e = json.loads(line)
    except ValueError:
        continue
    if e.get("event") == "adding":
        print(f"\r\033[K  {e['n']}/{e['of']}  {e['file'][:70]}", end="", flush=True)
    elif e.get("event") == "added":
        print("\r\033[K", end="")
        added, skipped = e.get("added", []), e.get("skipped", [])
        found, removed = e.get("lyricsFromLrclib", []), e.get("removed", [])
        for n in added:
            print("  + " + n)
        for r in removed:
            print(f"  removed  {r['file']}: {r['why']}")
        for n in skipped:
            print("  kept for next time  " + n)
        msg = f"Added {len(added)} songs ({len(found)} with lyrics found on LRCLIB)"
        msg += f"; removed {len(removed)} with no lyrics found" if removed else ""
        msg += f"; {len(skipped)} kept for next time" if skipped else ""
        print(msg + ".")
        if any(r.get("to") == "Trash" for r in removed):
            print("  Removed files are in the Trash, in case you want one back.")
        with open(summary_path, "w", encoding="utf-8") as f:
            f.write(json.dumps({"event": "log", "message": msg + "."}, ensure_ascii=False) + "\n")
            if removed:
                f.write(json.dumps({"event": "removed", "songs": removed}, ensure_ascii=False) + "\n")
