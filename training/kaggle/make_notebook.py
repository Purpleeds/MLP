#!/usr/bin/env python3
"""Writes the Kaggle notebook. Run: python3 training/kaggle/make_notebook.py training/kaggle/mlp_kaggle.ipynb"""
import json, sys
cells = []
def md(s): cells.append({"cell_type": "markdown", "metadata": {}, "source": s.strip("\n").splitlines(True)})
def code(s): cells.append({"cell_type": "code", "metadata": {"trusted": True}, "execution_count": None, "outputs": [], "source": s.strip("\n").splitlines(True)})

md("""
# MLP: train the AI lyrics model on a free Kaggle GPU

Same training as `training/mac/train.sh` (LoRA on Whisper large-v3-turbo, check songs, early stop, test
songs), on a Kaggle T4 / P100 instead of the Mac. The new model goes to your Hugging Face model repo
**only if it beats the original** on the test songs; every user's MLP app then offers it.

**Once:**
1. On the Mac: `bash ~/Downloads/MLP-main/training/mac/train.sh kaggle` sends your songs to a *private*
   Hugging Face dataset (`<you>/mlp-training-songs`). Run it again after adding songs; only new ones go up.
2. Here, right panel → **Session options**: Accelerator **GPU T4 x2** (or P100), Internet **on**
   (both need a phone-verified Kaggle account).
3. **Add-ons → Secrets → Add secret**: label `HF_TOKEN`, value = a Hugging Face token of type *Write*
   (huggingface.co/settings/tokens). Tick it so this notebook can read it.

**Each run:** **Save Version → Save & Run All (Commit)**. It runs in the background (up to 12 h, browser
can be closed); the log is in the version's output. Change the settings in the next cell first if you want.
A quick pipeline check: set `SMOKE = True` (a few minutes, never uploads a model).
""")
code("""
# ---- settings
HOURS = 10            # Kaggle ends a GPU session at 12 h; setup + measuring + export + upload fit in the rest
DATASET = "Purpleed/mlp-training-songs"     # private dataset made by `train.sh kaggle`
MODEL_REPO = "Purpleed/mlp-whisper-tuned"   # where an adopted model goes (the app's default)
VOCALS = "both"       # "both": learn from the isolated singing and the full mix, measure on the singing (how the
                      # app writes AI lyrics); "only": singing only; "off": full mix only (like the Mac)
SMOKE = False         # True: a 5-minute check of the whole pipeline (never adopted)
TOP_UP = True         # True: continue from the model in use and learn mostly the songs it hasn't heard yet
                      # (plus a few it knows); False: a fresh run on every song
# Gentler than mlp_tune's defaults: run 1 (5 passes, lr 5e-5, rank 16, 2 check songs) made a few songs loop, and
# run 4 (lr 2e-5) was best after half a pass, so: lr 1e-5 and a check every 50 steps to catch the best point.
# More flags: "--lora-part", "encoder" (only the hearing half) · "--no-augment" · "--start-from", "current" (+ "--new-songs-only")
EXTRA = ["--max-epochs", "2", "--lr", "1e-5", "--rank", "8", "--check-songs", "6", "--check-every", "50"]  # more mlp_tune.py run flags
BRANCH = "main"       # branch of github.com/Purpleeds/MLP to take the trainer from
""")
code("""
# ---- set up: GPU, token, trainer, packages, whisper-quantize (about 5 minutes)
import os, subprocess, sys, json, shutil
from pathlib import Path

WORK = Path("/tmp/mlp"); DATA = WORK / "data"; SRC = WORK / "MLP" / "training"; OUT = Path("/kaggle/working")
WORK.mkdir(parents=True, exist_ok=True)
def sh(cmd, **kw):
    print("$", cmd if isinstance(cmd, str) else " ".join(map(str, cmd)), flush=True)
    subprocess.run(cmd, shell=isinstance(cmd, str), check=True, **kw)

gpu = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"], capture_output=True, text=True)
if gpu.returncode != 0:
    raise SystemExit("No GPU. Session options → Accelerator → GPU T4 x2 (or P100), then run again.")
print("GPU:", gpu.stdout.strip().replace("\\n", " | "))
os.environ["CUDA_VISIBLE_DEVICES"] = "0"   # the trainer uses one GPU

try:
    from kaggle_secrets import UserSecretsClient
    os.environ["HF_TOKEN"] = UserSecretsClient().get_secret("HF_TOKEN").strip()
except Exception as e:
    raise SystemExit(f"No HF_TOKEN secret ({type(e).__name__}). Add-ons → Secrets → add HF_TOKEN (a Write token) and tick it.")
os.environ.update(HF_HOME=str(WORK / "hf-cache"), HF_HUB_DISABLE_TELEMETRY="1", PYTHONUNBUFFERED="1",
                  PYTORCH_CUDA_ALLOC_CONF="expandable_segments:True")

shutil.rmtree(WORK / "MLP", ignore_errors=True)
sh(["git", "clone", "-q", "--depth", "1", "--branch", BRANCH, "--filter=blob:none", "--sparse", "https://github.com/Purpleeds/MLP", str(WORK / "MLP")])
sh(["git", "-C", str(WORK / "MLP"), "sparse-checkout", "set", "training"])
# Kaggle's image has an old torchao, which makes peft refuse to add the LoRA adapters; the trainer doesn't use it.
sh(f"{sys.executable} -m pip uninstall -y -q torchao 2>&1 | tail -1 || true")
sh(f"{sys.executable} -m pip install -q -r {SRC / 'requirements.txt'} psutil 2>&1 | grep -v 'dependency conflicts\\\\|incompatible\\\\|^ *$' || true")

q = WORK / "whisper.cpp" / "build" / "bin" / "whisper-quantize"
if not q.is_file():   # q5_0 model for the app (≈ 550 MB instead of 1.6 GB); pinned to the release the app runs
    sh(["git", "clone", "-q", "--depth", "1", "--branch", "b5454", "https://github.com/ggml-org/whisper.cpp", str(WORK / "whisper.cpp")])
    sh(f"cd {WORK / 'whisper.cpp'} && cmake -B build -DBUILD_SHARED_LIBS=OFF -DWHISPER_SDL2=OFF -DWHISPER_BUILD_TESTS=OFF -DGGML_NATIVE=OFF > /dev/null && cmake --build build --target whisper-quantize -j4 > /dev/null")
print("whisper-quantize:", q.is_file())

from huggingface_hub import HfApi
who = HfApi().whoami()
print("Hugging Face:", who["name"], "· token:", (who.get("auth", {}).get("accessToken", {}) or {}).get("role"))
""")
code("""
# ---- songs from the private dataset
sh([sys.executable, str(SRC / "mlp_tune.py"), "pull-data", "--data", str(DATA), "--repo", DATASET])
(DATA / "hf.json").write_text(json.dumps({"repo": MODEL_REPO, "private": False}))   # publish() uploads here
sh([sys.executable, str(SRC / "mlp_tune.py"), "stats", "--data", str(DATA)])
""")
code("""
# ---- vocal isolation (the app's model, on the GPU); each song is done once and saved in the dataset
if VOCALS != "off":
    sh(f"{sys.executable} -m pip install -q onnxruntime-gpu 2>&1 | tail -1 || true")
    r = subprocess.run([sys.executable, "-u", str(SRC / "vocals.py"), "--data", str(DATA), "--device", "cuda"])
    if r.returncode != 0:  # never isolate on the CPU here: about real time per song, hours of GPU quota
        print(f"!! Vocal isolation failed (exit {r.returncode}); this run trains on the full mix only.")
        VOCALS = "off"
    if not SMOKE and any((DATA / "songs").glob("*/vocals.wav")):
        sh([sys.executable, str(SRC / "mlp_tune.py"), "push-vocals", "--data", str(DATA), "--repo", DATASET])
""")
code("""
# ---- train (log: /kaggle/working/latest.log; on the Mac `python training/dashboard.py latest.log` replays it)
import time
def fmt_err(v): return "—" if v is None else f"{v:.1%}"
def hms(s): s = int(s or 0); return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"

cmd = [sys.executable, "-u", str(SRC / "mlp_tune.py"), "run", "--data", str(DATA), "--device", "cuda",
       "--max-hours", str(1 if SMOKE else HOURS), "--vocals", VOCALS] +(["--quantize", str(q)] if q.is_file() else []) + (["--smoke"] if SMOKE else []) + (["--start-from", "current", "--new-songs-only"] if TOP_UP else []) + list(EXTRA)
print("$", " ".join(cmd), flush=True)
log = open(OUT / "latest.log", "w", encoding="utf-8")
p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", bufsize=1)
last_progress, result = 0.0, None
for line in p.stdout:
    log.write(line); log.flush()
    try:
        e = json.loads(line)
    except ValueError:
        print(line.rstrip()[-400:], flush=True)   # warnings / tracebacks from libraries
        continue
    k = e.get("event")
    if k == "stage":
        print(f"\\n▶ {e.get('detail')}", flush=True)
    elif k == "setup":
        print(f"device {e['device']} ({e.get('gpu')}) · weights {e['dtype']} · mixed {e.get('amp')} · {e['batch']} clips × {e['accum']} per update")
        print(f"{len(e['trainSongs'])} training songs ({e['trainClips']} clips) · {len(e['checkSongs'])} check songs · {len(e['testSongs'])} test songs ({e['testClips']} clips)", flush=True)
    elif k == "measure":
        lp = e.get("loops") or {}
        lt = f" · {lp['looped']} clips got stuck repeating, {lp['fixed']} fixed by decoding again" if lp.get("looped") else ""
        print(f"  {e['which']} model on the test songs: {e.get('metric')} {fmt_err(e.get('error'))} ({e.get('seconds')} s){lt}", flush=True)
    elif k == "progress" and (time.time() - last_progress > 120 or e["step"] == e["steps"]):
        last_progress = time.time()
        mem = f" · {e['memGB']:.1f} GB" if e.get("memGB") else ""
        print(f"  step {e['step']}/{e['steps']} · pass {e['epoch']:.2f}/{e['epochs']} · loss {e['loss']:.3f} · {e.get('secPerStep')} s/step{mem} · elapsed {hms(e.get('elapsedS'))} · left ≈ {hms(e.get('etaS'))}", flush=True)
    elif k == "check":
        tag = " (original)" if e.get("original") else (" ★ best" if e.get("improved") else "")
        print(f"  check {e['check']}: {fmt_err(e.get('error'))}{tag} · best {fmt_err(e.get('best'))}", flush=True)
    elif k == "screen":
        print(f"  screened {e['done']}/{e['total']} songs ({hms(e.get('elapsedS'))})", flush=True)
    elif k == "screened":
        print(f"  ✂ {e.get('detail')}", flush=True)
        for d in e.get("doubtful", []):
            print(f"     heard {fmt_err(d.get('hit'))} of the words · error {fmt_err(d.get('error'))}   {d['song']}", flush=True)
    elif k in ("early-stop", "stopping"):
        print(f"  ■ {e.get('detail')}", flush=True)
    elif k == "log":
        print(f"  · {e.get('message')}", flush=True)
    elif k == "error":
        print(f"✖ {e.get('message')}\\n{e.get('trace', '')}", flush=True)
    elif k == "result":
        result = e
p.wait(); log.close()

if result:
    (OUT / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=1))
    print("\\n================ RESULT")
    print(f"original {fmt_err(result.get('baseError'))} → tuned {fmt_err(result.get('tunedError'))} ({result.get('metric')}) on {result.get('heldOutSongs')} test songs; stopped: {result.get('stopped')}")
    if result.get("currentError") is not None:
        print(f"model in use now: {fmt_err(result.get('currentError'))} on the same test songs")
    for s in result.get("testBySong", []):
        print(f"   {fmt_err(s.get('baseError'))} → {fmt_err(s.get('tunedError'))}   {s['song']}")
    if result.get("adopted"):
        print(f"ADOPTED and uploaded to https://huggingface.co/{MODEL_REPO}" if result.get("publishedModel") else f"Adopted, but the upload failed: {result.get('publishError')}")
    else:
        why = ("not better than the original by the minimum gain" if not result.get("better") else
               f"not better than the model in use now ({fmt_err(result.get('currentError'))})" if result.get("beatsCurrent") is False else
               "too few test songs to judge" if not result.get("enoughToJudge") else "smoke test / other model")
        print(f"Not adopted ({why}); the model in use stays. Scores saved to {MODEL_REPO}/runs." if result.get("published") else f"Not adopted ({why}).")
    if result.get("exportError"):
        print("Export error:", result["exportError"])
else:
    print(f"The trainer ended without a result (exit code {p.returncode}); see latest.log.")
""")
code("""
# ---- keep the test / training split the same next time (new songs got their side in this run)
if result and not SMOKE:
    sh([sys.executable, str(SRC / "mlp_tune.py"), "push-split", "--data", str(DATA), "--repo", DATASET])
for n in ("split.json", "screen.json"):
    shutil.copy(DATA / n, OUT / n) if (DATA / n).is_file() else None
""")
nb = {"cells": cells, "metadata": {"kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
      "language_info": {"name": "python"}, "kaggle": {"accelerator": "nvidiaTeslaT4", "isInternetEnabled": True, "isGpuEnabled": True}},
      "nbformat": 4, "nbformat_minor": 4}
json.dump(nb, open(sys.argv[1], "w", encoding="utf-8"), ensure_ascii=False, indent=1)
