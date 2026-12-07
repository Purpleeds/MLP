#!/usr/bin/env python3
"""Vocal isolation for training songs: the same HT-Demucs FT vocals ONNX model, chunking and resampling as
the app (src-tauri/src/vocals.rs), so the model trains on what it hears when MLP writes AI lyrics.

    python vocals.py --data DIR          # writes songs/<song>/vocals.wav (16 kHz mono) where it's missing

GPU (onnxruntime-gpu, CUDA) when there is one, else the CPU (slow: about 1/3 of real time on 8 cores).
Prints JSON lines like mlp_tune.py (stage / isolate / log / error).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import urllib.request
import wave
from pathlib import Path

import numpy as np

SR = 16_000
MODEL_RATE = 44_100
SEGMENT = 343_980  # 7.8 s at 44.1 kHz: the model's fixed input length
VOCALS_STEM = 3  # stems [drums, bass, other, vocals]
MODEL_URL = "https://huggingface.co/StemSplitio/htdemucs-ft-vocals-onnx/resolve/2ef0d757d3e226d0da85fb8c71514f464fcabdd0/htdemucs_ft_vocals_fp16weights.onnx"
MODEL_SHA256 = "0cbe651f535415c9d26a7bb614f7d322dd5a080fa0298f2e50f478030a994dce"  # same file as the app's catalog (ai.rs)


def emit(event: str, **kw) -> None:
    print(json.dumps({"event": event, **kw}, ensure_ascii=False), flush=True)


def transition_window(n: int) -> np.ndarray:
    """Overlap-add weights: linear fade over the first and last quarter (vocals.rs)."""
    t = n // 4
    w = np.ones(n, dtype=np.float32)
    ramp = np.arange(t, dtype=np.float32) / max(1, t - 1)
    w[:t] = ramp
    w[n - t :] = ramp[::-1]
    return w


def chunks(total: int, seg: int) -> list[tuple[int, int]]:
    stride = seg - seg // 4
    n = max(1, -(-total // stride))
    return [(i * stride, min(i * stride + seg, total)) for i in range(n) if i * stride < total]


def resample_linear(x: np.ndarray, src: int, dst: int) -> np.ndarray:
    """Linear interpolation, sample for sample like vocals.rs `resample_linear`."""
    if len(x) == 0 or src == dst:
        return x.astype(np.float32, copy=True)
    n = len(x) * dst // src
    p = np.arange(n, dtype=np.float64) * (src / dst)
    k = p.astype(np.int64)
    f = (p - k).astype(np.float32)
    a = x[np.minimum(k, len(x) - 1)]
    b = x[np.minimum(k + 1, len(x) - 1)]
    return (a + (b - a) * f).astype(np.float32)


def read_wav16(p: Path) -> np.ndarray:
    with wave.open(str(p), "rb") as w:
        if w.getsampwidth() != 2 or w.getframerate() != SR:
            raise ValueError(f"{p}: expected 16-bit {SR} Hz")
        a = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768.0
        ch = w.getnchannels()
    return a.reshape(-1, ch).mean(axis=1) if ch > 1 else a


def write_wav16(p: Path, x: np.ndarray) -> None:
    tmp = p.with_suffix(".wav.tmp")
    with wave.open(str(tmp), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())
    os.replace(tmp, p)


def fetch_model(dest: Path) -> Path:
    if dest.is_file() and hashlib.sha256(dest.read_bytes()).hexdigest() == MODEL_SHA256:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    emit("stage", stage="download", detail="Downloading the vocal isolation model (158 MB, same as the app's)…")
    tmp = dest.with_suffix(".part")
    urllib.request.urlretrieve(MODEL_URL, tmp)
    got = hashlib.sha256(tmp.read_bytes()).hexdigest()
    if got != MODEL_SHA256:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"vocal model checksum mismatch ({got[:12]}…)")
    os.replace(tmp, dest)
    return dest


class Separator:
    def __init__(self, model: Path, device: str = "auto"):
        import onnxruntime as ort

        with_cuda = device in ("auto", "cuda") and "CUDAExecutionProvider" in ort.get_available_providers()
        if with_cuda and hasattr(ort, "preload_dlls"):
            try:  # use the CUDA / cuDNN libraries that come with PyTorch
                import torch  # noqa: F401

                ort.preload_dlls()
            except Exception:
                pass
        providers = (["CUDAExecutionProvider"] if with_cuda else []) + ["CPUExecutionProvider"]
        opts = ort.SessionOptions()
        opts.log_severity_level = 3
        self.sess = ort.InferenceSession(str(model), sess_options=opts, providers=providers)
        self.device = "GPU (CUDA)" if "CUDAExecutionProvider" in self.sess.get_providers() else "CPU"
        inp = self.sess.get_inputs()[0]
        self.name = inp.name
        self.f16 = "float16" in inp.type

    def run_segment(self, planar: np.ndarray) -> np.ndarray:
        x = planar.reshape(1, 2, SEGMENT).astype(np.float16 if self.f16 else np.float32)
        out = self.sess.run(None, {self.name: x})[0]  # [1, 4, 2, SEGMENT]
        return out[0, VOCALS_STEM].astype(np.float32)  # [2, SEGMENT]

    def isolate_16k(self, mono16: np.ndarray) -> np.ndarray:
        """16 kHz mono mix → 16 kHz mono vocals of the same length (vocals.rs `isolate_16k`)."""
        mix = resample_linear(mono16, SR, MODEL_RATE)
        total = len(mix)
        window = transition_window(SEGMENT)
        out = np.zeros(total, dtype=np.float32)
        weight = np.zeros(total, dtype=np.float32)
        for a, b in chunks(total, SEGMENT):
            planar = np.zeros((2, SEGMENT), dtype=np.float32)
            planar[0, : b - a] = mix[a:b]
            planar[1, : b - a] = mix[a:b]
            v = self.run_segment(planar)
            w = window[: b - a]
            out[a:b] += 0.5 * (v[0, : b - a] + v[1, : b - a]) * w
            weight[a:b] += w
        out /= np.maximum(weight, 1e-8)
        nxt = np.concatenate([out[1:], out[-1:]])
        nxt2 = np.concatenate([out[2:], out[-1:], out[-1:]])[: len(out)]
        smoothed = (out + nxt + nxt2) / 3.0  # low-pass before decimating
        v16 = resample_linear(smoothed, MODEL_RATE, SR)
        v16 = np.resize(v16, len(mono16)) if len(v16) >= len(mono16) else np.concatenate([v16, np.zeros(len(mono16) - len(v16), np.float32)])
        return v16


def isolate_all(data: Path, device: str = "auto", model: Path | None = None) -> int:
    dirs = [d for d in sorted((data / "songs").glob("*")) if (d / "audio.wav").is_file() and (d / "song.json").is_file()]
    todo = [d for d in dirs if not (d / "vocals.wav").is_file()]
    emit("stage", stage="vocals", detail=f"Vocal isolation: {len(dirs) - len(todo)} of {len(dirs)} songs done already, {len(todo)} to go")
    if not todo:
        return 0
    sep = Separator(fetch_model(model or data / "trainer" / "htdemucs_ft_vocals_fp16weights.onnx"), device)
    emit("log", message=f"vocal isolation on {sep.device}")
    t0, secs = time.time(), 0.0
    for i, d in enumerate(todo, 1):
        x = read_wav16(d / "audio.wav")
        write_wav16(d / "vocals.wav", sep.isolate_16k(x))
        secs += len(x) / SR
        el = time.time() - t0
        emit("isolate", done=i, total=len(todo), song=d.name, audioS=round(secs), elapsedS=round(el), speed=round(secs / max(el, 1e-6), 1))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", required=True)
    ap.add_argument("--device", default="auto", choices=["auto", "cuda", "cpu"])
    ap.add_argument("--model", help="path to the ONNX file (default: downloaded into <data>/trainer)")
    a = ap.parse_args()
    try:
        return isolate_all(Path(a.data).expanduser(), a.device, Path(a.model) if a.model else None)
    except Exception as e:
        emit("error", message=f"{type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
