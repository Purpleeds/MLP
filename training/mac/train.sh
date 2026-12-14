#!/bin/bash
# MLP "Train on my songs" on a Mac with Apple Silicon (M1 / M2 / M3 / M4).
#
#   bash train.sh            set up (first time), start training in the background, show the live view
#   bash train.sh 5          same, with a 5-hour limit this time (default: the settings, 3 h)
#   bash train.sh settings   change the training settings (time limit, learning rate, early stop, upload…)
#   bash train.sh menu       the settings page first, then start (what "Train MLP.command" does)
#   bash train.sh watch      reopen the live view of the current / last run
#   bash train.sh stop       stop early: it tests the best version so far, saves it if better, uploads
#   bash train.sh stop --now stop at once (nothing is tested or uploaded)
#   bash train.sh stats      how many songs / hours of singing there are
#   bash train.sh test       a 5-minute smoke test of the whole pipeline (never adopted)
#   bash train.sh hf         (re)connect your Hugging Face account (asked once on the first start)
#   bash train.sh upload     send the last run (and its model, if adopted) to Hugging Face again
#   bash train.sh kaggle     send the songs to your private Hugging Face dataset for the Kaggle notebook (training/kaggle)
#   bash train.sh prep DIR   tidy new downloads in DIR: "Artist - Title" names + lyrics from LRCLIB (none → Trash),
#                            add them, check on this Mac that the lyrics fit the singing (no → Trash); no upload
#
# Songs: ~/MLP training/songs (copied from the PC's training folder), or audio files dropped into
# ~/MLP training/add (lyrics: a same-named .lrc / .srt / .vtt, else synced lyrics are looked up on LRCLIB). Set MLP_TRAINING_DIR to use another folder.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$(dirname "$HERE")"
DATA="${MLP_TRAINING_DIR:-$HOME/MLP training}"
ENV="$DATA/env-mac"
PY="$ENV/bin/python"
LOG="$DATA/runs/latest.log"
PIDF="$DATA/runs/trainer.pid"

say() { printf '\033[1m%s\033[0m\n' "$*"; }

running() { [ -f "$PIDF" ] && kill -0 "$(cat "$PIDF")" 2>/dev/null; }

setup() {
  if [ "$(uname -s)" != "Darwin" ] || [ "$(uname -m)" != "arm64" ]; then
    echo "This script is for Apple Silicon Macs. On Windows the app trains from Settings → AI." >&2
    exit 1
  fi
  mkdir -p "$DATA/songs" "$DATA/add" "$DATA/runs"
  local stamp="$ENV/.mlp-setup-4"
  [ -x "$PY" ] && [ -f "$stamp" ] && return
  say "Setting up (once, about 2 GB; a few minutes)…"
  local UV
  UV="$(command -v uv || true)"
  [ -z "$UV" ] && [ -x "$HOME/.local/bin/uv" ] && UV="$HOME/.local/bin/uv"
  if [ -z "$UV" ]; then
    say "Installing uv (Python manager from astral.sh)…"
    curl -LsSf https://astral.sh/uv/install.sh | env UV_NO_MODIFY_PATH=1 sh
    UV="$HOME/.local/bin/uv"
  fi
  "$UV" venv --allow-existing --python 3.12 "$ENV"
  # PyTorch from PyPI includes Apple's Metal (MPS) backend on Apple Silicon.
  "$UV" pip install --python "$PY" torch -r "$SRC/requirements.txt" rich av psutil
  "$PY" - <<'EOF'
import torch
print("PyTorch", torch.__version__, "· Apple GPU (MPS):", "yes" if torch.backends.mps.is_available() else "NO")
EOF
  touch "$stamp"
}

watch() {
  if [ ! -f "$LOG" ]; then
    echo "No run yet. Start one with: bash \"$HERE/train.sh\"" >&2
    exit 1
  fi
  # Room for every panel (each song, this computer, settings): grow the Terminal window to 160 × 56 if smaller.
  if [ -t 1 ] && [ "$(tput cols 2>/dev/null || echo 200)" -lt 160 -o "$(tput lines 2>/dev/null || echo 60)" -lt 56 ]; then
    printf '\033[8;56;160t'
    sleep 0.3
  fi
  # S (twice) / Ctrl+C (twice) / closing this window: stop early, test, upload. Q: close only the view.
  "$PY" "$SRC/dashboard.py" "$LOG" --stop-file "$DATA/runs/stop" || true
  if running && [ ! -f "$DATA/runs/stop" ]; then
    echo "Live view again: bash \"$HERE/train.sh\" watch"
  fi
}

