// "Train on my songs": while a song with synced lyrics plays, the captured audio and its lyrics (with the
// best timing MLP knows: auto-sync's sung times, else its time map, else the lyrics' own times) are
// kept as a training clip (Rust `training_*`, files in the training folder). A LoRA fine-tune of
// Whisper (training/mlp_train.py) learns from them; its model is used only when it beat the original
// on songs it never trained on.
import { useEffect, useRef } from "react";
import { isTauri, platform } from "../platform";
import { getSettings, updateSettings } from "../settings/store";
import type { Settings } from "../settings/schema";
import { trackKey, type NowPlaying } from "../playback/clock";
import type { Lyrics } from "../lyrics/model";
import { songKey } from "../lyrics/service";
import { songLanguage } from "../romanize";
import { APP_VERSION } from "../version";
import { mapTime, type LineFix, type SyncLine, type TimeMap } from "./autosync";
import type { AiLine } from "./passes";

export const CLIP_FORMAT = "MLP training clip";

export interface ClipLine {
  start: number;
  end: number;
  text: string;
  /** the words are right (lyrics database / hand-checked), so it can teach the model */
  trusted: boolean;
  /** sung = lined up with the singing; mapped = auto-sync's time map; lyrics = the lyrics' own times */
  timing: "sung" | "mapped" | "lyrics";
}

export interface ClipMeta {
  format: typeof CLIP_FORMAT;
  version: 1;
  songKey: string;
  title: string;
  artist: string;
  album: string;
  durationMs: number;
  source: Lyrics["source"];
  /** Whisper language code when the script tells (ja / zh / ko), else null (the trainer detects it) */
  lang: string | null;
  lines: ClipLine[];
  app: string;
}

export interface SyncInfo {
  lines: SyncLine[];
  fixes: Record<number, LineFix>;
  map: TimeMap;
}

/** Lyrics usable as labels: synced (not placeholders) and either from a database / the user, or hand-checked AI lines. */
export function clipLines(lyrics: Lyrics, sync: SyncInfo | null, offsetMs: number): ClipLine[] {
  if (lyrics.kind !== "line" && lyrics.kind !== "word") return [];
  // Plain lyrics with placeholder times: only the lines auto-sync found in the singing have real times.
  const mapped = !lyrics.estimated && !!sync && (sync.map.inliers ?? 0) >= 2;
  const out: ClipLine[] = [];
  lyrics.lines.forEach((l, i) => {
    if (!l.text.trim()) return;
    const fix = sync?.fixes[i];
    const trusted = !l.bg && (lyrics.source !== "ai" || !!(l as Partial<AiLine>).hand);
    if (fix) out.push({ start: fix.start, end: fix.end, text: l.text, trusted, timing: "sung" });
    else if (lyrics.estimated) return;
    else if (mapped) out.push({ start: Math.round(mapTime(sync!.map, l.start)), end: Math.round(mapTime(sync!.map, l.end)), text: l.text, trusted, timing: "mapped" });
    else out.push({ start: Math.round(l.start - offsetMs), end: Math.round(l.end - offsetMs), text: l.text, trusted, timing: "lyrics" });
  });
  return out.sort((a, b) => a.start - b.start);
}

export function clipMeta(np: NowPlaying, lyrics: Lyrics, lines: ClipLine[]): ClipMeta {
  return {
    format: CLIP_FORMAT,
    version: 1,
    songKey: songKey(np),
    title: np.title,
    artist: np.artist,
    album: np.album,
    durationMs: np.durationMs,
    source: lyrics.source,
    lang: songLanguage(lines.map((l) => l.text)),
    lines,
    app: APP_VERSION,
  };
}

/** Worth keeping: enough trusted lines to learn from. */
export const usefulClip = (lines: ClipLine[]) => lines.filter((l) => l.trusted).length >= 4;

const REARM_MS = 20_000;

/**
 * Lyric view (synced lyrics): keep this song's audio + lyrics as a training clip when "Train on my
 * songs" saves audio. The latest labels are handed to Rust every 20 s (auto-sync keeps improving
 * them); Rust writes the clip when the song changes or the view goes away.
 */
