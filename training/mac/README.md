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

Download the repository (green "Code" button → Download ZIP on GitHub, then open the zip) and
**double-click `training/mac/Train MLP.command`**. Terminal opens with the settings page: change what you
like (type a number), then press **Enter** to save and start training (**q** quits without training).
The first time macOS refuses to open a file from the internet: **right-click → Open → Open** (only once).
If a run is already going, it shows that run instead.

Or from Terminal:

```bash
bash ~/Downloads/MLP-main/training/mac/train.sh
```

The first start installs what it needs (about 2 GB, a few minutes) and downloads the Whisper model
(1.6 GB). Before each start it shows the settings for 5 seconds (press **S** to change them, Enter to
start right away). Then training runs in the background and the live view opens. Default limit: 3 hours
(change it in the settings, or just for one run add the hours, e.g. `bash …/train.sh 5`).

| Command | What it does |
|---|---|
| `bash train.sh` | start (or show the run that's going) |
| `bash train.sh 5` | start with a 5-hour limit (this run only) |
| `bash train.sh settings` | change the training settings (see below) |
| `bash train.sh watch` | reopen the live view |
| `bash train.sh menu` | the settings page, then start (what `Train MLP.command` does) |
| `bash train.sh stop` | stop early: test the best version so far, save it if better, upload |
| `bash train.sh stop --now` | stop at once (nothing tested or uploaded) |
| `bash train.sh stats` | count songs and hours of singing |
| `bash train.sh test` | 5-minute smoke test of the whole pipeline (never used) |
| `bash train.sh hf` | connect Hugging Face (asked once on the first start) |
| `bash train.sh upload` | send the last run to Hugging Face again |
| `bash train.sh kaggle` | send the songs to a private Hugging Face dataset for the free Kaggle GPU notebook ([../kaggle](../kaggle/README.md)) |

Keep the Mac **plugged in with the lid open**: the script stops idle sleep, but closing the lid sleeps
the Mac and pauses training. A MacBook Air has no fan, so it slows down a bit once it's warm.

## 3. The live view

The view grows the Terminal window to 160 × 56 so everything fits; in a smaller window it leaves out the
bottom row (songs, this computer, settings).

- **Now**: step and progress bar, passes through the data, train loss (and its trend), learning rate
  (warming up / easing off), speed (seconds per step, clips a minute), clips heard so far, when the next
  check comes and how long a check takes, elapsed time, time left (until the planned steps or the time
  limit, whichever comes first).
- **Check songs**: 2 of the training songs are kept out of training and measured every half pass
  ("checks"). The chart shows their word error (character error for Japanese / Chinese / Korean / Thai)
  for every check: ★ = best so far, yellow dots = the original model, red dashes = the early-stop line.
- **Early stop**: training stops when a check is more than 30 % above the best check (e.g. best 50 % →
  stops above 65 %). Otherwise it runs until the planned passes or the time limit.
- **Training songs**: every song it learns from, with its progress through the current pass (clips done
  of its clips), how many times each of its clips has been heard so far (×3.0 = three times), and its
  recent loss (yellow = much harder than the others, green = much easier). ▶ marks the songs in the step
  running now, with the part of the song (e.g. 1:12–1:39); then come the songs started this pass, the ones
  still waiting and the finished ones (✓).
- **Songs**: each check song's error for the original model, the best version and the last check
  (green = better than the original), the list of best versions so far (check, step, error, when), and
  the test songs' error with the original model. At the end it turns into the test-song table: original
  → tuned and the change for each song.
- **This computer**: memory in use and swap (swap growing = memory is tight, close other apps), the
  trainer's own memory and CPU, GPU memory, heat (normal / warm / hot: a MacBook Air has no fan and slows
  down when hot), battery (a warning when it isn't plugged in) and free disk space.
- **Settings**: the settings of this run; the ones you changed are marked ●.
- **Result**: at the end the best version is measured on the test songs (never trained on, never checked)
  against the original model. It's only used when it's at least 1 % better there (setting) and there are
  at least 3 test songs.

**Stopping early.** Press **S** twice (or Ctrl+C twice), or just close the Terminal window: training stops
after the current step, then it does what it does at the planned end: tests the best version so far on
the test songs, saves it when it's at least 1 % better than the model in use, and uploads the result to
Hugging Face (the model only when it's better; otherwise just the scores). This keeps running in the
background after the window is closed (a few minutes); `bash train.sh watch` shows it. The Result panel
says exactly what was uploaded. **Q** closes only the view and training keeps going.
Logs: `~/MLP training/runs/latest.log`.

## 4. Settings

`bash train.sh settings` opens a menu: type a setting's number to change it, Enter to save. They're
saved in `~/MLP training/settings.json` (only what differs from the defaults) and used from the next run.

| Setting | Default | What it does |
|---|---|---|
| Time limit | 3 h | stops in time to measure and save the result by then |
| Whisper model | large-v3-turbo | the app's model; small / medium are for quick experiments and never replace it |
| Learning rate | 5e-5 | size of each correction: higher learns faster but can get worse after a while |
| Adapter size (LoRA rank) | 16 | how much the model can change; smaller copies your songs less |
| Clips per step | auto (2) | clips worked on at once; more uses more memory |
| Clips per update | 8 | clips averaged before each change; more = steadier, fewer updates |
| Passes through the songs | auto (2–8) | fewer when there's more data |
| Vary loudness | on | plays clips a bit louder / quieter so any player volume works |
| Check songs | 2 | training songs set aside for the checks (0 = no checks, no early stop) |
| Steps between checks | auto (half a pass) | each check takes a minute or two |
| Early stop | 30 % above best | 0 = never stop early |
| Use the new model only if better by | 1 % | on the test songs, against the original |
| Test songs | 20 % | share of newly added songs kept for the final test (songs already sorted stay) |
| Upload results to Hugging Face | on | off: nothing leaves the Mac (and no token is asked) |
| Find lyrics on LRCLIB | on | for songs in `add/` without a lyrics file |
| Remove songs without lyrics | on | off: they stay in `add/` |
| Number format | auto (fp32) | bf16 / fp16 save memory but are slower or unstable on Apple GPUs |

Options typed after the command still win for that run, e.g. `bash train.sh 5 --stop-above 20`
(all of them: `~/MLP\ training/env-mac/bin/python training/mlp_tune.py run --help`).

## 5. The tuned model on the PC (automatic)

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