# One time: a Hugging Face token, so adopted models go to <you>/mlp-whisper-tuned and the PC app can
# download them by itself. Skipping is fine (models then stay on this Mac; `train.sh hf` asks again).
hf_connect() {
  local force="${1:-}"
  [ -z "$force" ] && [ -f "$DATA/hf.json" ] && return
  [ -t 0 ] || return 0
  echo
  say "One-time setup: send finished models to your Hugging Face account"
  echo "Then MLP on your PC downloads each new model by itself (no copying)."
  echo "  1. Open https://huggingface.co/settings/tokens and sign in"
  echo "  2. Create new token → Token type: Write → any name (e.g. MLP) → Create token → Copy"
  echo "  3. Paste it here and press Enter (it stays hidden while you paste)."
  echo "Press Enter without pasting to skip; models then stay on this Mac."
  local tok=""
  read -rs -p "Token: " tok || true
  echo
  if [ -z "$tok" ]; then
    echo '{"repo": ""}' > "$DATA/hf.json"
    echo "Skipped. Connect later with: bash \"$HERE/train.sh\" hf"
    return
  fi
  local out
  if out="$(printf '%s\n' "$tok" | HF_HOME="$DATA/hf-cache" "$PY" "$SRC/mlp_tune.py" hf-login --data "$DATA")"; then
    local repo
    repo="$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1]))["repo"])' "$DATA/hf.json")"
    say "Connected. Adopted models go to https://huggingface.co/$repo (public)."
    echo "On the PC, once: MLP Settings → AI listening → Train on my songs → \"Models from Hugging Face\":"
    echo "  paste   $repo"
  else
    printf '%s\n' "$out" | "$PY" -c 'import json,sys; [print(json.loads(l).get("message","")) for l in sys.stdin if l.strip()]' >&2
    echo "Not connected; it asks again next time (or run: bash \"$HERE/train.sh\" hf)." >&2
  fi
}

setting() { "$PY" "$SRC/train_settings.py" --data "$DATA" get "$1"; }

settings_menu() { "$PY" "$SRC/train_settings.py" --data "$DATA" || true; }

# Shows the settings for this run; S opens the menu (Enter or 5 s: start).
confirm_settings() {
  local hours="$1"
  local line
  line="$("$PY" "$SRC/train_settings.py" --data "$DATA" summary)"
  [ -n "$hours" ] && line="$hours h limit (this time) · ${line#* h limit · }"
  say "Settings: $line"
  [ -t 0 ] || return 0
  [ -n "${MLP_NO_CONFIRM:-}" ] && return 0
  local k=""
  read -r -s -n 1 -t 5 -p "Starting in 5 s. Press S to change the settings, Enter to start now. " k || true
  echo
  if [ "$k" = "s" ] || [ "$k" = "S" ]; then
    settings_menu || true
    say "Settings: $("$PY" "$SRC/train_settings.py" --data "$DATA" summary)"
  fi
}

add_dropped() {
  if find "$DATA/add" -maxdepth 3 -type f \( -iname '*.mp3' -o -iname '*.m4a' -o -iname '*.flac' -o -iname '*.wav' -o -iname '*.ogg' -o -iname '*.opus' -o -iname '*.aac' -o -iname '*.aif*' -o -iname '*.wma' -o -iname '*.mp4' -o -iname '*.webm' \) -not -path '*/added/*' 2>/dev/null | grep -q .; then
    say "Adding the songs in $DATA/add (lyrics files next to them, else synced lyrics from LRCLIB)…"
    mkdir -p "$DATA/runs"
    local flags=()
    [ "$(setting removeMissing)" = "true" ] && flags+=(--remove-missing)
    [ "$(setting lookupLyrics)" = "true" ] || flags+=(--no-lookup)
    "$PY" "$SRC/mlp_tune.py" add --data "$DATA" --from "$DATA/add" --move ${flags[@]+"${flags[@]}"} | "$PY" "$HERE/show_added.py" "$DATA/runs/added.log"
  fi
}

start() {
  local hours="$1"  # empty: the time limit from the settings
  shift
  if running; then
    say "A run is already going; showing it."
    watch
    return
  fi
  confirm_settings "$hours"
  [ "$(setting upload)" = "true" ] && hf_connect
  add_dropped
  local n
  n="$(find "$DATA/songs" -mindepth 2 -maxdepth 2 -name song.json 2>/dev/null | wc -l | tr -d ' ')"
  if [ "$n" -lt 2 ]; then
    echo "No songs yet: $DATA/songs has $n." >&2
    echo "Copy the songs folder from the PC's training folder (D:\\MLP training\\songs) there," >&2
    echo "or drop audio files (mp3, m4a, …) into $DATA/add, then run this again." >&2
    exit 1
  fi
  mkdir -p "$DATA/runs"
  [ -f "$LOG" ] && mv "$LOG" "$DATA/runs/previous.log"
  # what was just added shows in the live view's messages
  if [ -f "$DATA/runs/added.log" ]; then mv "$DATA/runs/added.log" "$LOG"; else : > "$LOG"; fi
  # Fallback to the CPU for the odd operation Metal doesn't have yet (instead of failing).
  export PYTORCH_ENABLE_MPS_FALLBACK=1
  export HF_HOME="$DATA/hf-cache" HF_HUB_DISABLE_TELEMETRY=1
  # caffeinate -i: no idle sleep while the trainer runs (keep the lid open and the Mac plugged in).
  local args=(--data "$DATA")
  [ -n "$hours" ] && args+=(--max-hours "$hours")
  nohup caffeinate -i "$PY" -u "$SRC/mlp_tune.py" run "${args[@]}" "$@" >> "$LOG" 2>"$DATA/runs/latest.err" &
  echo $! > "$PIDF"
  say "Training started (${hours:-$(setting hours)} h limit). Live view: S = stop early + upload, Q = close only the view."
  sleep 1
  watch
}

