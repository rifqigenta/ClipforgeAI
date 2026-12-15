import { afterEach, describe, expect, it, vi } from "vitest";
import { api, ApiError, isSupportedVideo } from "./api";
import type { HighlightResult, Job, Transcription } from "./types";

const transcript: Transcription = {
  language: "id",
  duration: 60,
  segments: [{ start: 1, end: 4, text: "Ini contoh transkrip.", words: [{ start: 1, end: 2, word: "Ini" }] }],
};
const highlightResult: HighlightResult = {
  analysis: "local_transcript_signals_v2",
  scoring: { algorithm: "local_transcript_signals_v2", weights: { novelty: 0.2 }, formula: "weighted sum", score_scale: 100, component_rounding_decimals: 4, score_rounding_decimals: 2, unavailable_components: [] },
  source_duration: 60,
  candidate_count: 1,
  warnings: [],
  candidates: [{ id: "candidate-001", rank: 1, start: 2, end: 32, duration: 30, score: 78.4, score_components: { novelty: 0.8 }, reasons: ["Distinct phrasing"], transcript_excerpt: "Ini contoh transkrip." }],
};
const job: Job = { job_id: "job-local-123", status: "queued", created_at: "2026-01-01T00:00:00Z", started_at: null, completed_at: null };

function jsonResponse(data: unknown, status = 200) {
  return new Response(JSON.stringify(data), { status, headers: { "Content-Type": "application/json" } });
}

afterEach(() => vi.unstubAllGlobals());

