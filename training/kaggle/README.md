# Train on a free Kaggle GPU

`mlp_kaggle.ipynb` runs the same training as the Mac (`mlp_tune.py run`: LoRA on Whisper
large-v3-turbo, check songs, early stop, test songs) on a Kaggle T4 / P100. A new model goes to your
Hugging Face model repo only when it beats the original on the test songs, so the app only ever offers
a better one.

1. **Songs → private Hugging Face dataset** (on the Mac, after adding songs as usual):
   `bash training/mac/train.sh kaggle` → `<you>/mlp-training-songs` (private; only new songs are uploaded;
   songs removed on the Mac are removed there too). Uses the token `train.sh` already saved.
2. **Kaggle, once:** phone-verify the account (Settings → Phone verification), then open the notebook
   (Create → New Notebook → File → Import Notebook → link to `mlp_kaggle.ipynb` on GitHub), and in the
   right panel set Accelerator **GPU T4 x2** (or P100) and Internet **on**. Add-ons → Secrets: `HF_TOKEN`
   = a Hugging Face *Write* token, ticked for this notebook.
3. **Each run:** Save Version → **Save & Run All (Commit)**. It runs in the background (Kaggle's limit:
   12 h per run, 30 GPU hours a week). The version's output has `latest.log` (replay it on the Mac with
   `python training/dashboard.py latest.log`), `result.json` and `split.json`.

The test / training split is shared: `push-data` merges the dataset's `split.json` into the Mac's before
uploading, and the notebook sends its own back after each run, so a song never moves between the sides.

T4 / P100 have no bf16: the trainer keeps the weights in fp32 and computes in fp16 with a loss scaler
(`amp` in the log); GPUs with bf16 (RTX 30+, A100, L4) use bf16 as before.