export function useTrainingClip(np: NowPlaying | null, lyrics: Lyrics | null, sync: SyncInfo | null, offsetMs: number, enabled: boolean) {
  const latest = useRef({ np, lyrics, sync, offsetMs });
  latest.current = { np, lyrics, sync, offsetMs };
  const key = np ? trackKey(np) : "";
  useEffect(() => {
    if (!isTauri() || !enabled || !np || !lyrics) return;
    let sent = "";
    const arm = () => {
      const s = getSettings();
      const cur = latest.current;
      if (!s.ai.saveTraining || !s.ai.listen || !cur.np || !cur.lyrics) return;
      const lines = clipLines(cur.lyrics, cur.sync, cur.offsetMs);
      if (!usefulClip(lines)) return;
      const meta = clipMeta(cur.np, cur.lyrics, lines);
      const text = JSON.stringify(meta);
      if (text === sent) return;
      sent = text;
      void platform.invoke("training_arm", { dir: s.ai.trainingDir, key, meta }).catch((e) => platform.log(`[training] arm: ${e}`));
    };
    arm();
    const t = window.setInterval(arm, REARM_MS);
    return () => {
      clearInterval(t);
      arm();
      if (sent) void platform.invoke("training_flush", { key }).catch((e) => platform.log(`[training] save: ${e}`));
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- once per song / lyrics
  }, [key, lyrics, enabled]);
}

// ---------- the tuned model ----------
export interface TunedModel {
  path: string;
  baseError: number;
  tunedError: number;
  metric: string;
  trainedAt: string;
  songs: number;
}

let tunedCache: { dir: string; at: number; model: TunedModel | null } | null = null;

// ---------- trained models shared through Hugging Face ----------
// Everyone gets MLP's own trained model (trained on the owner's Mac with training/mac/train.sh and
// uploaded there) unless Settings names another repo. The first time AI lyrics are used it's downloaded
// (3 tries); if that fails AI lyrics use the untrained model and a popup says so. Later versions are
// only downloaded when the person clicks "Update to trained version".
export const DEFAULT_TUNED_REPO = "Purpleed/mlp-whisper-tuned";
export const tunedRepoOf = (s: Settings) => s.ai.tunedRepo.trim() || DEFAULT_TUNED_REPO;
/** Own training on this PC (or a training folder set) keeps models in the training folder; everyone else in app data. */
export const hfTargetOf = (s: Settings) => (s.ai.saveTraining || s.ai.trainingDir.trim() ? "training" : "app");

export interface HfRemote {
  at?: string;
  file?: string;
  bytes?: number;
  baseError?: number;
  tunedError?: number;
  metric?: string;
}
export interface HfSync {
  status: "up-to-date" | "local-newer" | "none" | "available" | "downloaded";
  model: (TunedModel & { at?: string; from?: string }) | null;
  remote?: HfRemote;
}
/** How often the app looks for a newer trained model (also when Settings → AI opens). */
export const HF_CHECK_MS = 6 * 3600_000;
export const TRAINED_TRIES = 3;
export const TRAINED_WAITS_MS = [5_000, 15_000];

let hfRunning: Promise<HfSync> | null = null;

/** Ask Rust: `check` only looks (status "available"), else downloads a newer adopted model. */
export function syncTunedFromHf(s: Settings, check = false): Promise<HfSync> | null {
  const repo = tunedRepoOf(s);
  if (!isTauri() || !repo) return null;
  if (hfRunning) return hfRunning;
  hfRunning = platform
    .invoke<HfSync>("training_hf_sync", { dir: s.ai.trainingDir, repo, target: hfTargetOf(s), check })
    .then((r) => {
      if (!r) throw new Error("not available in this build");
      if (r.status === "downloaded") {
        forgetTunedCache();
        platform.log(`[training] new trained model from ${repo}`);
      }
      return r;
    })
    .finally(() => (hfRunning = null));
  return hfRunning;
}

// ---- state shared by the lyrics window and Settings (per window; the flags live in settings) ----
export interface TrainedState {
  /** idle | checking | downloading | trained (have it, newest) | none (nothing uploaded yet) | error */
  phase: "idle" | "checking" | "downloading" | "trained" | "none" | "error";
  /** a newer trained model than the one here (from the last check) */
  update?: HfRemote;
  progress?: { received: number; total: number };
  attempt?: number;
  error?: string;
}
let trained: TrainedState = { phase: "idle" };
const listeners = new Set<() => void>();
const setTrained = (t: Partial<TrainedState>) => {
  trained = { ...trained, ...t };
  listeners.forEach((f) => f());
};
export const trainedState = () => trained;
export const onTrained = (f: () => void) => (listeners.add(f), () => void listeners.delete(f));

/** Whether to offer "Update to trained version": on the untrained fallback, or a newer trained model is out. */
export const offerTrainedUpdate = (s: Settings, t: TrainedState) => s.ai.useTuned && t.phase !== "downloading" && (s.ai.trainedFallback || !!t.update);

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

export const FALLBACK_TITLE = "MLP · AI model";
export const fallbackText = (error: string) =>
  `MLP couldn't download the trained AI model after ${TRAINED_TRIES} tries (${error}).\n\n` +
  "AI lyrics now use the untrained version of the model. To try again later, use “Update to trained version” " +
  "in the lyrics window's AI note or in Settings → AI listening.";

/** The popup the person has to click OK on (a Windows message box; elsewhere the browser alert). */
export async function showFallbackNotice(error: string): Promise<void> {
  const shown = await platform.invoke<boolean>("ai_notice", { title: FALLBACK_TITLE, text: fallbackText(error) }).catch(() => false);
  if (!shown && typeof window !== "undefined") window.alert(fallbackText(error));
  await updateSettings("ai.trainedFallbackSeen", true);
}

/**
 * Download the trained model, up to 3 tries. On success the fallback flags are cleared; when all tries
 * fail AI lyrics stay on the untrained model and the person gets the OK popup. "Nothing uploaded yet" is
 * not a failure (there's simply no trained version to use).
 */
export async function installTrained(deps: { sync?: typeof syncTunedFromHf; wait?: (ms: number) => Promise<unknown>; notice?: typeof showFallbackNotice } = {}): Promise<HfSync | null> {
  const sync = deps.sync ?? syncTunedFromHf;
  const wait = deps.wait ?? sleep;
  const notice = deps.notice ?? showFallbackNotice;
  if (trained.phase === "downloading") return null;
  let error = "";
  for (let attempt = 1; attempt <= TRAINED_TRIES; attempt++) {
    setTrained({ phase: "downloading", attempt, error: undefined, progress: undefined });
    try {
      const r = await sync(getSettings(), false);
      if (!r) return null;
      await updateSettings("ai.trainedTried", true);
      if (getSettings().ai.trainedFallback) await updateSettings("ai.trainedFallback", false);
      setTrained({ phase: r.status === "none" ? "none" : "trained", update: undefined, progress: undefined });
      return r;
    } catch (e) {
      error = String(e).replace(/^Error: /, "");
      // the other window (lyrics / Settings) is already getting it
      if (/already checking/.test(error)) return setTrained({ phase: "idle", attempt: undefined }), null;
      platform.log(`[training] trained model, try ${attempt}: ${error}`);
      if (attempt < TRAINED_TRIES) await wait(TRAINED_WAITS_MS[attempt - 1] ?? 15_000);
    }
  }
  setTrained({ phase: "error", error, progress: undefined });
  await updateSettings("ai.trainedTried", true);
  await updateSettings("ai.trainedFallback", true);
  await updateSettings("ai.trainedFallbackSeen", false);
  await notice(error);
  return null;
}

/** Look (without downloading) whether a newer trained model is out. */
export async function checkTrained(): Promise<HfSync | null> {
  if (trained.phase === "downloading" || trained.phase === "checking") return null;
  const before = trained.phase;
  setTrained({ phase: "checking" });
  try {
    const r = await syncTunedFromHf(getSettings(), true);
    if (!r) return setTrained({ phase: before }), null;
    setTrained({ phase: r.status === "none" ? "none" : r.model ? "trained" : before, update: r.status === "available" ? r.remote : undefined });
    return r;
  } catch (e) {
    setTrained({ phase: before, error: String(e) });
    return null;
  }
}

let checkedAt = 0;
/** Lyrics window: every 6 h, look for a newer trained model (button, no download). */
export function maybeCheckTrained(s: Settings): void {
  if (!isTauri() || !s.ai.useTuned || !s.ai.trainedTried) return;
  if (Date.now() - checkedAt < HF_CHECK_MS) return;
  checkedAt = Date.now();
  void checkTrained();
}

if (isTauri() && typeof window !== "undefined") {
  void platform.on<{ received: number; total: number }>("training-hf", (p) => {
    if (trained.phase === "downloading") setTrained({ progress: p.total || p.received ? p : undefined });
  });
}

/** The adopted tuned model's file, if training produced one that beat the original (cached 30 s). */
export async function tunedModelFor(s: Settings): Promise<string | null> {
  if (!isTauri()) return null;
  // First use: get the trained model (not awaited: this song uses what's here, the trained one once it's in).
  if (!s.ai.trainedTried && trained.phase === "idle") void installTrained();
  else maybeCheckTrained(s);
  const dir = s.ai.trainingDir;
  if (!tunedCache || tunedCache.dir !== dir || Date.now() - tunedCache.at > 30_000) {
    const model = await platform.invoke<TunedModel | null>("training_model", { dir }).catch(() => null);
    tunedCache = { dir, at: Date.now(), model: model ?? null };
  }
  return tunedCache.model?.path ?? null;
}
export const forgetTunedCache = () => void (tunedCache = null);
