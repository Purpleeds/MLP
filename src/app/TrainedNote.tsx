// Lyrics window: "Update to trained version" when AI lyrics run on the untrained model (the trained one
// couldn't be downloaded) or a newer trained model is out. Also re-shows the fallback popup that the
// person hasn't clicked OK on yet (e.g. MLP was closed before).
import { useEffect, useState, useSyncExternalStore } from "react";
import { useSettings } from "../core/settings/store";
import { installTrained, offerTrainedUpdate, onTrained, showFallbackNotice, trainedState } from "../core/ai/training";

export function useTrained() {
  return useSyncExternalStore(onTrained, trainedState, trainedState);
}

/** Lyrics window, once at start: the fallback popup again if nobody clicked OK on it yet. */
export function useFallbackReminder() {
  const s = useSettings();
  useEffect(() => {
    if (s.ai.useTuned && s.ai.trainedFallback && !s.ai.trainedFallbackSeen) void showFallbackNotice("the last download didn't work");
    // eslint-disable-next-line react-hooks/exhaustive-deps -- once at start
  }, []);
}

export function TrainedNote() {
  const s = useSettings();
  const t = useTrained();
  const [hidden, setHidden] = useState("");
  const key = s.ai.trainedFallback ? "fallback" : (t.update?.at ?? "");
  if (!s.ai.listen || !s.ai.lyrics) return null;
  if (t.phase === "downloading") {
    const p = t.progress;
    const pct = p?.total ? ` ${Math.round((p.received / p.total) * 100)} %` : "";
    return (
      <div className="trained-note busy" data-no-drag>
        Getting the trained AI model…{pct}
        {t.attempt && t.attempt > 1 ? ` (try ${t.attempt} of 3)` : ""}
      </div>
    );
  }
  if (!offerTrainedUpdate(s, t) || hidden === key) return null;
  return (
    <div className="trained-note" data-no-drag>
      <span>{s.ai.trainedFallback ? "AI lyrics use the untrained model." : "A newer trained AI model is out."}</span>
      <button className="trained-btn" onClick={() => void installTrained()}>
        Update to trained version
      </button>
      <button className="trained-x" title="Not now" aria-label="Not now" onClick={() => setHidden(key)}>
        ×
      </button>
    </div>
  );
}