cmd="${1:-start}"
case "$cmd" in
  watch) watch ;;
  stop)
    if ! running; then
      echo "Nothing is running."
    elif [ "${2:-}" = "--now" ]; then
      pkill -KILL -P "$(cat "$PIDF")" 2>/dev/null || true
      kill "$(cat "$PIDF")" 2>/dev/null || true
      say "Stopped at once. The best version so far is in $DATA/runs/<date>/best-adapter.pt (not tested, not uploaded)."
    else
      date > "$DATA/runs/stop"
      say "Stopping early: after the current step it tests the best version, saves it if it's better and uploads the result."
      echo "Follow it: bash \"$HERE/train.sh\" watch"
    fi
    ;;
  menu)
    shift
    setup
    if running; then
      say "A run is already going; showing it."
      watch
    else
      if "$PY" "$SRC/train_settings.py" --data "$DATA" --then-start; then
        MLP_NO_CONFIRM=1 start "" "$@"
      else
        echo "Not started. Double-click Train MLP.command again when you want to train."
      fi
    fi
    ;;
  stats) setup; add_dropped; "$PY" "$SRC/mlp_tune.py" stats --data "$DATA" ;;
  setup) setup ;;
  settings) setup; settings_menu ;;
  hf) setup; hf_connect force ;;
  upload) setup; HF_HOME="$DATA/hf-cache" "$PY" "$SRC/mlp_tune.py" publish --data "$DATA" | tail -1 | "$PY" -c 'import json,sys; r=json.loads(sys.stdin.read()); print("Uploaded to https://huggingface.co/"+r["published"] if r.get("published") else "Upload failed: "+str(r.get("publishError") or r.get("message") or "not connected (bash train.sh hf)"))' ;;
  kaggle)
    setup
    hf_connect
    add_dropped
    say "Sending the songs to your private Hugging Face dataset (only new songs are uploaded)…"
    HF_HOME="$DATA/hf-cache" "$PY" "$SRC/mlp_tune.py" push-data --data "$DATA" | "$PY" -c '
import json, sys
for l in sys.stdin:
    try: e = json.loads(l)
    except ValueError: continue
    if e.get("event") == "pushed": print("Done:", e["songs"], "songs in", e["url"], "(private). Now run the Kaggle notebook.")
    elif e.get("event") in ("stage", "log"): print(e.get("detail") or e.get("message") or "")
    elif e.get("event") == "error": print("Failed:", e.get("message")); sys.exit(1)
'
    ;;
  prep)
    shift
    DIR="${1:?usage: train.sh prep FOLDER}"
    setup
    REC="$DIR/abcd results.txt"
    ERRS="$DATA/runs/prep-errors.log"
    mkdir -p "$DATA/runs"
    : > "$ERRS"
    printf '\n==== %s\n' "$(date '+%Y-%m-%d %H:%M')" >> "$REC"
    export PYTORCH_ENABLE_MPS_FALLBACK=1 HF_HOME="$DATA/hf-cache" HF_HUB_DISABLE_TELEMETRY=1
    # Room for the live view: grow the Terminal window to 130 × 42 if smaller.
    if [ -t 1 ] && [ "$(tput cols 2>/dev/null || echo 200)" -lt 130 -o "$(tput lines 2>/dev/null || echo 60)" -lt 42 ]; then
      printf '\033[8;42;130t'
      sleep 0.3
    fi
    # One live view for all three steps: each step's JSON lines go to show_prep.py, warnings to $ERRS.
    step() {  # step N TITLE command…
      local n="$1" title="$2"
      shift 2
      printf '{"event": "step", "n": %s, "of": 3, "title": "%s"}\n' "$n" "$title"
      "$@" 2>>"$ERRS" || printf '{"event": "error", "message": "Step %s stopped (exit code %s); details in %s"}\n' "$n" "$?" "$ERRS"
    }
    {
      step 1 "Fix names + find synced lyrics" "$PY" "$SRC/mlp_tune.py" fix-names --dir "$DIR"
      step 2 "Add to the training songs" "$PY" "$SRC/mlp_tune.py" add --data "$DATA" --from "$DIR" --no-lookup
      step 3 "Check the lyrics fit the singing" caffeinate -i "$PY" "$SRC/mlp_tune.py" screen --data "$DATA" --from "$DIR"
      printf '{"event": "finish"}\n'
    } | "$PY" "$HERE/show_prep.py" "$REC"
    ;;
  test) shift; setup; start 1 --smoke "$@" ;;
  [0-9]*) shift; setup; start "$cmd" "$@" ;;
  start) shift || true; setup; start "" "$@" ;;
  -*) setup; start "" "$@" ;;
  *) sed -n '2,20p' "$0"; exit 1 ;;
esac
