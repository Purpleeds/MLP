# Train on my songs, on a Mac

Runs the same Whisper fine-tune as the Windows app ("Train on my songs"), on an Apple Silicon Mac
(M1 / M2 / M3 / M4), with a live view of the training in Terminal.

![live view (sample data)](../../docs/screenshots/training-dashboard.png)

## 1. Get the songs onto the Mac

The Mac can't record songs itself (the app records what plays on the Windows PC), so bring them over in one
of two ways:

- **From the PC (recommended).** Copy these from `D:\MLP training` on the PC to a folder called
  `MLP training` in your home folder on the Mac (USB stick, AirDrop, OneDrive, Google Drive):
  - the `songs` folder (one folder per song: `audio.wav` + `song.json`),
  - `split.json` and `langs.json`, so the same songs stay the test songs.

  You end up with `~/MLP training/songs/<song>/audio.wav`.
- **Just the songs.** Drop audio files (mp3, m4a, flac, wav…) into `~/MLP training/add`. When training
  starts, each one gets its synced lyrics from LRCLIB (the lyrics database the app uses), found by artist,
  title and length; the lyrics are saved next to it as `.lrc`. Name files `Artist - Title.mp3` if they have
  no tags. Download junk in names is ignored: IDs like `[31GFU3]` or `[dQw4w9WgXcQ]` and number strings
  after them (`(feat. X)`, `(2019)`, `[MV]` stay). Songs whose synced lyrics can't be found (or whose audio can't be read) are **moved to the
  Trash** and listed in red in the live view, with the reason; only songs skipped because the internet
  was down stay for the next try. Added songs move to `add/added`.
  If you have your own timed lyrics, put them next to the song under the same name (`Song.lrc`,
  `Song.srt` or `Song.vtt`): they're used instead of LRCLIB.

More songs is what helps: with fewer than about 30 songs the model learns those songs rather than singing
in general, and it won't beat the original.

## 2. Start

Download the repository (green "Code" button → Download ZIP on GitHub, then open the zip), open
**Terminal** and run:

```bash
bash ~/Downloads/MLP-main/training/mac/train.sh
```

(or double-click `training/mac/Train MLP.command`; the first time, right-click → Open.)

The first start installs what it needs (about 2 GB, a few minutes) and downloads the Whisper model
(1.6 GB). Then training runs in the background and the live view opens. Default limit: 3 hours; for
another limit add the hours, e.g. `bash …/train.sh 5`.

| Command | What it does |
|---|---|
| `bash train.sh` | start (or show the run that's going) |
| `bash train.sh 5` | start with a 5-hour limit |
| `bash train.sh watch` | reopen the live view |
| `bash train.sh stop` | stop the run |
| `bash train.sh stats` | count songs and hours of singing |
| `bash train.sh test` | 5-minute smoke test of the whole pipeline (never used) |
| `bash train.sh hf` | connect Hugging Face (asked once on the first start) |
| `bash train.sh upload` | send the last run to Hugging Face again |

Keep the Mac **plugged in with the lid open**: the script stops idle sleep, but closing the lid sleeps
the Mac and pauses training. A MacBook Air has no fan, so it slows down a bit once it's warm.

## 3. The live view

- **Now**: step and progress bar, passes through the data, train loss (and its trend), elapsed time, time
  left (until the planned steps or the time limit, whichever comes first), GPU memory.
- **Check songs**: 2 of the training songs are kept out of training and measured every half pass
  ("checks"). The chart shows their word error (character error for Japanese / Chinese / Korean / Thai)
  for every check: ★ = best so far, yellow dots = the original model, red dashes = the early-stop line.
- **Early stop**: training stops when a check is more than 30 % above the best check (e.g. best 50 % →
  stops above 65 %). Otherwise it runs until the planned passes or the time limit.
- **Result**: at the end the best version is measured on the test songs (never trained on, never checked)
  against the original model. It's only used when it's at least 1 % better there and there are at
  least 3 test songs.

Closing the view (Ctrl+C or closing Terminal) doesn't stop training. Logs: `~/MLP training/runs/latest.log`.

## 4. The tuned model on the PC (automatic)

The first start asks once for a Hugging Face token (free account; huggingface.co/settings/tokens →
Create new token → type **Write** → copy → paste in Terminal). It creates a public model repo
`<your name>/mlp-whisper-tuned`. After every run the scores go there, and when the result says
**ADOPTED** the model goes there too (about 1.6 GB).

On the PC, once: MLP Settings → AI listening → Train on my songs → **From Hugging Face** → paste the
repo name the Mac printed (e.g. `yourname/mlp-whisper-tuned`) → Save. From then on the app checks every
6 hours (and whenever that page opens) and downloads a newer adopted model by itself; AI lyrics use it
from the next song. A model trained on the PC itself later than the Mac's one wins.

- Skipped the token? `bash train.sh hf` asks again. A failed upload: `bash train.sh upload`.
- Without Hugging Face you can still copy `~/MLP training/models` to `D:\MLP training\models` by hand.

## Choices made for the Mac

- **PyTorch with Apple's Metal backend (MPS)**, not MLX: it runs the exact same training code as the PC
  (Hugging Face Whisper + LoRA), and MLX has no ready Whisper training.
- **Model: Whisper large-v3-turbo**, the one the app uses, so the result can replace it. With LoRA only
  ~14 M weights are trained; in float32 with 2 clips per batch it needs about 6–8 GB of the 16 GB.
  float32 is the default because on M1/M2 bfloat16 is emulated (slower) and float16 can overflow;
  `--dtype bf16` saves memory if needed.
- Expect it to be roughly 10× slower than the PC's RTX 5060 Ti: about 15–25 minutes per pass through
  200 clips on an M2 Air.

Extra options go after the command, e.g. `bash train.sh 5 --check-songs 3 --stop-above 20`. All of them:
`~/MLP\ training/env-mac/bin/python training/mlp_tune.py run --help`.
