#!/usr/bin/env python3
"""MLP "Train on my songs", run by hand on any computer: NVIDIA (CUDA), Apple Silicon (MPS) or CPU.

Same data, split and export as mlp_train.py (which the Windows app runs), plus:
  * check songs: 1-2 of the training songs are set aside and measured every few steps ("checks"),
  * the best version so far is kept (also on disk, so a crash doesn't lose it),
  * early stop: training stops when a check is more than --stop-above % worse than the best check,
  * at the end the best version is measured on the test songs against the original model and is only
    adopted when it is at least 1 % better there (and there are enough test songs to judge).

    python mlp_tune.py add   --data DIR --from FOLDER      # audio (+ .lrc / .srt / .vtt, else LRCLIB) → songs/
    python mlp_tune.py stats --data DIR
    python mlp_tune.py run   --data DIR [--max-hours 3] [--device auto|cuda|mps|cpu] [--smoke]

`run` takes its defaults from DIR/settings.json (edit with `train_settings.py --data DIR`); flags win.

Progress is printed as JSON lines (one object per line; `dashboard.py` draws them live):
  stage, setup, measure, progress, check, best, early-stop, result, error, log.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import random
import re
import shutil
import sys
import time
import unicodedata
import wave
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mlp_train as base  # noqa: E402  (data, windows, scoring, ggml export)
import train_settings  # noqa: E402  (settings.json: defaults for `run`)
from mlp_train import SR, emit, log, song_id, windows  # noqa: E402

AUDIO_EXT = {".mp3", ".m4a", ".aac", ".flac", ".wav", ".ogg", ".opus", ".wma", ".aiff", ".aif", ".mp4", ".webm"}


# ---------------------------------------------------------------- add: audio + .lrc / .srt → training clips
LYRICS_EXT = (".lrc", ".srt", ".vtt")  # first one found next to the audio wins
def parse_lrc(text: str, dur_ms: int) -> list[dict]:
    """[mm:ss.xx] lines (several stamps per line allowed); an empty stamped line ends the line before it."""
    stamp = re.compile(r"\[(\d+):(\d+(?:[.:]\d+)?)\]")
    rows: list[tuple[int, str]] = []
    for raw in text.splitlines():
        stamps = stamp.findall(raw)
        if not stamps:
            continue
        words = stamp.sub("", raw)
        words = re.sub(r"<\d+:\d+(?:[.:]\d+)?>", "", words).strip()  # enhanced-LRC word stamps
        for m, s in stamps:
            rows.append((round((int(m) * 60 + float(s.replace(":", "."))) * 1000), words))
    rows.sort(key=lambda r: r[0])
    out = []
    for i, (start, words) in enumerate(rows):
        if not words:
            continue
        nxt = rows[i + 1][0] if i + 1 < len(rows) else dur_ms
        end = max(start + 500, min(nxt - 50, start + 10_000))
        out.append({"start": start, "end": end, "text": words, "trusted": True, "timing": "lyrics"})
    return out


def parse_subtitles(text: str, dur_ms: int) -> list[dict]:
    r"""SubRip (.srt) / WebVTT (.vtt) cues: each cue is one line with its own start and end.

    00:01:02,500 --> 00:01:05,000   (also 01:02.500, "." or ","; cue settings after the end time ignored)
    Formatting (<i>, <font …>, {\an8}) and music notes are removed; a cue's text lines are joined.
    """
    t = r"(?:(\d+):)?(\d{1,2}):(\d{2})[,.](\d{1,3})"
    timing = re.compile(t + r"\s*-->\s*" + t)

    def ms(h, m, s_, f):
        return ((int(h or 0) * 60 + int(m)) * 60 + int(s_)) * 1000 + int(f.ljust(3, "0")[:3])

    out = []
    for block in re.split(r"\n\s*\n", text.replace("\r\n", "\n").replace("\r", "\n")):
        rows = block.strip().split("\n")
        k = next((i for i, r in enumerate(rows) if timing.search(r)), None)
        if k is None:
            continue
        g = timing.search(rows[k]).groups()
        start, end = ms(*g[:4]), ms(*g[4:])
        cue = [re.sub(r"<[^>]*>|\{[^}]*\}", "", r) for r in rows[k + 1 :]]
        cue = [re.sub(r"[♪♫♬♩#]+", " ", r).strip(" -–") for r in cue]
        joined = " ".join(" ".join(r.split()) for r in cue if r.strip())
        if not joined or end <= start:
            continue
        out.append({"start": start, "end": min(end, dur_ms or end), "text": joined, "trusted": True, "timing": "lyrics"})
    out.sort(key=lambda l: l["start"])
    return out


def read_text_any(p: Path) -> str:
    """Subtitle files come in many encodings: UTF-8 / UTF-16 (BOM), else Shift-JIS, else Windows-1252."""
    raw = p.read_bytes()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16")
    for enc in ("utf-8-sig", "cp932"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            pass
    return raw.decode("cp1252", errors="replace")


def read_lyrics(p: Path, dur_ms: int) -> list[dict]:
    text = read_text_any(p)
    return parse_lrc(text, dur_ms) if p.suffix.lower() == ".lrc" else parse_subtitles(text, dur_ms)


def script_lang(lines: list[str]) -> str | None:
    t = "".join(lines)
    if re.search(r"[぀-ヿ]", t):
        return "ja"
    if re.search(r"[가-힯]", t):
        return "ko"
    if re.search(r"[一-鿿]", t):
        return "zh"
    return None


def decode_16k(path: Path):
    """Any audio file → 16 kHz mono float32 (PyAV ships its own FFmpeg)."""
    import av
    import numpy as np

    parts = []
    with av.open(str(path)) as f:
        stream = next(s for s in f.streams if s.type == "audio")
        rs = av.AudioResampler(format="s16", layout="mono", rate=SR)
        for frame in f.decode(stream):
            for o in rs.resample(frame):
                parts.append(o.to_ndarray().reshape(-1))
        for o in rs.resample(None):
            parts.append(o.to_ndarray().reshape(-1))
    a = np.concatenate(parts) if parts else np.zeros(0, dtype="int16")
    return a.astype("int16"), {k.lower(): v for k, v in (f.metadata or {}).items()}


def write_wav(path: Path, samples) -> None:
    tmp = path.with_suffix(".wav.tmp")
    with wave.open(str(tmp), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(samples.tobytes())
    os.replace(tmp, path)


def safe_name(s: str) -> str:
    s = "".join(" " if (ord(c) < 32 or c in '<>:"/\\|?*') else c for c in s)
    return " ".join(s.split()).strip(". ")[:60]


# ---- LRCLIB: synced lyrics for songs dropped in without a lyrics file (same database the app uses)
LRCLIB = os.environ.get("MLP_LRCLIB_URL", "https://lrclib.net").rstrip("/")
LRCLIB_CLIENT = "MLP training (https://github.com/Purpleeds/MLP)"  # app name only, nothing personal
_lrclib_last = 0.0


def lrclib_get(path: str, params: dict):
    """GET <LRCLIB>/api/<path> → JSON (None on 404). Requests are ≥ 0.6 s apart; 429 waits Retry-After."""
    import urllib.error
    import urllib.parse

    global _lrclib_last
    url = f"{LRCLIB}/api/{path}?{urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, '')})}"
    for attempt in range(3):
        time.sleep(max(0.0, _lrclib_last + 0.6 - time.time()))
        _lrclib_last = time.time()
        req = urllib.request.Request(url, headers={"Lrclib-Client": LRCLIB_CLIENT, "User-Agent": LRCLIB_CLIENT})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code == 429 and attempt < 2:
                time.sleep(min(60, float(e.headers.get("Retry-After") or 10)))
                continue
            raise
    return None


_ID = r"[\[\(\{]\s*([A-Za-z0-9_-]{5,20})\s*[\]\)\}]"


def strip_ids(name: str) -> str:
    """Download junk out of a file name: bracketed IDs like "[31GFU3]" / "[dQw4w9WgXcQ]" (letters and digits,
    no spaces), with any number string right after them, and a long number string at the end. Real parts
    like "(feat. X)", "(2019)" or "[MV]" stay."""

    def is_id(m: re.Match) -> bool:
        c = m.group(1)
        digits = sum(ch.isdigit() for ch in c)
        mixed = any(ch.isupper() for ch in c) and any(ch.islower() for ch in c)
        return any(ch.isalpha() for ch in c) and (digits >= 2 or (len(c) == 11 and mixed))

    out = re.sub(_ID + r"(?:[\s_.-]*\d+)?", lambda m: " " if is_id(m) else m.group(0), name)
    out = re.sub(r"[\s_.-]+\d{6,}\s*$", "", out)
    out = " ".join(out.split()).strip(" -_.")
    return out or name


def clean_title(t: str) -> str:
    """'Song (Official Video) [4K]' → 'Song' (bracketed extras that aren't part of the name)."""
    t = re.sub(r"\s*[\(\[【（][^\)\]】）]*(official|video|audio|lyric|mv|m/v|hd|4k|remaster|visualizer|full ver)[^\)\]】）]*[\)\]】）]", "", t, flags=re.I)
    return " ".join(t.split()).strip(" -")


def _fold(s: str) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFKC", s or "").casefold() if ch.isalnum())


def find_lrclib(artist: str, title: str, dur_ms: int, hint: str = "") -> tuple[dict | None, str]:
    """The LRCLIB record with synced lyrics for this song: exact lookup (±2 s), then search by title + artist /
    free text, then (no artist known) by the title alone, keeping results within 3 s of the audio's length.
    hint: a likely artist (e.g. the YouTube channel) that wins among several title-only matches.
    Returns (record, why not)."""
    secs = round(dur_ms / 1000)
    title_c = clean_title(title)
    tries = []
    if artist and title_c:
        rec = lrclib_get("get", {"artist_name": artist, "track_name": title_c, "duration": secs})
        if rec and rec.get("syncedLyrics"):
            return rec, ""
        tries.append(rec)
        tries += lrclib_get("search", {"track_name": title_c, "artist_name": artist}) or []
    tries += lrclib_get("search", {"q": f"{artist} {title_c}".strip()}) or []
    close = lambda rs: [r for r in rs if r and abs((r.get("duration") or 0) - dur_ms / 1000) <= 3]  # noqa: E731
    synced = [r for r in close(tries) if r.get("syncedLyrics")]
    if not synced and artist and title_c:  # the artist may be a channel name that isn't the singer
        tries += lrclib_get("search", {"track_name": title_c}) or []
        synced = [r for r in close(tries) if r.get("syncedLyrics")]
    if synced:
        h = _fold(hint or artist)
        def rank(r):
            a = _fold(r.get("artistName", ""))
            same = bool(h) and bool(a) and (a in h or h in a)
            return (not same, abs(r["duration"] - dur_ms / 1000))
        return min(synced, key=rank), ""
    if any(r.get("instrumental") for r in close(tries)):
        return None, "LRCLIB lists it as instrumental"
    if any(r.get("plainLyrics") for r in close(tries)):
        return None, "LRCLIB only has untimed lyrics for it"
    return None, f"no synced lyrics on LRCLIB for “{title_c}”" + (f" by {artist}" if artist else "") + " (rename the file “Artist - Title” if that's wrong)"


def find_synced_lyrics(artist: str, title: str, dur_ms: int) -> tuple[str | None, str]:
    """LRCLIB synced lyrics for this song. Returns (LRC text, why not)."""
    rec, why = find_lrclib(artist, title, dur_ms)
    return (rec["syncedLyrics"], "") if rec else (None, why)


# ---- fixing download names: "Title [videoId].mp3" → "Artist - Title.mp3" with its .lrc next to it
def youtube_channel(name: str) -> str:
    """The YouTube channel of a downloaded video ("… [videoId].mp3"), cleaned up as an artist name; "" if unknown."""
    import urllib.parse

    m = re.search(r"[\[(]([A-Za-z0-9_-]{11})[\])]", name)
    if not m:
        return ""
    url = "https://www.youtube.com/oembed?" + urllib.parse.urlencode({"url": f"https://www.youtube.com/watch?v={m.group(1)}", "format": "json"})
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": LRCLIB_CLIENT}), timeout=15) as r:
            author = json.loads(r.read().decode("utf-8")).get("author_name", "")
    except Exception:
        return ""
    return clean_channel(author)


def clean_channel(author: str) -> str:
    """'Ado - Topic' → 'Ado', 'TaylorSwiftVEVO' → 'TaylorSwift', 'YOASOBI Official' → 'YOASOBI'."""
    a = re.sub(r"\s*-\s*Topic$", "", author or "")
    a = re.sub(r"VEVO$", "", a)
    a = re.sub(r"[\s/|]*(official( youtube)?( channel)?|オフィシャル.*|公式.*|チャンネル|channel|music)$", "", a, flags=re.I)
    return " ".join(a.split()).strip(" -_|")


def fix_names(src: Path, remove_missing: bool = True) -> dict:
    """Every audio file in SRC (not in subfolders) gets its singer and title from LRCLIB and is renamed
    "Artist - Title.ext" with the synced lyrics saved next to it as "Artist - Title.lrc". The artist comes
    from the name ("Artist - Title") or, for downloads named "Title [videoId]", the YouTube channel; LRCLIB
    has the final say. A file with no synced lyrics anywhere goes to the Trash (remove_missing)."""
    fixed, removed, kept, ok = [], [], [], []
    files = sorted(p for p in src.iterdir() if p.is_file() and p.suffix.lower() in AUDIO_EXT and not p.name.startswith("."))
    for i, audio_p in enumerate(files):
        emit("fixing", n=i + 1, of=len(files), file=audio_p.name)

        def item(result: str, _f: str = audio_p.name, **kw) -> None:  # one line per file for the live view
            emit("fix-item", file=_f, result=result, **kw)

        lrc_p = next((q for q in (audio_p.with_suffix(e) for e in LYRICS_EXT) if q.is_file()), None)
        stem = strip_ids(audio_p.stem)
        if " - " in stem and lrc_p is not None and stem == audio_p.stem:
            ok.append(audio_p.name)  # already "Artist - Title" with its lyrics (an earlier run)
            item("ok")
            continue
        why = "can't read how long it is"
        try:
            import av

            with av.open(str(audio_p)) as f:
                dur = round((f.duration or 0) / 1000)
                tags = {k.lower(): v for k, v in (f.metadata or {}).items()}
        except Exception as e:
            dur, tags = 0, {}
            why = f"can't read the audio ({e})"
        if dur < 30_000:
            why = "shorter than 30 s" if dur else why
            if remove_missing:
                where = remove_file(audio_p)
                removed.append({"file": audio_p.name, "why": why, "to": where})
                item("removed", why=why, to=where)
            else:
                kept.append(f"{audio_p.name}: {why}")
                item("kept", why=why)
            continue
        artist, title = (stem.split(" - ", 1) + [""])[:2] if " - " in stem else ("", stem)
        title = strip_ids(tags.get("title") or title or stem)
        artist = strip_ids(tags.get("artist") or artist) if (tags.get("artist") or artist) else ""
        channel = "" if artist else youtube_channel(audio_p.name)
        try:
            rec, why = find_lrclib(artist or channel, title, dur, hint=channel)
        except Exception as e:
            kept.append(f"{audio_p.name}: couldn't reach LRCLIB ({e}); tried again next time")
            item("kept", why="couldn't reach LRCLIB; tried again next time")
            continue
        if not rec:
            if remove_missing:
                where = remove_file(audio_p)
                if lrc_p:
                    remove_file(lrc_p)
                removed.append({"file": audio_p.name, "why": why, "to": where})
                item("removed", why=why, to=where)
            else:
                kept.append(f"{audio_p.name}: {why}")
                item("kept", why=why)
            continue
        name = safe_name(f"{rec.get('artistName') or artist or channel} - {rec.get('trackName') or title}") or safe_name(stem)
        new_audio = audio_p.with_name(name + audio_p.suffix.lower())
        if new_audio != audio_p and new_audio.exists():
            kept.append(f"{audio_p.name}: “{new_audio.name}” is already here (same song twice?)")
            item("kept", why=f"“{new_audio.name}” is already here (same song twice?)")
            continue
        if lrc_p and lrc_p.with_name(name + ".lrc") != lrc_p:
            remove_file(lrc_p)  # an old lyrics file under the old name
        audio_p.rename(new_audio)
        new_audio.with_suffix(".lrc").write_text(rec["syncedLyrics"], encoding="utf-8")
        fixed.append({"from": audio_p.name, "to": new_audio.name})
        item("fixed", to=new_audio.name)
    return {"fixed": fixed, "removed": removed, "kept": kept, "alreadyFixed": len(ok)}


def remove_file(p: Path) -> str:
    """Into the Trash on a Mac (recoverable), else deleted. Returns where it went."""
    trash = Path.home() / ".Trash"
    if sys.platform == "darwin" and trash.is_dir():
        dest = trash / p.name
        if dest.exists():
            dest = trash / f"{p.stem} {datetime.now().strftime('%H%M%S')}{p.suffix}"
        shutil.move(str(p), str(dest))
        return "Trash"
    shutil.rmtree(p) if p.is_dir() else p.unlink()
    return "deleted"


def norm_title(title: str) -> str:
    """Case, accents, punctuation, spaces and bracketed extras ("(Official Video)", "[MV]") ignored."""
    t = unicodedata.normalize("NFKC", strip_ids(title or "")).casefold()
    t = re.sub(r"\s*[(\[【（][^)\]】）]*[)\]】）]", "", t)
    return "".join(ch for ch in unicodedata.normalize("NFKD", t) if ch.isalnum())


def known_songs(data: Path) -> list[tuple[str, int, str]]:
    out = []
    for f in (data / "songs").glob("*/song.json"):
        try:
            m = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        out.append((norm_title(m.get("title", "")), int(m.get("durationMs") or 0), f.parent.name))
    return out


def same_song(known: list[tuple[str, int, str]], title: str, dur_ms: int, tol_ms: int = 5000) -> str | None:
    """Folder name of a song already in the set with the same title and about the same length."""
    t = norm_title(title)
    if not t:
        return None
    return next((name for kt, kd, name in known if kt == t and abs(kd - dur_ms) <= tol_ms), None)


def add_songs(data: Path, src: Path, move_done: bool = False, lookup: bool = True, remove_missing: bool = False) -> dict:
    """Each audio file becomes songs/<title - artist [file]>/ with its lyrics: a same-named .lrc / .srt / .vtt
    next to it, else (lookup) synced lyrics from LRCLIB, saved next to it as <name>.lrc.

    remove_missing: a file that can't become a training song (no synced lyrics anywhere, unreadable, too
    short) is removed together with its lyrics file, and listed under `removed`. Files that only failed
    because LRCLIB couldn't be reached stay for the next try."""
    added, skipped, found, removed = [], [], [], []

    def skip(audio_p: Path, why: str, lyrics_p: Path | None = None, keep: bool = False) -> None:
        if remove_missing and not keep:
            try:
                for q in (audio_p, lyrics_p):
                    if q and q.exists():
                        where = remove_file(q)
                removed.append({"file": audio_p.name, "why": why, "to": where})
                emit("add-item", file=audio_p.name, result="removed", why=why, to=where)
                return
            except OSError as e:
                why += f" (couldn't remove it: {e})"
        skipped.append(f"{audio_p.name}: {why}")
        emit("add-item", file=audio_p.name, result="skipped", why=why)

    known = known_songs(data)  # [(normalised title, duration ms, folder)] of songs already in the set
    done_dir = src / "added"
    files = sorted(p for p in src.rglob("*") if p.suffix.lower() in AUDIO_EXT and not p.name.startswith(".") and done_dir not in p.parents)
    for i, audio_p in enumerate(files):
        emit("adding", n=i + 1, of=len(files), file=audio_p.name)
        lrc_p = next((q for q in (audio_p.with_suffix(e) for e in LYRICS_EXT + tuple(e.upper() for e in LYRICS_EXT)) if q.is_file()), None)
        if lrc_p is None and not lookup:
            skip(audio_p, f"no {audio_p.stem}.lrc / .srt / .vtt next to it", keep=True)
            continue
        try:
            samples, tags = decode_16k(audio_p)
        except Exception as e:
            skip(audio_p, f"can't read the audio ({e})", lrc_p)
            continue
        dur = round(len(samples) * 1000 / SR)
        if dur < 30_000:
            skip(audio_p, "shorter than 30 s", lrc_p)
            continue
        stem = strip_ids(audio_p.stem)
        artist, title = (stem.split(" - ", 1) + [""])[:2] if " - " in stem else ("", stem)
        title = strip_ids(tags.get("title") or title or stem)
        artist = strip_ids(tags.get("artist") or artist) if (tags.get("artist") or artist) else ""
        twin = same_song(known, title, dur)
        if twin:  # a second copy would put one song in both the training and the test songs
            skip(audio_p, f"already in the training set as “{twin}”", lrc_p, keep=True)
            continue
        lines = read_lyrics(lrc_p, dur) if lrc_p else []
        given = lrc_p  # an unreadable lyrics file is moved / removed with the song too
        if len(lines) < 4 and lookup:
            why_file = f"{lrc_p.name} unreadable, " if lrc_p else ""
            offline = False
            try:
                lrc, why = find_synced_lyrics(artist, title, dur)
            except Exception as e:
                lrc, why, offline = None, f"couldn't reach LRCLIB ({e}); it's tried again next time", True
            if lrc:
                lines = parse_lrc(lrc, dur)
                saved = audio_p.with_suffix(".lrc")
                if not saved.exists():
                    saved.write_text(lrc, encoding="utf-8")
                    lrc_p = saved
                found.append(audio_p.name)
            else:
                skip(audio_p, why_file + why, lrc_p, keep=offline)
                continue
        if len(lines) < 4:
            skip(audio_p, f"fewer than 4 timed lines in {lrc_p.name if lrc_p else 'the lyrics'}", lrc_p)
            continue
        key = f"file:{base.stable_hash(audio_p.name + str(dur)):08x}"
        folder = data / "songs" / f"{safe_name(title + (' - ' + artist if artist else '')) or 'song'} [{key[5:]}]"
        folder.mkdir(parents=True, exist_ok=True)
        write_wav(folder / "audio.wav", samples)
        meta = {
            "format": "MLP training clip",
            "version": 1,
            "songKey": key,
            "title": title,
            "artist": artist,
            "album": tags.get("album", ""),
            "durationMs": dur,
            "source": "file",
            "lang": script_lang([l["text"] for l in lines]),
            "lines": lines,
            "app": "mlp_tune add",
            "file": audio_p.name,
            "covered": [[0, dur]],
            "savedUnix": int(time.time()),
        }
        (folder / "song.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
        added.append(folder.name)
        emit("add-item", file=audio_p.name, result="added", name=folder.name)
        known.append((norm_title(title), dur, folder.name))
        if move_done:
            done_dir.mkdir(exist_ok=True)
            for p in {audio_p, lrc_p, given} - {None}:
                if p.exists():
                    shutil.move(str(p), str(done_dir / p.name))
    return {"added": added, "skipped": skipped, "lyricsFromLrclib": found, "removed": removed}


# ---------------------------------------------------------------- model on any device
def bf16_native(torch) -> bool:
    """True when the GPU computes bf16 in hardware (compute capability 8.0+). T4 / P100 / V100 only emulate it, slowly."""
    try:
        return torch.cuda.is_available() and torch.cuda.get_device_capability()[0] >= 8
    except Exception:
        return False


def default_dtype(device: str) -> str:
    import torch

    if device == "cuda":
        return "bf16" if bf16_native(torch) else "fp32"  # fp32 weights + fp16 autocast + loss scaling
    return "fp32"


def amp_name(device: str) -> str | None:
    import torch

    return ("bf16" if bf16_native(torch) else "fp16") if device == "cuda" else None


def gpu_name(device: str) -> str | None:
    import torch

    try:
        return torch.cuda.get_device_name(0) if device == "cuda" else None
    except Exception:
        return None


def pick_device(want: str) -> str:
    import torch

    if want in ("auto", "cuda") and torch.cuda.is_available():
        return "cuda"
    if want in ("auto", "mps") and torch.backends.mps.is_available():
        return "mps"
    if want in ("auto", "cpu"):
        return "cpu"
    raise SystemExit(f"{want} isn't available on this computer (torch {torch.__version__}).")


class Env(base.Env):
    """mlp_train.Env, but any model id / device / dtype."""

    def __init__(self, data: Path, model_id: str, device: str, dtype: str):
        os.environ.setdefault("HF_HOME", str(data / "hf-cache"))
        os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
        import torch
        from transformers import WhisperForConditionalGeneration, WhisperProcessor
        from transformers.models.whisper.tokenization_whisper import LANGUAGES

        self.torch = torch
        self.dev = device
        self.dtype = {"bf16": torch.bfloat16, "fp16": torch.float16, "fp32": torch.float32}[dtype]
        # Mixed precision on NVIDIA: bf16 where the GPU has it (RTX 30+ / A100 / L4), else fp16 with a
        # loss scaler (T4 / P100 / V100, e.g. Kaggle and Colab), with the weights kept in fp32.
        self.amp = (torch.bfloat16 if bf16_native(torch) else torch.float16) if device == "cuda" else None
        self.model_id = model_id
        self.loops = {"looped": 0, "fixed": 0}
        emit("stage", stage="load", detail=f"Loading {model_id} (downloaded once)…")
        self.proc = WhisperProcessor.from_pretrained(model_id)
        self.tok = self.proc.tokenizer
        self.model = WhisperForConditionalGeneration.from_pretrained(model_id, dtype=self.dtype).to(device)
        self.model.config.use_cache = False
        self.sot = self.tok.convert_tokens_to_ids("<|startoftranscript|>")
        self.eot = self.tok.convert_tokens_to_ids("<|endoftext|>")
        self.transcribe = self.tok.convert_tokens_to_ids("<|transcribe|>")
        self.notimestamps = self.tok.convert_tokens_to_ids("<|notimestamps|>")
        self.ts0 = self.tok.convert_tokens_to_ids("<|0.00|>")
        self.langs = {c: self.tok.convert_tokens_to_ids(f"<|{c}|>") for c in LANGUAGES}
        self.langs = {c: i for c, i in self.langs.items() if i is not None and i != self.tok.unk_token_id}

    def autocast(self):
        if self.amp is not None:
            return self.torch.autocast("cuda", dtype=self.amp)
        return contextlib.nullcontext()

    def features(self, audio):
        f = self.proc.feature_extractor(audio, sampling_rate=SR, return_tensors="pt").input_features
        return f.to(self.dev, dtype=self.dtype)

    # A clip whose text loops is decoded again: beam search, then sampling (whisper.cpp's fallback in the app).
    redo_loops = True
    LOOP_RETRIES = ({"num_beams": 5}, {"do_sample": True, "temperature": 0.6, "top_k": 0})

    def _decode(self, feats, lang: str, **kw) -> list[str]:
        torch = self.torch
        with torch.no_grad(), self.autocast():
            out = self.model.generate(input_features=feats, language=lang, task="transcribe", max_new_tokens=220, use_cache=True, **({"num_beams": 1} | kw))
        return [t.strip() for t in self.tok.batch_decode(out, skip_special_tokens=True)]

    def generate(self, audios: list, lang: str) -> list[str]:
        torch = self.torch
        feats = torch.cat([self.features(a) for a in audios])
        hyps = self._decode(feats, lang)
        char = lang in base.CJK
        if self.redo_loops:
            bad = [i for i, h in enumerate(hyps) if base.looped(h, char)]
            self.loops["looped"] += len(bad)
            for kw in self.LOOP_RETRIES:
                if not bad:
                    break
                still = []
                for i, h in zip(bad, self._decode(feats[bad], lang, **kw)):
                    if base.looped(h, char):
                        still.append(i)
                    else:
                        hyps[i] = h
                        self.loops["fixed"] += 1
                bad = still
        return [base.trim_loops(h, char) for h in hyps]

    def loss(self, feats, labels, per_clip: bool = False):
        """Cross-entropy computed in float32 (fp16 / bf16 logits overflow or lose precision).

        per_clip: also return each clip's own loss (for the live view's per-song progress)."""
        torch = self.torch
        from transformers.models.whisper.modeling_whisper import shift_tokens_right

        cfg = self.model.config
        dec_in = shift_tokens_right(labels.masked_fill(labels == -100, cfg.pad_token_id), cfg.pad_token_id, cfg.decoder_start_token_id)
        with self.autocast():
            logits = self.model(input_features=feats, decoder_input_ids=dec_in).logits
        ce = torch.nn.functional.cross_entropy(logits.float().reshape(-1, logits.shape[-1]), labels.reshape(-1), ignore_index=-100, reduction="none").reshape(labels.shape)
        tokens = (labels != -100).sum(1)
        loss = ce.sum() / tokens.sum().clamp(min=1)  # = the mean over all label tokens of the batch
        if per_clip:
            return loss, (ce.detach().sum(1) / tokens.clamp(min=1)).tolist()
        return loss

    def memory_gb(self) -> float | None:
        torch = self.torch
        try:
            if self.dev == "cuda":
                return torch.cuda.max_memory_allocated() / 2**30
            if self.dev == "mps":
                return torch.mps.driver_allocated_memory() / 2**30
        except Exception:
            pass
        return None

    def free(self) -> None:
        import gc

        gc.collect()
        with contextlib.suppress(Exception):
            if self.dev == "cuda":
                self.torch.cuda.empty_cache()
            elif self.dev == "mps":
                self.torch.mps.empty_cache()


def check_songs(train_s: list[dict], n: int) -> tuple[list[dict], list[dict]]:
    """The n training songs with the lowest hash become check songs (same ones every run)."""
    if n <= 0 or len(train_s) < 4:
        return train_s, []
    ranked = sorted(train_s, key=lambda s: base.stable_hash("check:" + song_id(s)))
    chk = {song_id(s) for s in ranked[:n]}
    return [s for s in train_s if song_id(s) not in chk], [s for s in train_s if song_id(s) in chk]


def song_name(s: dict) -> str:
    return s.get("title") or song_id(s)


class Clips:
    """Clip audio from the mix (audio.wav) or the isolated singing (vocals.wav, made by vocals.py).

    mode "off": always the mix. "only": vocals wherever a song has them. "both": training clips are the
    vocals or the mix at random (so the model copes with either), measuring uses the vocals, which is
    what the app transcribes when it writes AI lyrics with vocal isolation on.
    """

    def __init__(self, mode: str = "off"):
        self.mode = mode
        self.mix: dict = {}
        self.voc: dict = {}

    def vocals_of(self, song: dict) -> Path | None:
        p = song["dir"] / "vocals.wav"
        return p if self.mode != "off" and p.is_file() else None

    def get(self, song: dict, a: float, b: float, train: bool = False):
        v = self.vocals_of(song)
        if v is not None and (self.mode == "only" or not train or random.random() < 0.5):
            return base.clip_audio(self.voc, {**song, "audio": v}, a, b)
        return base.clip_audio(self.mix, song, a, b)

    def mixed(self, song: dict, a: float, b: float):
        return base.clip_audio(self.mix, song, a, b)


def evaluate_songs(env, ws: list[dict], by_id: dict, clips: Clips, langs: dict, batch: int) -> dict:
    """Like mlp_train.evaluate (pooled error over all clips), plus the error of each song."""
    per: dict[str, list] = {}
    by_lang: dict[str, list[dict]] = {}
    for w in ws:
        by_lang.setdefault(langs[w["song"]], []).append(w)
    for lang, group in by_lang.items():
        for i in range(0, len(group), batch):
            part = group[i : i + batch]
            hyps = env.generate([clips.get(by_id[w["song"]], w["from"], w["to"]) for w in part], lang)
            for w, h in zip(part, hyps):
                per.setdefault(w["song"], []).append((base.join_text(w["lines"], lang), h, lang))
    pairs = [p for v in per.values() for p in v]
    res = base.score(pairs)
    res["examples"] = [{"ref": r, "hyp": h} for r, h, _ in pairs[:3]]
    res["songs"] = [{"song": song_name(by_id[k]), "clips": len(v), **{x: y for x, y in base.score(v).items() if x in ("error", "units")}} for k, v in per.items()]
    return res


# ---------------------------------------------------------------- screening out songs with the wrong lyrics
# A song whose file had no artist can get another song's lyrics from LRCLIB (a cover in another language,
# romaji instead of kana, a different song with the same title). The original model then scores ~100 % on
# it, and training on it teaches nonsense. Before training, the original model hears a few clips of every
# song once (cached in screen.json, shared through the dataset like split.json); a song where it hears
# almost none of the lyrics' words in order is left out of training, checks and tests.
SCREEN_CLIPS = 3  # clips per song, spread over the song
SCREEN_MIN_HIT = 0.25  # share of the lyrics' words (characters for CJK) heard, in order
SCREEN_MAX_ERR = 0.85  # and the error rate is at least this
SCREEN_MIN_UNITS = 20  # too little text to judge → keep


def lcs_len(a: list[str], b: list[str]) -> int:
    """Longest common subsequence: lyrics units the model heard, in order. Repeat loops add nothing."""
    if not a or not b:
        return 0
    prev = [0] * (len(b) + 1)
    for x in a:
        cur = [0]
        for j, y in enumerate(b, 1):
            cur.append(prev[j - 1] + 1 if x == y else max(prev[j], cur[j - 1]))
        prev = cur
    return prev[-1]


def screen_score(pairs: list[tuple[str, str, str | None]]) -> dict:
    hits = errs = units = 0
    for ref, hyp, lang in pairs:
        char = lang in base.CJK
        r, h = base.norm_units(ref, char), base.norm_units(base.collapse_loops(hyp), char)
        hits += lcs_len(r, h)
        errs += base.edits(r, h)
        units += len(r)
    return {"hit": round(hits / units, 3) if units else None, "error": round(errs / units, 3) if units else None, "units": units}


def wrong_lyrics(r: dict | None) -> bool:
    return bool(r) and (r.get("units") or 0) >= SCREEN_MIN_UNITS and r["hit"] is not None and r["hit"] < SCREEN_MIN_HIT and r["error"] >= SCREEN_MAX_ERR


def screen_windows(song: dict, n: int = SCREEN_CLIPS) -> list[dict]:
    ws = windows(song)
    if len(ws) <= n:
        return ws
    return [ws[round(i * (len(ws) - 1) / (n - 1))] for i in range(n)] if n > 1 else ws[len(ws) // 2 : len(ws) // 2 + 1]


def screen_songs(env, songs: list[dict], clips: "Clips", langs: dict, data: Path, batch: int, measure_new: bool = True) -> dict:
    """screen.json {song id: {hit, error, units, title}}; songs not in it yet are measured (original model)."""
    p = data / "screen.json"
    try:
        done = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
    except ValueError:
        done = {}
    todo = [s for s in songs if song_id(s) not in done] if measure_new else []
    if todo:
        emit("stage", stage="screen", detail=f"Checking that the lyrics fit the singing: {len(todo)} new songs, {SCREEN_CLIPS} clips each…")
        t = time.time()
        for n, s in enumerate(todo, 1):
            ws = screen_windows(s)
            lang = langs.get(song_id(s), "en")
            pairs = []
            for i in range(0, len(ws), batch):
                part = ws[i : i + batch]
                hyps = env.generate([clips.get(s, w["from"], w["to"]) for w in part], lang)
                pairs += [(base.join_text(w["lines"], lang), h, lang) for w, h in zip(part, hyps)]
            done[song_id(s)] = {**screen_score(pairs), "title": song_name(s)}
            r = done[song_id(s)]
            emit("screen-item", n=n, total=len(todo), song=song_name(s), hit=r.get("hit"), error=r.get("error"), wrong=wrong_lyrics(r), elapsedS=round(time.time() - t))
            if n % 10 == 0 or n == len(todo):
                emit("screen", done=n, total=len(todo), elapsedS=round(time.time() - t))
                p.write_text(json.dumps(done, ensure_ascii=False, indent=1), encoding="utf-8")
        env.free()
    return done


# ---------------------------------------------------------------- stopping early (and still testing + uploading)
# The live view (S key, Ctrl+C twice, or closing its window) and `train.sh stop` write <data>/runs/stop;
# SIGTERM does the same. The trainer finishes the current step, then measures the best version on the
# test songs, exports it when it's adopted and uploads the result, exactly like at the planned end.
STOP = {"asked": False}


def song_langs(env, songs: list[dict], clips: "Clips", data: Path) -> dict:
    """langs.json {song id: language}: from the lyrics' script, else Whisper's guess on the first clip."""
    langs_p = data / "langs.json"
    langs = json.loads(langs_p.read_text(encoding="utf-8")) if langs_p.is_file() else {}
    for s in songs:
        k = song_id(s)
        if s.get("lang") in env.langs:
            langs[k] = s["lang"]
        elif k not in langs:
            first = next(iter(windows(s)), None)
            langs[k] = env.detect_language(clips.mixed(s, first["from"], first["to"])) if first else "en"
    langs_p.write_text(json.dumps(langs, ensure_ascii=False, indent=1), encoding="utf-8")
    return langs


def screen_here(data: Path, src: Path | None, device: str = "auto", remove: bool = True) -> int:
    """The wrong-lyrics check on this computer, for songs not checked yet: the original model hears 3 clips
    of each. Songs whose lyrics don't fit the singing leave the training set (and SRC) for the Trash. The
    results go into screen.json, so Kaggle doesn't check these songs again."""
    songs = base.load_songs(data)
    p = data / "screen.json"
    emit("stage", stage="screen-list", detail="Getting the list of songs Kaggle already checked…")
    with contextlib.suppress(Exception):  # songs Kaggle already checked aren't checked again here
        import tempfile

        from huggingface_hub import HfApi, hf_hub_download

        repo = data_repo(data, HfApi(), None)
        with tempfile.TemporaryDirectory() as tmp:
            hf_hub_download(repo, "screen.json", repo_type="dataset", local_dir=tmp)
            merge_shared(data, Path(tmp))
    done = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
    todo = [s for s in songs if song_id(s) not in done]
    if not todo:
        emit("screened", excluded=[], doubtful=[], checked=0, detail="Every song was checked already.")
        return 0
    device = pick_device(device)
    env = Env(data, base.BASE_MODEL, device, default_dtype(device))
    clips = Clips("off")
    langs = song_langs(env, todo, clips, data)
    sc = screen_songs(env, todo, clips, langs, data, batch={"cuda": 8, "mps": 4, "cpu": 2}[device])
    bad = [s for s in todo if wrong_lyrics(sc.get(song_id(s)))]
    removed = []
    for s in bad:
        folder = s["audio"].parent
        meta = json.loads((folder / "song.json").read_text(encoding="utf-8"))
        r = sc[song_id(s)]
        why = f"the lyrics don't fit the singing (heard {r['hit']:.0%} of their words)"
        where = "kept"
        if remove:
            where = remove_file(folder)
            for q in ([src / meta["file"], (src / meta["file"]).with_suffix(".lrc")] if src and meta.get("file") else []):
                if q.exists():
                    remove_file(q)
        removed.append({"file": meta.get("file") or song_name(s), "why": why, "to": where})
    doubtful = sorted(({"song": song_name(s), **{x: sc[song_id(s)].get(x) for x in ("hit", "error")}} for s in todo if s not in bad and (sc[song_id(s)].get("error") or 0) >= 0.6), key=lambda d: d["hit"] or 0)
    emit("screened", excluded=[r["file"] for r in removed], removed=removed, doubtful=doubtful, checked=len(todo),
         detail=f"Checked {len(todo)} new songs; {len(bad)} have lyrics that don't fit the singing" + (" and went to the Trash" if remove and bad else ""))
    return 0


def stop_file(data: Path) -> Path:
    return data / "runs" / "stop"


def stop_asked(data: Path) -> bool:
    if not STOP["asked"] and stop_file(data).exists():
        STOP["asked"] = True
    return STOP["asked"]


def _on_term(signum, frame) -> None:  # noqa: ARG001
    STOP["asked"] = True


# ---------------------------------------------------------------- audio variety while training
# Each training clip may be played a little faster or slower (tape style: tempo and pitch together),
# with a bit of room echo or background hiss, so the model learns voices rather than these recordings.
def augment(a, rng: random.Random):
    """Returns (audio, changed_speed). a: float32 numpy array at 16 kHz."""
    import numpy as np

    sped = False
    if rng.random() < 0.4:
        lo = max(0.93, len(a) / (30 * SR))  # never longer than Whisper's 30 s window
        f = rng.uniform(lo, 1.07)
        if abs(f - 1) > 0.01:
            n = max(1, int(round(len(a) / f)))
            a = np.interp(np.linspace(0, len(a) - 1, n), np.arange(len(a)), a).astype(np.float32)
            sped = True
    if rng.random() < 0.3:  # room echo: decaying noise as an impulse response
        rt = rng.uniform(0.15, 0.6)
        n = int(rt * SR)
        ir = np.random.default_rng(rng.randrange(1 << 30)).standard_normal(n).astype(np.float32) * np.exp(-6.9 * np.arange(n) / n).astype(np.float32)
        ir /= np.sqrt((ir**2).sum()) + 1e-9
        size = 1 << int(np.ceil(np.log2(len(a) + n)))
        wet = np.fft.irfft(np.fft.rfft(a, size) * np.fft.rfft(ir, size), size)[: len(a)].astype(np.float32)
        mix = rng.uniform(0.1, 0.35)
        a = ((1 - mix) * a + mix * wet).astype(np.float32)
    if rng.random() < 0.3:  # background hiss, 20–40 dB below the clip
        p = float((a**2).mean()) or 1e-8
        snr = rng.uniform(20, 40)
        a = (a + np.random.default_rng(rng.randrange(1 << 30)).standard_normal(len(a)).astype(np.float32) * np.sqrt(p / 10 ** (snr / 10))).astype(np.float32)
    return a, sped


LORA_PARTS = {"both": None, "encoder": "encoder", "decoder": "decoder"}


def lora_targets(model, part: str, names: list[str]) -> list[str] | list:
    """All matching layers (both), or only the encoder's (hears the voice) / the decoder's (writes the words)."""
    if part == "both":
        return names
    return [n for n, _ in model.named_modules() if f".{part}." in f".{n}." and n.rsplit(".", 1)[-1] in names]


# ---------------------------------------------------------------- the model in use now (to beat it, or to build on it)
LORA_TARGETS = ["q_proj", "k_proj", "v_proj", "out_proj", "fc1", "fc2"]


def current_models(data: Path) -> list[dict]:
    """current.json here (models/) and in the Hugging Face repo of hf.json, whichever exist."""
    out = []
    p = data / "models" / "current.json"
    with contextlib.suppress(ValueError, OSError):
        if p.is_file():
            out.append({**json.loads(p.read_text(encoding="utf-8")), "_where": "local"})
    repo = hf_config(data).get("repo")
    if repo:
        try:
            from huggingface_hub import hf_hub_download

            f = hf_hub_download(repo, "current.json", cache_dir=str(data / "hf-cache" / "current"), force_download=True)
            out.append({**json.loads(Path(f).read_text(encoding="utf-8")), "_where": repo})
        except Exception as e:  # no repo / no current model yet / offline
            log(f"no current model on {repo} ({type(e).__name__})")
    return out


# How clips are decoded for scoring. 1 = greedy only; 2 = looping clips decoded again + loops cut down.
# Scores from another version aren't comparable as they are.
EVAL_VERSION = 2


def comparable(cur: dict, model: str, test_songs: int, base_error: float | None, version: int = EVAL_VERSION) -> bool:
    """Same base model measured on the same test songs (same count and the same original-model error),
    decoded the same way."""
    return (
        cur.get("evalVersion", 1) == version
        and cur.get("base") == model
        and cur.get("heldOutSongs") == test_songs
        and cur.get("tunedError") is not None
        and base_error is not None
        and cur.get("baseError") is not None
        and abs(cur["baseError"] - base_error) < 2e-3
    )


def scaled_current(currents: list[dict], model: str, test_songs: int, base_error: float | None, version: int = EVAL_VERSION) -> float | None:
    """A model in use scored on the same test songs but decoded another way: its error relative to the
    original then, applied to the original's error now."""
    old = [c for c in currents if c.get("evalVersion", 1) != version and comparable(c, model, test_songs, c.get("baseError"), c.get("evalVersion", 1))]
    vals = [base_error * c["tunedError"] / c["baseError"] for c in old if c["baseError"]]
    return min(vals) if vals and base_error is not None else None


def load_adapter(data: Path, cur: dict) -> dict | None:
    """The LoRA adapter saved with an adopted model ({rank, alpha, targets, base, trainSongs, state})."""
    name = cur.get("adapter")
    if not name:
        return None
    import torch

    p = data / "models" / name
    if not p.is_file() and cur.get("_where") not in (None, "local"):
        from huggingface_hub import hf_hub_download

        p = Path(hf_hub_download(cur["_where"], f"models/{name}", cache_dir=str(data / "hf-cache" / "current")))
    return torch.load(p, map_location="cpu") if p.is_file() else None


def measure_current(env, currents: list[dict], data: Path, test_w: list[dict], measure, snapshot) -> float | None:
    """Swap the adopted model's adapter into the model, measure it on the test songs, swap ours back."""
    for cur in currents:
        try:
            ad = load_adapter(data, cur)
        except Exception:
            ad = None
        if not ad:
            continue
        mine = snapshot()
        if set(ad["state"]) != set(mine) or any(ad["state"][k].shape != mine[k].shape for k in mine):
            log(f"the adopted model's adapter ({cur.get('adapter')}) has another shape; it can't be measured here")
            continue
        env.model.load_state_dict(ad["state"], strict=False)
        env.model.eval()
        emit("stage", stage="eval-current", detail="Measuring the model in use now on the same test songs…")
        r = measure(test_w)
        env.model.load_state_dict(mine, strict=False)
        emit("measure", which="current", set="test", **{k: v for k, v in r.items() if k != "examples"})
        return r["error"]
    return None


# ---------------------------------------------------------------- run
def run(args) -> int:
    t0 = time.time()
    data = Path(args.data).expanduser()
    budget = args.max_hours * 3600
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    work = data / "runs" / stamp
    work.mkdir(parents=True, exist_ok=True)
    random.seed(0)
    stop_file(data).unlink(missing_ok=True)  # an old request doesn't stop this run
    STOP["asked"] = False
    import signal

    with contextlib.suppress(ValueError, OSError):  # not in the main thread (tests)
        signal.signal(signal.SIGTERM, _on_term)

    base.HELD_OUT_SHARE = max(0.05, min(0.5, (args.test_share or 20) / 100))  # only for songs not sorted yet
    songs = base.load_songs(data)
    if len(songs) < 2:
        emit("error", message=f"Need at least 2 songs with audio in {data / 'songs'} (have {len(songs)}).")
        return 2
    by_id = {song_id(s): s for s in songs}
    device = pick_device(args.device)
    dtype = args.dtype or default_dtype(device)
    bs = args.batch or {"cuda": 4, "mps": 2, "cpu": 1}[device]
    accum = max(1, round((args.clips_per_update or 8) / bs))

    env = Env(data, args.model, device, dtype)
    env.redo_loops = args.redo_loops
    torch = env.torch
    clips = Clips(args.vocals)
    if args.vocals != "off":
        have = sum(1 for s in songs if clips.vocals_of(s))
        emit("log", message=f"vocals ({args.vocals}): {have} of {len(songs)} songs have isolated vocals" + ("" if have == len(songs) else "; the rest use the mix (run vocals.py)"))
    langs = song_langs(env, songs, clips, data)

    train_s, test_s = base.split_songs(songs, data)  # every song keeps its side, also one left out below
    excluded: list[str] = []
    if args.screen:
        sc = screen_songs(env, songs, clips, langs, data, batch=max(1, bs * 2), measure_new=not args.smoke)
        bad = {k for k, r in sc.items() if wrong_lyrics(r)}
        excluded = sorted(song_name(by_id[k]) for k in bad if k in by_id)
        doubtful = sorted(({"song": song_name(by_id[k]), **{x: r.get(x) for x in ("hit", "error")}} for k, r in sc.items() if k in by_id and (r.get("error") or 0) >= 0.6), key=lambda d: d["hit"] or 0)
        emit("screened", excluded=excluded, doubtful=doubtful, detail=f"Left out {len(excluded)} of {len(songs)} songs whose lyrics don't fit the singing (the original model heard under {SCREEN_MIN_HIT:.0%} of their words)" + (": " + ", ".join(excluded) if excluded else ""))
        train_s = [s for s in train_s if song_id(s) not in bad]
        test_s = [s for s in test_s if song_id(s) not in bad]
    train_s, chk_s = check_songs(train_s, args.check_songs)
    start = None
    if args.start_from == "current":
        for cur in current_models(data):
            with contextlib.suppress(Exception):
                start = load_adapter(data, cur)
            if start:
                emit("log", message=f"starting from the adopted model's adapter ({cur.get('adapter')}, rank {start['rank']}, {len(start.get('trainSongs', []))} songs learned)")
                break
        if not start:
            emit("log", message="no saved adapter of the adopted model was found, so this run starts from the original model")
    if start and args.new_songs_only:
        known = set(start.get("trainSongs", []))
        new = [s for s in train_s if song_id(s) not in known]
        old = sorted((s for s in train_s if song_id(s) in known), key=lambda s: base.stable_hash("refresh:" + song_id(s)))
        keep = old[: max(3, len(new) // 3)]  # a few known songs, so it doesn't drift away from them
        emit("log", message=f"top-up: {len(new)} new songs + {len(keep)} it already learned (of {len(old)})")
        if not new:
            emit("error", message="No new songs since the adopted model was trained, so there's nothing to top up.")
            return 2
        train_s = new + keep
    train_w = [w for s in train_s for w in windows(s)]
    test_w = [w for s in test_s for w in windows(s)]
    chk_w = [w for s in chk_s for w in windows(s)]
    if args.smoke:
        train_w, test_w, chk_w = train_w[:6], test_w[:3], chk_w[:3]
    if not train_w or not test_w:
        emit("error", message="Not enough lyrics lines with audio yet (need clips in both the training and test songs).")
        return 2

    emit(
        "setup",
        device=device,
        dtype=dtype,
        amp=amp_name(device),
        gpu=gpu_name(device),
        model=args.model,
        batch=bs,
        accum=accum,
        maxHours=args.max_hours,
        stopAbovePct=args.stop_above,
        pid=os.getpid(),
        dataDir=str(data),
        settings={
            "lr": args.lr,
            "rank": args.rank,
            "passes": args.max_epochs or "auto",
            "checkSongs": args.check_songs,
            "checkEvery": args.check_every or "auto",
            "minGainPct": args.min_gain,
            "testSharePct": args.test_share,
            "varyLoudness": args.vary_loudness,
            "vocals": args.vocals,
            "augment": args.augment,
            "redoLoops": args.redo_loops,
            "loraPart": args.lora_part,
            "startFrom": args.start_from,
            "screen": args.screen,
            "upload": args.upload,
        },
        settingsFile=str(train_settings.path_of(data)) if train_settings.path_of(data).is_file() else None,
        changed=getattr(args, "changed_settings", []),
        trainSongs=[song_name(s) for s in train_s],
        checkSongs=[song_name(s) for s in chk_s],
        testSongs=[song_name(s) for s in test_s],
        trainClips=len(train_w),
        checkClips=len(chk_w),
        testClips=len(test_w),
        excludedSongs=excluded,
    )
    emit("stage", stage="prepare", detail=f"{len(train_s)} songs to learn from ({len(train_w)} clips), {len(chk_s)} check songs, {len(test_s)} test songs" + (f", {len(excluded)} left out (wrong lyrics)" if excluded else ""))

    def measure(ws):
        t = time.time()
        env.loops = {"looped": 0, "fixed": 0}
        r = evaluate_songs(env, ws, by_id, clips, langs, batch=max(1, bs * 2))
        env.free()
        r["seconds"] = round(time.time() - t, 1)
        r["loops"] = dict(env.loops)
        return r

    emit("stage", stage="base-eval", detail=f"Measuring the original model on {len(test_w)} test clips and {len(chk_w)} check clips…")
    te = time.time()
    orig = measure(test_w)
    emit("measure", which="original", set="test", **{k: v for k, v in orig.items() if k != "examples"})
    orig_chk = measure(chk_w) if chk_w else None
    check_s = (time.time() - te) * (len(chk_w) / max(1, len(chk_w) + len(test_w)))
    if orig_chk:
        emit("check", check=0, step=0, epoch=0.0, error=orig_chk["error"], metric=orig_chk["metric"], best=orig_chk["error"], bestCheck=0, original=True, songs=orig_chk["songs"], seconds=orig_chk["seconds"])

    # ---- LoRA
    from peft import LoraConfig, get_peft_model

    env.model.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
    rank = start["rank"] if start else args.rank
    targets = start.get("targets", LORA_TARGETS) if start else lora_targets(env.model, args.lora_part, LORA_TARGETS)
    lora = LoraConfig(r=rank, lora_alpha=start.get("alpha", rank * 2) if start else rank * 2, lora_dropout=0.05, bias="none", target_modules=targets)
    env.model = get_peft_model(env.model, lora)
    if start:
        missing = env.model.load_state_dict(start["state"], strict=False)
        if missing.unexpected_keys:
            emit("log", message=f"adapter: {len(missing.unexpected_keys)} weights didn't fit and were skipped")
    params = [p for p in env.model.parameters() if p.requires_grad]
    n_train = sum(p.numel() for p in params)
    steps_per_epoch = max(1, math.ceil(len(train_w) / (bs * accum)))
    epochs = 1 if args.smoke else args.max_epochs or max(2, min(8, math.ceil(3000 / max(1, len(train_w)))))
    steps_planned = steps_per_epoch * epochs
    if args.smoke:
        steps_planned = min(steps_planned, 4)
    check_every = args.check_every or max(2, math.ceil(steps_per_epoch / 2))
    if args.smoke:
        check_every = 2
    opt = torch.optim.AdamW(params, lr=args.lr, weight_decay=0.01)
    # fp16 autocast (GPUs without bf16): scale the loss so small gradients don't round to zero.
    scaler = torch.amp.GradScaler("cuda", enabled=env.amp == torch.float16)
    warm = max(1, steps_planned // 10)
    sched = torch.optim.lr_scheduler.LambdaLR(opt, lambda s: min(1.0, (s + 1) / warm) * 0.5 * (1 + math.cos(math.pi * min(1.0, s / steps_planned))))
    test_s_est = (time.time() - te) - check_s
    train_budget = budget - (time.time() - t0) - test_s_est * 1.2 - (base.RESERVE_S if not args.smoke else 0)
    emit(
        "stage",
        stage="train",
        detail=f"Training {n_train / 1e6:.1f} M adapter weights on {len(train_w)} clips, up to {epochs} passes (≈ {steps_planned} steps), a check every {check_every} steps",
        steps=steps_planned,
        epochs=epochs,
        checkEvery=check_every,
        warmSteps=warm,
        adapterM=round(n_train / 1e6, 2),
        budgetS=round(train_budget),
    )
    if train_budget <= 60 and not args.smoke:
        emit("error", message="The time limit is too short to train.")
        return 2

    best_err = orig_chk["error"] if orig_chk else None
    best_check, best_state = 0, None
    best_path = work / "best-adapter.pt"

    def snapshot():
        return {n: p.detach().to("cpu", copy=True) for n, p in env.model.named_parameters() if p.requires_grad}

    env.model.train()
    step, check_n, micro = 0, 0, 0
    tstart = time.time()
    losses: list[float] = []
    stopped = "done"
    check_time = 0.0
    clips_seen, skipped = 0, 0
    # per training song: clips, done this pass, heard in total, recent loss (for the live view)
    per_song = {}
    for w in train_w:
        r = per_song.setdefault(w["song"], {"song": song_name(by_id[w["song"]]), "clips": 0, "done": 0, "heard": 0, "loss": None})
        r["clips"] += 1
    step_times: list[float] = []  # wall time of the last steps, checks left out
    t_last = time.time()
    done = False
    if stop_asked(data):
        emit("error", message="Stopped before training began, so there's nothing to test or upload.")
        return 1
    for ep in range(epochs):
        order = train_w[:]
        random.shuffle(order)
        for r in per_song.values():
            r["done"] = 0
        for i in range(0, len(order), bs):
            part = order[i : i + bs]
            feats, labels = [], []
            for w in part:
                a = clips.get(by_id[w["song"]], w["from"], w["to"], train=True)
                gain = 10 ** (random.uniform(-6, 3) / 20) if args.vary_loudness else 1.0  # loudness differs between players / masters
                sped = False
                if args.augment:
                    a, sped = augment(a, random)
                feats.append(env.features(a * gain))
                # timestamps don't fit a clip played faster or slower
                labels.append(env.labels(w, langs[w["song"]], w["timestamps"] and not sped and random.random() < 0.5))
            width = max(len(l) for l in labels)
            lab = torch.full((len(labels), width), -100, dtype=torch.long)
            for k, l in enumerate(labels):
                lab[k, : len(l)] = torch.tensor(l)
            loss, clip_losses = env.loss(torch.cat(feats), lab.to(env.dev), per_clip=True)
            if not math.isfinite(loss.item()):
                opt.zero_grad(set_to_none=True)
                skipped += 1
                log("skipped a batch: the loss wasn't a number (try --dtype fp32)")
                continue
            scaler.scale(loss / accum).backward()
            losses.append(loss.item())
            clips_seen += len(part)
            for w, cl in zip(part, clip_losses):
                r = per_song[w["song"]]
                r["done"] += 1
                r["heard"] += 1
                if math.isfinite(cl):
                    r["loss"] = round(cl if r["loss"] is None else 0.7 * r["loss"] + 0.3 * cl, 4)
            now_clips = [{"song": per_song[w["song"]]["song"], "from": w["from"], "to": w["to"]} for w in part]
            micro += 1
            if micro % accum and i + bs < len(order):
                continue
            scaler.unscale_(opt)
            torch.nn.utils.clip_grad_norm_(params, 1.0)
            scaler.step(opt)  # skips the update when fp16 gradients overflowed
            scaler.update()
            sched.step()
            opt.zero_grad(set_to_none=True)
            step += 1
            now = time.time()
            step_times = (step_times + [now - t_last])[-20:]
            t_last = now
            el = time.time() - tstart
            per_step = (el - check_time) / step
            checks_left = max(0, steps_planned - step) / check_every
            eta_plan = per_step * max(0, steps_planned - step) + checks_left * (check_time / max(1, check_n))
            eta_budget = max(0, train_budget - el)
            emit(
                "progress",
                step=step,
                steps=steps_planned,
                epoch=round(ep + min(1.0, (i + bs) / len(order)), 3),
                epochs=epochs,
                loss=round(sum(losses[-20:]) / len(losses[-20:]), 4),
                lr=sched.get_last_lr()[0],
                elapsedS=round(time.time() - t0),
                etaS=round(min(eta_plan, eta_budget) + test_s_est),
                etaBy="time limit" if eta_budget < eta_plan else "planned steps",
                memGB=env.memory_gb(),
                secPerStep=round(sum(step_times) / len(step_times), 2),
                clipsSeen=clips_seen,
                clipsTotal=len(train_w),
                skipped=skipped,
                nextCheck=(check_every - step % check_every) % check_every or check_every if chk_w else None,
                checkS=round(check_time / check_n, 1) if check_n else None,
                now=now_clips,
                perSong=[[r["song"], r["done"], r["clips"], r["heard"], r["loss"]] for r in per_song.values()],
            )
            last = step >= steps_planned
            if chk_w and (step % check_every == 0 or last):
                tc = time.time()
                env.model.eval()
                r = measure(chk_w)
                env.model.train()
                check_time += time.time() - tc
                t_last = time.time()
                check_n += 1
                err = r["error"]
                improved = err is not None and (best_err is None or err < best_err)
                if improved:
                    best_err, best_check = err, check_n
                    best_state = snapshot()
                    torch.save(best_state, best_path)
                limit = best_err * (1 + args.stop_above / 100) if best_err is not None and args.stop_above > 0 else None
                emit("check", check=check_n, step=step, epoch=round(ep + min(1.0, (i + bs) / len(order)), 3), error=err, metric=r["metric"], best=best_err, bestCheck=best_check, stopAbove=limit, improved=improved, songs=r["songs"], seconds=r["seconds"], elapsedS=round(time.time() - t0))
                if improved:
                    emit("best", check=check_n, step=step, error=err, elapsedS=round(time.time() - t0))
                if err is not None and limit is not None and err > limit:
                    stopped = "early stop"
                    emit("early-stop", check=check_n, error=err, best=best_err, limit=limit, detail=f"check error {err:.1%} is more than {args.stop_above:g} % above the best ({best_err:.1%})")
                    done = True
            if last:
                done = True
            elif time.time() - tstart > train_budget:
                stopped = "time limit"
                done = True
            elif not done and stop_asked(data):
                stopped = "stopped by you"
                emit("stopping", step=step, detail="Stopping early as you asked: testing the best version on the test songs, then saving and uploading it.")
                done = True
            if done:
                break
        if done:
            break

    if chk_w:
        if best_state is not None:
            env.model.load_state_dict(best_state, strict=False)
            log(f"Using the best version (check {best_check}, {best_err:.1%}).")
        else:
            log("No check beat the original model; measuring the last version anyway.")
    env.model.eval()
    stop_file(data).unlink(missing_ok=True)  # from here on it finishes anyway
    emit("stage", stage="eval", detail="Measuring the tuned model on the test songs…")
    tuned = measure(test_w)
    emit("measure", which="tuned", set="test", **{k: v for k, v in tuned.items() if k != "examples"})

    better = orig["error"] is not None and tuned["error"] is not None and tuned["error"] < orig["error"] * (1 - args.min_gain / 100)
    trustworthy = len(test_s) >= base.MIN_HELD_SONGS and (orig["units"] or 0) >= base.MIN_HELD_UNITS
    same_base = args.model == base.BASE_MODEL  # the app compares against this model; others are experiments
    # The model in use now must be beaten too, not just the original: from its saved score when it was
    # measured on the same test songs, else by measuring its saved adapter on them now.
    currents = current_models(data) if not args.smoke else []
    ev = EVAL_VERSION if args.redo_loops else 1
    rivals = [c for c in currents if comparable(c, args.model, len(test_s), orig["error"], ev)]
    current_err = min((c["tunedError"] for c in rivals), default=None)
    if current_err is None and currents and better:
        current_err = measure_current(env, currents, data, test_w, measure, snapshot)
    if current_err is None and better:
        # Scored with an older decoding on the same test songs and no adapter to measure again: scale its
        # gain over the original onto today's original score.
        current_err = scaled_current(currents, args.model, len(test_s), orig["error"], ev)
        if current_err is not None:
            log(f"the model in use was scored with an older decoding; scaled to today's original score it counts as {current_err:.1%}")
    beats_current = current_err is None or (tuned["error"] is not None and tuned["error"] < current_err)
    adopt = better and beats_current and trustworthy and same_base and not args.smoke
    result = {
        "at": datetime.now(timezone.utc).isoformat(),
        "smoke": bool(args.smoke),
        "vocals": args.vocals,
        "base": args.model,
        "device": device,
        "songs": len(songs),
        "trainSongs": len(train_s),
        "checkSongs": len(chk_s),
        "heldOutSongs": len(test_s),
        "excludedSongs": len(excluded),
        "trainClips": len(train_w),
        "heldOutClips": len(test_w),
        "steps": step,
        "checks": check_n,
        "bestCheck": best_check,
        "bestCheckError": best_err,
        "stopped": stopped,
        "hours": round((time.time() - t0) / 3600, 3),
        "metric": orig["metric"],
        "baseError": orig["error"],
        "tunedError": tuned["error"],
        "evalVersion": ev,
        "loops": {"original": orig.get("loops"), "tuned": tuned.get("loops")},
        "better": better,
        "currentError": current_err,
        "beatsCurrent": beats_current,
        "startedFrom": "current" if start else "original",
        "enoughToJudge": trustworthy,
        "adopted": False,
        "minGainPct": args.min_gain,
        "clipsSeen": clips_seen,
        "testBySong": [{"song": a["song"], "baseError": a.get("error"), "tunedError": b.get("error"), "units": a.get("units")} for a in orig["songs"] for b in tuned["songs"] if b["song"] == a["song"]],
        "examples": {"original": orig["examples"], "tuned": tuned["examples"]},
    }
    if not same_base:
        result["note"] = f"{args.model} isn't the model the app uses ({base.BASE_MODEL}), so it's never adopted."
    if adopt or args.export:
        try:
            base.BASE_MODEL = args.model  # export_ggml copies the tokenizer files of this model
            model_file = base.export_ggml(env, data, work, args.quantize and Path(args.quantize) or find_quantize())
            result["exported"] = str(model_file)
            if adopt:
                models = data / "models"
                models.mkdir(parents=True, exist_ok=True)
                dest = models / f"mine-{stamp}{model_file.suffix}"
                shutil.copy(model_file, dest)
                current = {k: result[k] for k in ("at", "base", "songs", "trainSongs", "heldOutSongs", "metric", "baseError", "tunedError", "evalVersion")}
                # The app (Windows) resolves the model next to current.json, so a folder copied from a Mac works.
                current.update({"path": str(dest), "file": dest.name, "adopted": True, "bytes": dest.stat().st_size, "sha256": sha256_file(dest)})
                # the LoRA weights too, so a later run can start from this model (--start-from current)
                learned = sorted(set(start.get("trainSongs", [])) | {song_id(s) for s in train_s}) if start else sorted(song_id(s) for s in train_s)
                ad = models / f"mine-{stamp}.adapter.pt"
                torch.save({"rank": rank, "alpha": lora.lora_alpha, "targets": list(lora.target_modules), "base": args.model, "trainSongs": learned, "state": best_state or snapshot()}, ad)
                current["adapter"] = ad.name
                tmp = models / "current.json.tmp"
                tmp.write_text(json.dumps(current, ensure_ascii=False, indent=1), encoding="utf-8")
                os.replace(tmp, models / "current.json")
                result["adopted"] = True
                result["model"] = str(dest)
        except Exception as e:  # keep the measured result even when the export breaks
            result["exportError"] = str(e)
    if not args.keep_work:
        shutil.rmtree(work / "merged", ignore_errors=True)
    if not args.smoke and args.upload:
        result.update(publish(data, stamp, result))
    elif not args.upload:
        result["uploadOff"] = True
    (work / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    (data / "last-result.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    emit("result", **result)
    return 0


# ---------------------------------------------------------------- Hugging Face: send results to the app
HF_REPO_NAME = "mlp-whisper-tuned"


def sha256_file(p: Path) -> str:
    import hashlib

    h = hashlib.sha256()
    with p.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def hf_config(data: Path) -> dict:
    p = data / "hf.json"
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
    except ValueError:
        return {}


def hf_login(data: Path, token: str, public: bool) -> int:
    """Save the token (in <data>/hf-cache, not your global one), create the model repo, remember it in hf.json."""
    os.environ.setdefault("HF_HOME", str(data / "hf-cache"))
    from huggingface_hub import HfApi, login

    token = token.strip()
    try:
        who = HfApi(token=token).whoami()
    except Exception as e:
        emit("error", message=f"Hugging Face didn't accept that token ({type(e).__name__}). Copy it again from huggingface.co/settings/tokens.")
        return 2
    role = (who.get("auth", {}).get("accessToken", {}) or {}).get("role")
    if role == "read":
        emit("error", message="That token can only read. Make a token of type “Write” at huggingface.co/settings/tokens.")
        return 2
    login(token=token, add_to_git_credential=False)
    repo = f"{who['name']}/{HF_REPO_NAME}"
    try:
        HfApi().create_repo(repo, private=not public, exist_ok=True)
    except Exception as e:
        emit("error", message=f"Couldn't create {repo}: {e}")
        return 2
    (data / "hf.json").write_text(json.dumps({"repo": repo, "private": not public}, indent=1), encoding="utf-8")
    emit("hf", repo=repo, private=not public, user=who["name"])
    return 0


README = """---
tags: [whisper, mlp-lyrics]
---
# MLP tuned Whisper

Whisper large-v3-turbo fine-tuned (LoRA, merged) on the owner's own songs by MLP's "Train on my songs",
converted for whisper.cpp. `current.json` names the adopted model (it beat the original on test songs);
`runs/` holds each run's scores. The MLP app downloads the model named in `current.json`.
"""


def publish(data: Path, stamp: str, result: dict) -> dict:
    """Upload this run's scores, and the model when it was adopted, to the Hugging Face repo in hf.json.

    One commit: the model file and current.json arrive together, so the app never sees a current.json whose
    model isn't there yet. A failed upload doesn't fail the run (`mlp_tune.py publish` retries it).
    """
    cfg = hf_config(data)
    repo = cfg.get("repo")
    if not repo:
        return {}
    from huggingface_hub import CommitOperationAdd, HfApi

    summary = {k: v for k, v in result.items() if k not in ("examples", "exported", "model", "testBySong")}  # no lyrics text, song titles or local paths
    ops = [CommitOperationAdd(f"runs/{stamp}.json", json.dumps(summary, ensure_ascii=False, indent=1).encode("utf-8"))]
    cur_p = data / "models" / "current.json"
    if result.get("adopted") and cur_p.is_file():
        cur = json.loads(cur_p.read_text(encoding="utf-8"))
        model = Path(cur["path"])
        remote = {k: v for k, v in cur.items() if k != "path"}
        remote.setdefault("file", model.name)
        remote.setdefault("bytes", model.stat().st_size)
        remote.setdefault("sha256", sha256_file(model))
        ops.append(CommitOperationAdd(f"models/{model.name}", str(model)))
        if cur.get("adapter") and (model.parent / cur["adapter"]).is_file():
            ops.append(CommitOperationAdd(f"models/{cur['adapter']}", str(model.parent / cur["adapter"])))
        ops.append(CommitOperationAdd("current.json", json.dumps(remote, ensure_ascii=False, indent=1).encode("utf-8")))
        emit("stage", stage="upload", detail=f"Uploading the model to Hugging Face ({repo}, {model.stat().st_size / 1e9:.1f} GB)…")
    else:
        emit("stage", stage="upload", detail=f"Saving this run's scores to Hugging Face ({repo})…")
    api = HfApi()
    err = None
    for wait in (0, 30, 120):
        time.sleep(wait)
        try:
            api.create_repo(repo, private=cfg.get("private", False), exist_ok=True)
            if not api.file_exists(repo, "README.md"):
                ops.append(CommitOperationAdd("README.md", README.encode("utf-8")))
            api.create_commit(repo, operations=ops, commit_message=f"MLP training run {stamp}" + (" (adopted)" if result.get("adopted") else ""))
            return {"published": repo, "publishedModel": bool(result.get("adopted"))}
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
            log(f"upload to {repo} failed: {err}")
            ops = [o for o in ops if o.path_in_repo != "README.md"]
    return {"publishError": err, "publishRepo": repo}


def publish_again(data: Path) -> int:
    """Retry the upload of the last run (e.g. after the Wi-Fi dropped)."""
    p = data / "last-result.json"
    if not p.is_file():
        emit("error", message="No finished run yet.")
        return 2
    res = json.loads(p.read_text(encoding="utf-8"))
    stamp = datetime.fromisoformat(res["at"]).astimezone().strftime("%Y%m%d-%H%M")
    out = publish(data, stamp, res)
    res.update(out)
    res.pop("publishError", None) if "published" in out else None
    p.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    emit("result", **res)
    return 0 if "published" in out else 1


# ---------------------------------------------------------------- songs to / from a private Hugging Face dataset
# For training somewhere else (Kaggle / Colab notebook, see training/kaggle/): `push-data` on the computer
# with the songs, `pull-data` there. Only the clips (audio.wav + song.json) and the split go up, privately.
DATA_REPO_NAME = "mlp-training-songs"
DATA_FILES = ["songs/*/song.json", "songs/*/audio.wav"]
VOCALS_FILES = "songs/*/vocals.wav"  # isolated singing (vocals.py), kept in the dataset so it's made once
SHARED_JSON = ("split.json", "langs.json", "screen.json")  # merged both ways, so a song keeps its side (train / test) everywhere


def merge_shared(data: Path, remote_dir: Path) -> None:
    """Fold the other side's split.json / langs.json into ours. Ours wins; a song never moves between train and test."""
    for name in SHARED_JSON:
        rp, lp = remote_dir / name, data / name
        if not rp.is_file():
            continue
        try:
            remote = json.loads(rp.read_text(encoding="utf-8"))
            local = json.loads(lp.read_text(encoding="utf-8")) if lp.is_file() else {}
        except ValueError:
            continue
        if name == "split.json":
            held, train = set(local.get("heldOut", [])), set(local.get("train", []))
            for k in remote.get("heldOut", []):
                if k not in train:
                    held.add(k)
            for k in remote.get("train", []):
                if k not in held:
                    train.add(k)
            merged = {"heldOut": sorted(held), "train": sorted(train)}
        else:
            merged = {**remote, **local}
        lp.write_text(json.dumps(merged, ensure_ascii=False, indent=1), encoding="utf-8")


def data_repo(data: Path, api, repo: str | None) -> str:
    if repo:
        return repo
    p = data / "kaggle.json"
    with contextlib.suppress(ValueError, OSError):
        if p.is_file() and json.loads(p.read_text(encoding="utf-8")).get("dataset"):
            return json.loads(p.read_text(encoding="utf-8"))["dataset"]
    return f"{api.whoami()['name']}/{DATA_REPO_NAME}"


def push_data(data: Path, repo: str | None = None) -> int:
    """Upload the songs (and split / langs) to a PRIVATE dataset; songs removed here are removed there too.
    Files that are already there aren't sent again (Hugging Face matches them by their hash)."""
    import tempfile

    from huggingface_hub import HfApi, hf_hub_download

    api = HfApi()
    try:
        repo = data_repo(data, api, repo)
    except Exception as e:
        emit("error", message=f"Not connected to Hugging Face ({type(e).__name__}). Run: bash train.sh hf")
        return 2
    songs = base.load_songs(data)
    if not songs:
        emit("error", message=f"No songs in {data / 'songs'} yet.")
        return 2
    api.create_repo(repo, repo_type="dataset", private=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        for name in SHARED_JSON:
            with contextlib.suppress(Exception):
                hf_hub_download(repo, name, repo_type="dataset", local_dir=tmp)
        merge_shared(data, Path(tmp))
    base.split_songs(songs, data)  # every song gets its side here, before the notebook sees it
    mb = sum(s["audio"].stat().st_size for s in songs) / 1e6
    emit("stage", stage="upload", detail=f"Sending {len(songs)} songs ({mb:,.0f} MB; songs already there are skipped) to the private dataset {repo}…")
    api.upload_folder(
        repo_id=repo,
        repo_type="dataset",
        folder_path=str(data),
        allow_patterns=[*DATA_FILES, *SHARED_JSON],
        delete_patterns=DATA_FILES,  # vocals.wav made on the GPU (push-vocals) stays
        commit_message=f"MLP training songs ({len(songs)})",
    )
    (data / "kaggle.json").write_text(json.dumps({"dataset": repo, "songs": len(songs), "at": datetime.now(timezone.utc).isoformat()}, indent=1), encoding="utf-8")
    emit("pushed", dataset=repo, songs=len(songs), mb=round(mb), url=f"https://huggingface.co/datasets/{repo}")
    return 0


def pull_data(data: Path, repo: str) -> int:
    """Download the songs from the private dataset into DIR (e.g. on Kaggle)."""
    from huggingface_hub import snapshot_download

    data.mkdir(parents=True, exist_ok=True)
    emit("stage", stage="download", detail=f"Downloading the songs from {repo}…")
    with contextlib.suppress(FileNotFoundError):
        shutil.rmtree(data / "songs")  # songs removed from the dataset must not linger here
    snapshot_download(repo, repo_type="dataset", local_dir=str(data), allow_patterns=[*DATA_FILES, VOCALS_FILES, *SHARED_JSON])
    emit("pulled", dataset=repo, songs=len(base.load_songs(data)))
    return 0


def push_shared(data: Path, repo: str) -> int:
    """After a run elsewhere: send split.json / langs.json back, so new songs keep their side next time."""
    from huggingface_hub import CommitOperationAdd, HfApi

    ops = [CommitOperationAdd(n, str(data / n)) for n in SHARED_JSON if (data / n).is_file()]
    if ops:
        HfApi().create_commit(repo, repo_type="dataset", operations=ops, commit_message="split / languages after a training run")
    return 0


def push_vocals(data: Path, repo: str) -> int:
    """Send isolated vocals (vocals.py) to the dataset, so the next run doesn't isolate them again."""
    from huggingface_hub import HfApi

    n = len(list((data / "songs").glob("*/vocals.wav")))
    if n:
        emit("stage", stage="upload", detail=f"Saving the isolated vocals of {n} songs in {repo} (only new ones are sent)…")
        HfApi().upload_folder(repo_id=repo, repo_type="dataset", folder_path=str(data), allow_patterns=[VOCALS_FILES], commit_message=f"isolated vocals ({n} songs)")
    return 0


def find_quantize() -> Path | None:
    for name in ("whisper-quantize", "quantize"):
        p = shutil.which(name)
        if p:
            return Path(p)
    return None


def main() -> int:
    for f in (sys.stdout, sys.stderr):  # JSON lines carry song titles in any script
        f.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    ad = sub.add_parser("add", help="turn audio files with same-named .lrc / .srt / .vtt lyrics into training songs")
    ad.add_argument("--data", required=True)
    ad.add_argument("--from", dest="src", required=True)
    ad.add_argument("--move", action="store_true", help="move added files into <from>/added")
    ad.add_argument("--no-lookup", action="store_true", help="don't look up lyrics on LRCLIB for files without a lyrics file")
    ad.add_argument("--remove-missing", action="store_true", help="remove files that can't become training songs (no synced lyrics found, unreadable); Mac: to the Trash")
    fx = sub.add_parser("fix-names", help="rename downloads 'Artist - Title' from LRCLIB, save their .lrc, Trash the ones with no synced lyrics")
    fx.add_argument("--dir", required=True)
    fx.add_argument("--keep-missing", action="store_true", help="keep files with no synced lyrics instead of moving them to the Trash")
    sc = sub.add_parser("screen", help="the wrong-lyrics check on this computer for songs not checked yet")
    sc.add_argument("--data", required=True)
    sc.add_argument("--from", dest="src", help="the folder the songs were added from (their files go too)")
    sc.add_argument("--device", default="auto")
    sc.add_argument("--keep", action="store_true", help="only report, remove nothing")
    st = sub.add_parser("stats")
    st.add_argument("--data", required=True)
    hl = sub.add_parser("hf-login", help="one time: Hugging Face token (read from stdin) → creates <you>/mlp-whisper-tuned")
    hl.add_argument("--data", required=True)
    hl.add_argument("--private", action="store_true", help="make the repo private (default: public, so the app needs no token)")
    pd = sub.add_parser("push-data", help="send the songs to a private Hugging Face dataset (for training on Kaggle / Colab)")
    pd.add_argument("--data", required=True)
    pd.add_argument("--repo", help="default: <you>/mlp-training-songs")
    gd = sub.add_parser("pull-data", help="download the songs from that dataset into --data")
    gd.add_argument("--data", required=True)
    gd.add_argument("--repo", required=True)
    gs = sub.add_parser("push-split", help="send split.json / langs.json back to that dataset")
    gs.add_argument("--data", required=True)
    gs.add_argument("--repo", required=True)
    gv = sub.add_parser("push-vocals", help="send songs/*/vocals.wav (vocals.py) to that dataset")
    gv.add_argument("--data", required=True)
    gv.add_argument("--repo", required=True)
    pb = sub.add_parser("publish", help="upload the last run (and its model when adopted) to Hugging Face again")
    pb.add_argument("--data", required=True)
    r = sub.add_parser("run", help="train (defaults come from <data>/settings.json, see train_settings.py; flags win)")
    r.add_argument("--data", required=True)
    r.add_argument("--max-hours", type=float, default=3.0)
    r.add_argument("--model", default=base.BASE_MODEL, help="Hugging Face Whisper model (only the default can be adopted)")
    r.add_argument("--device", default="auto", choices=["auto", "cuda", "mps", "cpu"])
    r.add_argument("--dtype", choices=["bf16", "fp16", "fp32"], help="default: bf16 on CUDA, fp32 on Apple Silicon / CPU")
    r.add_argument("--batch", type=int, help="clips per step (default 4 CUDA, 2 Apple Silicon, 1 CPU; 8 per update)")
    r.add_argument("--rank", type=int, default=16, help="LoRA rank (smaller overfits less)")
    r.add_argument("--lr", type=float, default=5e-5)
    r.add_argument("--max-epochs", type=int, help="passes through the training clips (default from the amount of data)")
    r.add_argument("--check-songs", type=int, default=2, help="training songs set aside for the checks")
    r.add_argument("--check-every", type=int, help="steps between checks (default: twice per pass)")
    r.add_argument("--stop-above", type=float, default=30.0, help="stop when a check is this many %% above the best check (0 = never)")
    r.add_argument("--clips-per-update", type=int, default=8, help="clips averaged per update (batch × accumulation)")
    r.add_argument("--min-gain", type=float, default=1.0, help="adopt only when this many %% better than the original on the test songs")
    r.add_argument("--test-share", type=int, default=20, help="%% of new songs kept as test songs (songs already sorted stay)")
    r.add_argument("--vary-loudness", action=argparse.BooleanOptionalAction, default=True, help="random gain −6…+3 dB per clip")
    r.add_argument("--vocals", default="off", choices=["off", "only", "both"], help="train / measure on the isolated singing (songs/*/vocals.wav from vocals.py): both = training clips at random vocals or mix, measured on vocals")
    r.add_argument("--redo-loops", action=argparse.BooleanOptionalAction, default=True, help="decode clips that loop again (beam search, then sampling) and cut leftover repeats when scoring")
    r.add_argument("--augment", action=argparse.BooleanOptionalAction, default=True, help="vary training clips: speed ±7 %%, room echo, background hiss")
    r.add_argument("--lora-part", default="both", choices=["both", "encoder", "decoder"], help="where the adapter goes: encoder = only the part that hears the voice")
    r.add_argument("--start-from", default="original", choices=["original", "current"], help="current: continue from the adopted model's saved adapter (models/current.json here or on Hugging Face)")
    r.add_argument("--new-songs-only", action="store_true", help="with --start-from current: train on the songs that model hasn't learned yet, plus a few it has")
    r.add_argument("--screen", action=argparse.BooleanOptionalAction, default=True, help="leave out songs whose lyrics don't fit the singing (the original model hears a few clips of each new song once; screen.json)")
    r.add_argument("--upload", action=argparse.BooleanOptionalAction, default=True, help="send the result to Hugging Face (when connected)")
    r.add_argument("--smoke", action="store_true", help="a few steps on a few clips, to check the pipeline (never adopted)")
    r.add_argument("--export", action="store_true", help="convert to ggml even when the model isn't adopted")
    r.add_argument("--keep-work", action="store_true")
    r.add_argument("--quantize", help="path to whisper-quantize (else found on PATH; without it the model stays f16)")
    pre, _ = ap.parse_known_args()
    if pre.cmd == "run":  # settings.json gives the defaults; flags on the command line still win
        vals = train_settings.load(Path(pre.data).expanduser())
        r.set_defaults(**train_settings.run_defaults(vals))
        r.set_defaults(changed_settings=[k for k, v in vals.items() if v != train_settings.BY_KEY[k].default])
    a = ap.parse_args()
    if a.cmd == "add":
        res = add_songs(Path(a.data).expanduser(), Path(a.src).expanduser(), a.move, not a.no_lookup, a.remove_missing)
        emit("added", **res)
        return 0
    if a.cmd == "fix-names":
        emit("fixed", **fix_names(Path(a.dir).expanduser(), remove_missing=not a.keep_missing))
        return 0
    if a.cmd == "screen":
        return screen_here(Path(a.data).expanduser(), Path(a.src).expanduser() if a.src else None, a.device, remove=not a.keep)
    if a.cmd == "stats":
        emit("stats", **base.stats(Path(a.data).expanduser()))
        return 0
    if a.cmd == "hf-login":
        return hf_login(Path(a.data).expanduser(), sys.stdin.readline(), not a.private)
    if a.cmd in ("push-data", "pull-data", "push-split", "push-vocals"):
        d = Path(a.data).expanduser()
        os.environ.setdefault("HF_HOME", str(d / "hf-cache")) if a.cmd == "push-data" else None
        fn = {"push-data": push_data, "pull-data": pull_data, "push-split": push_shared, "push-vocals": push_vocals}[a.cmd]
        try:
            return fn(d, a.repo)
        except Exception as e:
            emit("error", message=f"{type(e).__name__}: {e}")
            return 1
    if a.cmd == "publish":
        os.environ.setdefault("HF_HOME", str(Path(a.data).expanduser() / "hf-cache"))
        return publish_again(Path(a.data).expanduser())
    try:
        return run(a)
    except SystemExit as e:
        emit("error", message=str(e))
        return 2
    except Exception as e:
        import traceback

        emit("error", message=f"{type(e).__name__}: {e}", trace=traceback.format_exc()[-2000:])
        return 1


if __name__ == "__main__":
    sys.exit(main())