describe("API contract integration", () => {
  it("uploads only the user-selected file and sends a safely encoded filename", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ input_path: "Episode one.mp4", size_bytes: 7 }));
    vi.stubGlobal("fetch", fetchMock);
    const file = new File(["fixture"], "Episode one.mp4", { type: "video/mp4" });

    await expect(api.uploadMedia(file)).resolves.toEqual({ input_path: "Episode one.mp4", size_bytes: 7 });
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/api/media");
    expect(init.method).toBe("POST");
    expect(new Headers(init.headers).get("X-Filename")).toBe("Episode%20one.mp4");
    expect(init.body).toBe(file);
  });

  it("uses YouTube metadata intake, account, and managed-output upload APIs", async () => {
    const source = { status: "metadata_retrieved", acquisition_status: "unsupported_source", canonical_url: "https://www.youtube.com/watch?v=dQw4w9WgXcQ", video_id: "dQw4w9WgXcQ", metadata: { video_id: "dQw4w9WgXcQ", title: "Episode", channel_title: "Channel", duration: "PT4M", published_at: null, thumbnail_url: null }, message: "Use a locally authorized source." };
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(jsonResponse(source))
      .mockResolvedValueOnce(jsonResponse({ configured: true, connected: false }))
      .mockResolvedValueOnce(jsonResponse(undefined, 204))
      .mockResolvedValueOnce(jsonResponse(job, 202))
      .mockResolvedValueOnce(jsonResponse({ job_id: job.job_id, status: "cancellation_requested" }));
    vi.stubGlobal("fetch", fetchMock);
    await expect(api.inspectYouTubeSource("https://youtu.be/dQw4w9WgXcQ")).resolves.toEqual(source);
    await expect(api.youtubeAccount()).resolves.toEqual({ configured: true, connected: false });
    await expect(api.disconnectYouTube()).resolves.toBeUndefined();
    const details = { title: "Clip", description: "", tags: [], category_id: "22", visibility: "private" as const, confirm_upload: true as const, request_id: "bc71a23d-82a3-4585-9020-b3309b5b988d" };
    await expect(api.startYouTubeUpload(`${"a".repeat(32)}.mp4`, details)).resolves.toEqual(job);
    await expect(api.cancelYouTubeUpload(job.job_id)).resolves.toMatchObject({ status: "cancellation_requested" });
    expect(api.youtubeConnectUrl()).toBe("/api/youtube/connect");
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      "/api/youtube/source", "/api/youtube/account", "/api/youtube/account", "/api/youtube/uploads", `/api/youtube/uploads/${job.job_id}/cancel`,
    ]);
    expect(JSON.parse((fetchMock.mock.calls[0]?.[1] as RequestInit).body as string)).toEqual({ url: "https://youtu.be/dQw4w9WgXcQ" });
    expect(JSON.parse((fetchMock.mock.calls[3]?.[1] as RequestInit).body as string)).toEqual({ output_filename: `${"a".repeat(32)}.mp4`, ...details });
  });

  it("reports backend validation errors for unsupported or oversized uploads", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ detail: "Upload exceeds the configured media size limit." }, 413));
    vi.stubGlobal("fetch", fetchMock);
    await expect(api.uploadMedia(new File(["data"], "source.mp4"))).rejects.toMatchObject({
      name: "ApiError", status: 413, message: "Upload exceeds the configured media size limit.",
    });
    expect(isSupportedVideo(new File(["data"], "source.mp4"))).toBe(true);
    expect(isSupportedVideo(new File(["data"], "document.pdf"))).toBe(false);
  });

  it("uses the implemented transcription and highlight request shapes", async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(jsonResponse(transcript))
      .mockResolvedValueOnce(jsonResponse(highlightResult));
    vi.stubGlobal("fetch", fetchMock);

    await expect(api.transcribe("Episode one.mp4")).resolves.toEqual(transcript);
    await expect(api.analyzeHighlights(transcript)).resolves.toEqual(highlightResult);
    expect(JSON.parse((fetchMock.mock.calls[0]?.[1] as RequestInit).body as string)).toEqual({ input_path: "Episode one.mp4" });
    expect(JSON.parse((fetchMock.mock.calls[1]?.[1] as RequestInit).body as string)).toEqual({ duration: 60, segments: transcript.segments });
  });

  it("submits subtitle renders and quick clips using their existing job endpoints", async () => {
    const fetchMock = vi.fn().mockImplementation(() => jsonResponse(job, 202));
    vi.stubGlobal("fetch", fetchMock);
    const candidate = highlightResult.candidates[0]!;
    const settings = { template_id: "highlight" as const, font_size: 48, margin_vertical: 110, margin_horizontal: 48, text_color: "#FFFFFF", highlight_color: "#00D7FF", outline_width: 3, background: false, background_color: "#101010", background_opacity: 65, alignment: 2 as const };

    await expect(api.render("Episode one.mp4", candidate, transcript, settings)).resolves.toEqual(job);
    await expect(api.quickClip("Episode one.mp4", 3, 25)).resolves.toEqual(job);
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual(["/api/jobs/renders", "/api/jobs/clips"]);
    expect(JSON.parse((fetchMock.mock.calls[0]?.[1] as RequestInit).body as string)).toMatchObject({ input_path: "Episode one.mp4", clip_start: 2, clip_end: 32, transcription: transcript, template_id: "highlight" });
    expect(JSON.parse((fetchMock.mock.calls[1]?.[1] as RequestInit).body as string)).toEqual({ input_path: "Episode one.mp4", start: 3, duration: 25, vertical: true });
  });

  it("recovers job states, lists clips, and points preview/download at the managed routes", async () => {
    const completed = { ...job, status: "completed", output_filename: "a".repeat(32) + ".mp4" };
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(jsonResponse(completed))
      .mockResolvedValueOnce(jsonResponse({ clips: [{ filename: completed.output_filename, size_bytes: 1000, created_at: "2026-01-01T00:00:00Z", media_type: "video/mp4" }], total: 1, limit: 100, offset: 0 }));
    vi.stubGlobal("fetch", fetchMock);

    expect((await api.getJob(job.job_id)).status).toBe("completed");
    expect((await api.listClips()).total).toBe(1);
    expect(api.previewUrl(completed.output_filename)).toBe(`/api/clips/${completed.output_filename}/preview`);
    expect(api.downloadUrl(completed.output_filename)).toBe(`/api/clips/${completed.output_filename}/download`);
  });

  it("uses validated Editing Director, managed editing render, cancellation, and asset contracts", async () => {
    const config = { schema_version: 1, style_family_id: "minimal_editorial", style_variant_id: "editorial_classic", aspect_ratio: "9:16", captions: { enabled: true, animation_preset: "gentle_fade", keyword_highlighting: false, position: "lower_third", typography_preset: "clean_sans" }, camera: { movement_preset: "static", intensity: 0 }, motion_graphics: { preset: "none", enabled: false }, transition_preset: "clean_cut", sound_design: { preset: "minimal_natural", enabled: true }, b_roll_strategy: "none" } as const;
    const decision = { decision_schema_version: 1, selection: { family_id: "minimal_editorial", variant_id: "editorial_classic", confidence: 0.7, method: "deterministic_rules_v1", reasons: ["Signal"], used_signals: [], unavailable_signals: [], confidence_meaning: "rule separation" }, configuration: config, analysis: null };
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(jsonResponse(decision))
      .mockResolvedValueOnce(jsonResponse(job, 202))
      .mockResolvedValueOnce(jsonResponse({ job_id: job.job_id, status: "cancellation_requested" }))
      .mockResolvedValueOnce(jsonResponse({ assets: [], limit: 200 }))
      .mockResolvedValueOnce(jsonResponse({ indexed: 0, updated: 0, rejected: 0, limit: 100 }));
    vi.stubGlobal("fetch", fetchMock);
    await expect(api.direct(transcript, 2, 32, highlightResult.candidates[0])).resolves.toMatchObject({ selection: { family_id: "minimal_editorial" } });
    await expect(api.renderEditing("a".repeat(32) + ".mp4", 30, config, [])).resolves.toEqual(job);
    await expect(api.cancelJob(job.job_id)).resolves.toMatchObject({ status: "cancellation_requested" });
    await expect(api.listAssets()).resolves.toEqual([]);
    await expect(api.scanAssets("footage")).resolves.toMatchObject({ limit: 100 });
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual(["/api/editing/direct", "/api/jobs/editing", `/api/jobs/${job.job_id}/cancel`, "/api/library/assets?limit=200", "/api/library/scan"]);
    expect(JSON.parse((fetchMock.mock.calls[1]?.[1] as RequestInit).body as string)).toMatchObject({ input_clip_filename: `${"a".repeat(32)}.mp4`, duration_seconds: 30, configuration: config });
  });

  it("loads only backend registered styles and inspects canonical editing plans", async () => {
    const configuration = { schema_version: 1, style_family_id: "minimal_editorial", style_variant_id: "editorial_classic", aspect_ratio: "9:16", captions: { enabled: true, animation_preset: "gentle_fade", keyword_highlighting: false, position: "lower_third", typography_preset: "clean_sans" }, camera: { movement_preset: "static", intensity: 0 }, motion_graphics: { preset: "none", enabled: false }, transition_preset: "clean_cut", sound_design: { preset: "minimal_natural", enabled: true }, b_roll_strategy: "none" };
    const family = { id: "minimal_editorial", name: "Minimal", description: "", default_variant_id: "editorial_classic", variants: [{ id: "editorial_classic", name: "Classic", description: "", configuration }] };
    const plan = { broll: { placements: [], motion_graphics: [], rationale: "B-roll disabled", visual_analysis: "not_performed" }, sound_design: { enabled: true, duration: 30, source_gain: 0.9, layers: [], ducking: "none", limiter: "sample_peak_0_95", rationale: "No assets" } };
    const fetchMock = vi.fn().mockResolvedValueOnce(jsonResponse({ families: [family] })).mockResolvedValueOnce(jsonResponse(plan));
    vi.stubGlobal("fetch", fetchMock);
    await expect(api.listStyles()).resolves.toEqual([family]);
    await expect(api.inspectEditingPlan("a".repeat(32) + ".mp4", 30, configuration as never, [])).resolves.toEqual(plan);
    const body = JSON.parse((fetchMock.mock.calls[1]?.[1] as RequestInit).body as string);
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual(["/api/editing/styles", "/api/editing/plan"]);
    expect(body).toMatchObject({ input_clip_filename: `${"a".repeat(32)}.mp4`, duration_seconds: 30, configuration });
    expect(api.sourcePreviewUrl("Episode one.mp4")).toBe("/api/media/Episode%20one.mp4/preview");
  });

  it("provides a safe local-backend error when the API cannot be reached", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("network details")));
    await expect(api.listClips()).rejects.toEqual(expect.objectContaining({
      name: "ApiError", message: "Cannot reach the local backend. Make sure ClipForge API is running.",
    } satisfies Partial<ApiError>));
  });

  it("rejects malformed JSON and response objects that do not match the API schema", async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(new Response("not json", { status: 200 }))
      .mockResolvedValueOnce(jsonResponse({ duration: 4, segments: [] }));
    vi.stubGlobal("fetch", fetchMock);
    await expect(api.listClips()).rejects.toMatchObject({ message: "The backend returned an unreadable response." });
    await expect(api.transcribe("sample.mp4")).rejects.toMatchObject({ message: "The backend returned invalid transcription data." });
  });
});
