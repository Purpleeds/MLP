// Step 17: every AI download (engines + models) with size, status, download / delete, disk use,
// and forgetting the AI data kept per song.
import { useEffect, useState } from "react";
import { isTauri, platform } from "../core/platform";
import { songs } from "../core/lyrics/service";
import { clearAllTiming, countTiming } from "../core/ai/timingFiles";
import { checkTrained, installTrained, offerTrainedUpdate, tunedRepoOf, type TunedModel } from "../core/ai/training";
import { getSettings, updateSettings, useSettings } from "../core/settings/store";
import { useTrained } from "../app/TrainedNote";

interface Asset {
  id: string;
  name: string;
  kind: string;
  note: string;
  installed: boolean;
  /** came with the installer: can't be deleted here */
  bundled?: boolean;
  downloading: boolean;
  sizeMb: number;
}
interface AiStatus {
  gpu: string | null;
  assets: Asset[];
  dir: string;
}
interface DownloadProgress {
  id: string;
  received: number;
  total: number;
  done: boolean;
  error: string | null;
}

/** Remove auto-sync timing (files + old songs.json copies) and AI lyrics from every song (pins, offsets and own syncs stay). */
export async function forgetAllAiData(): Promise<number> {
  let n = await clearAllTiming().catch(() => 0);
  for (const [k, p] of await songs.entries()) {
    if (!p.aiSync && !p.aiLyrics) continue;
    await songs.set(k, { ...p, aiSync: undefined, aiLyrics: undefined });
    n++;
  }
  return n;
}

export function AiModelsPanel() {
  const [ai, setAi] = useState<AiStatus | null>(null);
  const [progress, setProgress] = useState<Record<string, DownloadProgress>>({});
  const [msg, setMsg] = useState("");
  const [aiSongs, setAiSongs] = useState(0);

  useEffect(() => {
    if (!isTauri()) return;
    const tick = () => void platform.invoke<AiStatus>("ai_status").then((a) => a && setAi(a));
    tick();
    const id = setInterval(tick, 2000);
    void Promise.all([songs.entries(), countTiming()]).then(([all, files]) => setAiSongs(files + all.filter(([, p]) => p.aiSync || p.aiLyrics).length));
    const off = platform.on<DownloadProgress>("ai-download", (p) => {
      // A Whisper model just arrived: get its trained version too (first time only).
      const g = getSettings();
      if (p.done && g.ai.useTuned && !g.ai.trainedTried && /^(large|medium|small|base|tiny)/.test(p.id)) void installTrained();
      setProgress((x) => {
        const n = { ...x };
        if (p.done || p.error) delete n[p.id];
        else n[p.id] = p;
        return n;
      });
    });
    return () => {
      clearInterval(id);
      void off.then((f) => f());
    };
  }, []);

  if (!isTauri()) return <p className="help">Available in the app.</p>;
  const used = (ai?.assets ?? []).filter((a) => a.installed).reduce((s, a) => s + a.sizeMb, 0);

  return (
    <div className="capture">
      <p className="help">
        {ai?.gpu ? `GPU: ${ai.gpu}. ` : "No NVIDIA GPU found. "}On disk: {used >= 1000 ? `${(used / 1000).toFixed(1)} GB` : `${used} MB`}.
      </p>
      <div className="models">
        {ai?.assets.map((a) => {
          const p = progress[a.id];
          return (
            <div className="model-row" key={a.id}>
              <div className="model-name">
                {a.name}
                <span className="help">
                  {a.sizeMb} MB · {a.note}
                </span>
              </div>
              {a.bundled ? (
                <span className="help">Included</span>
              ) : a.installed ? (
                <button
                  className="btn quiet"
                  onClick={() =>
                    void platform
                      .invoke("ai_delete", { id: a.id })
                      .then(() => setMsg(`Deleted ${a.name}.`))
                      .catch((e) => setMsg(String(e)))
                  }
                >
                  Delete
                </button>
              ) : (
                <button className="btn" disabled={!!p || a.downloading} onClick={() => void platform.invoke("ai_download", { id: a.id }).catch((e) => setMsg(String(e)))}>
                  {p ? `${Math.round((p.received / Math.max(1, p.total)) * 100)}%` : "Download"}
                </button>
              )}
            </div>
          );
        })}
      </div>
      <TrainedRow />
      <div className="inline">
        <button className="btn" disabled={!aiSongs} onClick={() => void forgetAllAiData().then((n) => (setAiSongs(0), setMsg(`Forgot AI timing and lyrics for ${n} songs.`)))}>
          Forget AI data for all songs ({aiSongs})
        </button>
      </div>
      {msg && <p className="help">{msg}</p>}
    </div>
  );
}

/** The trained version of the Whisper model (from Hugging Face): which one is used, update / check. */
function TrainedRow() {
  const s = useSettings();
  const t = useTrained();
  const [model, setModel] = useState<(TunedModel & { at?: string }) | null>(null);
  useEffect(() => {
    void platform.invoke<TunedModel & { at?: string }>("training_model", { dir: s.ai.trainingDir }).then((m) => setModel(m ?? null), () => setModel(null));
  }, [s.ai.trainingDir, t.phase]);
  useEffect(() => {
    if (s.ai.useTuned && s.ai.trainedTried) void checkTrained();
    // eslint-disable-next-line react-hooks/exhaustive-deps -- once when the page opens
  }, []);
  const day = (iso?: string) => (iso ? new Date(iso).toLocaleDateString() : "");
  const err = (m: { baseError?: number; tunedError?: number }) =>
    m.baseError != null && m.tunedError != null ? ` (errors ${(m.baseError * 100).toFixed(1)} % → ${(m.tunedError * 100).toFixed(1)} %)` : "";
  let status: string;
  if (t.phase === "downloading") {
    const p = t.progress;
    status = `Downloading the trained model…${p?.total ? ` ${Math.round((p.received / p.total) * 100)} %` : ""}${t.attempt && t.attempt > 1 ? ` (try ${t.attempt} of 3)` : ""}`;
  } else if (!s.ai.useTuned) status = "Off: AI lyrics use the untrained model.";
  else if (s.ai.trainedFallback) status = `Using the untrained model: the trained one couldn't be downloaded${t.error ? ` (${t.error})` : ""}.`;
  else if (model) status = `Using the trained version from ${day(model.at ?? model.trainedAt)}${err(model)}.`;
  else if (t.phase === "none") status = "No trained version has been uploaded yet; AI lyrics use the untrained model.";
  else status = s.ai.trainedTried ? "AI lyrics use the untrained model." : "Downloaded the first time AI lyrics are used.";
  if (t.update) status += ` A newer trained version (${day(t.update.at)}${err(t.update)}) is out.`;
  const offer = offerTrainedUpdate(s, t) || (s.ai.useTuned && !model && t.phase !== "downloading" && t.phase !== "none");
  return (
    <div className="model-row">
      <div className="model-name">
        Trained Whisper model
        <span className="help">
          from {tunedRepoOf(s)} · {status}
        </span>
        <label className="help">
          <input type="checkbox" checked={s.ai.useTuned} onChange={(e) => void updateSettings("ai.useTuned", e.target.checked)} /> use the trained model for AI lyrics
        </label>
      </div>
      <span className="inline">
        {offer && (
          <button className="btn" onClick={() => void installTrained()}>
            Update to trained version
          </button>
        )}
        <button className="btn quiet" disabled={t.phase === "downloading" || t.phase === "checking"} onClick={() => void checkTrained()}>
          {t.phase === "checking" ? "Checking…" : "Check"}
        </button>
      </span>
    </div>
  );
}
