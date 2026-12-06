import { beforeEach, describe, expect, it, vi } from "vitest";
import { getSettings, updateSettings } from "../settings/store";
import { DEFAULT_TUNED_REPO, fallbackText, installTrained, offerTrainedUpdate, trainedState, tunedRepoOf, type HfSync } from "./training";

const ok = (status: HfSync["status"]): HfSync => ({ status, model: null });
const noWait = () => Promise.resolve();

describe("trained model from Hugging Face", () => {
  beforeEach(async () => {
    await updateSettings("ai.trainedFallback", false);
    await updateSettings("ai.trainedFallbackSeen", false);
    await updateSettings("ai.trainedTried", false);
    await updateSettings("ai.useTuned", true);
  });

  it("uses MLP's own repo unless Settings names another", () => {
    expect(tunedRepoOf(getSettings())).toBe(DEFAULT_TUNED_REPO);
    expect(tunedRepoOf({ ...getSettings(), ai: { ...getSettings().ai, tunedRepo: " me/x " } })).toBe("me/x");
  });

  it("downloads it, and tries again after a failure", async () => {
    const sync = vi.fn().mockRejectedValueOnce(new Error("couldn't reach Hugging Face")).mockResolvedValueOnce(ok("downloaded"));
    const notice = vi.fn();
    const r = await installTrained({ sync, wait: noWait, notice });
    expect(r?.status).toBe("downloaded");
    expect(sync).toHaveBeenCalledTimes(2);
    expect(notice).not.toHaveBeenCalled();
    expect(getSettings().ai.trainedFallback).toBe(false);
    expect(getSettings().ai.trainedTried).toBe(true);
    expect(trainedState().phase).toBe("trained");
  });

  it("falls back to the untrained model after 3 failed tries, with the OK popup", async () => {
    const sync = vi.fn().mockRejectedValue(new Error("the download broke off"));
    const notice = vi.fn().mockResolvedValue(undefined);
    expect(await installTrained({ sync, wait: noWait, notice })).toBeNull();
    expect(sync).toHaveBeenCalledTimes(3);
    expect(notice).toHaveBeenCalledWith("the download broke off");
    expect(getSettings().ai.trainedFallback).toBe(true);
    expect(getSettings().ai.trainedFallbackSeen).toBe(false);
    expect(offerTrainedUpdate(getSettings(), trainedState())).toBe(true);
    expect(fallbackText("x")).toContain("untrained");
    // the button: a later successful try clears the fallback
    await installTrained({ sync: vi.fn().mockResolvedValue(ok("downloaded")), wait: noWait, notice });
    expect(getSettings().ai.trainedFallback).toBe(false);
    expect(offerTrainedUpdate(getSettings(), trainedState())).toBe(false);
  });

  it("nothing uploaded yet is not a failure", async () => {
    const notice = vi.fn();
    await installTrained({ sync: vi.fn().mockResolvedValue(ok("none")), wait: noWait, notice });
    expect(notice).not.toHaveBeenCalled();
    expect(getSettings().ai.trainedFallback).toBe(false);
    expect(trainedState().phase).toBe("none");
  });

  it("offers the update when a newer trained model is out", () => {
    expect(offerTrainedUpdate(getSettings(), { phase: "trained", update: { at: "2026-12-07T00:00:00Z" } })).toBe(true);
    expect(offerTrainedUpdate({ ...getSettings(), ai: { ...getSettings().ai, useTuned: false } }, { phase: "trained", update: { at: "x" } })).toBe(false);
  });
});
