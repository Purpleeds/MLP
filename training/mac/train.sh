#!/bin/bash
# MLP "Train on my songs" on a Mac with Apple Silicon (M1 / M2 / M3 / M4).
#
#   bash train.sh            set up (first time), start training in the background, show the live view
#   bash train.sh 5          same, with a 5-hour limit (default 3)
#   bash train.sh watch      reopen the live view of the current / last run
#   bash train.sh stop       stop the run (the best version so far is kept in runs/<date>/best-adapter.pt)
#   bash train.sh stats      how many songs / hours of singing there are
#   bash train.sh test       a 5-minute smoke test of the whole pipeline (never adopted)
#
# Songs: ~/MLP training/songs (copied from the PC's training folder), or audio files with a
# same-named .lrc / .srt / .vtt lyrics dropped into ~/MLP training/add. Set MLP_TRAINING_DIR to use another folder.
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
  local stamp="$ENV/.mlp-setup-3"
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
  "$UV" pip install --python "$PY" torch -r "$SRC/requirements.txt" rich av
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
  "$PY" "$SRC/dashboard.py" "$LOG" || true
  if running; then
    echo "Training is still running in the background. Live view again: bash \"$HERE/train.sh\" watch"
  fi
}

add_dropped() {
  if find "$DATA/add" -maxdepth 3 -type f \( -iname '*.lrc' -o -iname '*.srt' -o -iname '*.vtt' \) -not -path '*/added/*' 2>/dev/null | grep -q .; then
    say "Adding the songs in $DATA/add…"
    "$PY" "$SRC/mlp_tune.py" add --data "$DATA" --from "$DATA/add" --move | "$PY" -c '
import json, sys
for line in sys.stdin:
    e = json.loads(line)
    for n in e.get("added", []): print("  + " + n)
    for n in e.get("skipped", []): print("  skipped " + n)
'
  fi
}

start() {
  local hours="$1"
  shift
  if running; then
    say "A run is already going; showing it."
    watch
    return
  fi
  add_dropped
  local n
  n="$(find "$DATA/songs" -mindepth 2 -maxdepth 2 -name song.json 2>/dev/null | wc -l | tr -d ' ')"
  if [ "$n" -lt 2 ]; then
    echo "No songs yet: $DATA/songs has $n." >&2
    echo "Copy the songs folder from the PC's training folder (D:\\MLP training\\songs) there," >&2
    echo "or drop audio files with same-named .lrc / .srt lyrics into $DATA/add, then run this again." >&2
    exit 1
  fi
  mkdir -p "$DATA/runs"
  [ -f "$LOG" ] && mv "$LOG" "$DATA/runs/previous.log"
  # Fallback to the CPU for the odd operation Metal doesn't have yet (instead of failing).
  export PYTORCH_ENABLE_MPS_FALLBACK=1
  export HF_HOME="$DATA/hf-cache" HF_HUB_DISABLE_TELEMETRY=1
  # caffeinate -i: no idle sleep while the trainer runs (keep the lid open and the Mac plugged in).
  nohup caffeinate -i "$PY" -u "$SRC/mlp_tune.py" run --data "$DATA" --max-hours "$hours" "$@" > "$LOG" 2>"$DATA/runs/latest.err" &
  echo $! > "$PIDF"
  say "Training started ($hours h limit). Closing the live view (Ctrl+C) doesn't stop it."
  sleep 1
  watch
}

cmd="${1:-start}"
case "$cmd" in
  watch) watch ;;
  stop)
    if running; then
      pkill -TERM -P "$(cat "$PIDF")" 2>/dev/null || true
      kill "$(cat "$PIDF")" 2>/dev/null || true
      say "Stopped. The best version so far is in $DATA/runs/<date>/best-adapter.pt (not adopted)."
    else
      echo "Nothing is running."
    fi
    ;;
  stats) setup; add_dropped; "$PY" "$SRC/mlp_tune.py" stats --data "$DATA" ;;
  setup) setup ;;
  test) shift; setup; start 1 --smoke "$@" ;;
  [0-9]*) shift; setup; start "$cmd" "$@" ;;
  start) shift || true; setup; start 3 "$@" ;;
  -*) setup; start 3 "$@" ;;
  *) sed -n '2,13p' "$0"; exit 1 ;;
esac
