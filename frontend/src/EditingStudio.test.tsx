import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { EditingStudio, AssetLibrary } from "./EditingStudio";
import type { Asset, Clip, EditingDecision, HighlightCandidate, Job, Transcription } from "./types";

const mocks = vi.hoisted(() => ({ direct: vi.fn(), renderEditing: vi.fn(), previewUrl: vi.fn(), sourcePreviewUrl: vi.fn(), listStyles: vi.fn(), inspectEditingPlan: vi.fn(), listAssets: vi.fn(), scanAssets: vi.fn(), updateAsset: vi.fn() }));
vi.mock("./api", () => ({ api: mocks, formatApiError: (error: unknown) => error instanceof Error ? error.message : "Failed" }));

const transcript: Transcription = { language: "id", duration: 42, segments: [{ start: 1, end: 4, text: "Contoh ucapan.", words: [{ start: 1, end: 2, word: "Contoh" }] }] };
const candidate: HighlightCandidate = { id: "h1", rank: 1, start: 0, end: 10, duration: 10, score: 72, score_components: {}, reasons: ["Timing signal"], transcript_excerpt: "Contoh ucapan." };
const clip: Clip = { filename: `${"a".repeat(32)}.mp4`, size_bytes: 1024, created_at: "2026-01-01", media_type: "video/mp4" };
const baseClipJob: Job = { job_id: "base-job", status: "completed", created_at: "2026-01-01", started_at: "2026-01-01", completed_at: "2026-01-01", output_filename: clip.filename, metadata: { kind: "editing_base_clip", source_input_path: "source.mp4", source_start_seconds: candidate.start, duration_seconds: candidate.duration } };
const decision: EditingDecision = { decision_schema_version: 1, selection: { family_id: "minimal_editorial", variant_id: "editorial_classic", confidence: 0.72, method: "deterministic_rules_v1", reasons: ["Measured speech"], used_signals: ["speaking_rate_wpm"], unavailable_signals: ["emotional_tone"], confidence_meaning: "Rule score separation, not probability." }, configuration: { schema_version: 1, style_family_id: "minimal_editorial", style_variant_id: "editorial_classic", aspect_ratio: "9:16", captions: { enabled: true, animation_preset: "gentle_fade", keyword_highlighting: false, position: "lower_third", typography_preset: "clean_sans" }, camera: { movement_preset: "static", intensity: 0 }, motion_graphics: { preset: "none", enabled: false }, transition_preset: "clean_cut", sound_design: { preset: "minimal_natural", enabled: true }, b_roll_strategy: "none" }, analysis: null };
const asset: Asset = { asset_id: "b".repeat(32), category: "footage", relative_path: "footage/shot.mp4", file_type: ".mp4", duration_seconds: 3, width: 1280, height: 720, file_size: 1234, tags: [], description: "", provenance: "", rights_status: "unverified", license_name: "", restrictions: "", approved_for_use: false };

beforeEach(() => { vi.clearAllMocks(); mocks.direct.mockResolvedValue(decision); mocks.renderEditing.mockResolvedValue({ job_id: "job1", status: "queued" }); mocks.previewUrl.mockReturnValue("/preview"); mocks.sourcePreviewUrl.mockReturnValue("/source-preview"); mocks.listStyles.mockResolvedValue([{ id: "minimal_editorial", name: "Minimal Editorial", description: "", default_variant_id: "editorial_classic", variants: [{ id: "editorial_classic", name: "Editorial Classic", description: "", configuration: decision.configuration }, { id: "other_variant", name: "Other", description: "", configuration: { ...decision.configuration, style_variant_id: "other_variant" } }] }]); mocks.inspectEditingPlan.mockResolvedValue({ broll: { placements: [], motion_graphics: [], rationale: "No matches", visual_analysis: "not_performed" }, sound_design: { enabled: true, duration: 10, source_gain: 0.9, layers: [], ducking: "none", limiter: "sample_peak_0_95", rationale: "No layers" } }); mocks.listAssets.mockResolvedValue([]); mocks.scanAssets.mockResolvedValue({ indexed: 1, updated: 0, rejected: 0, limit: 100 }); });

describe("Editing Studio", () => {
  it("shows session empty state and actual director rationale/signals", async () => {
    const props = { clips: [] as Clip[], jobs: [], media: null, onJob: () => undefined };
    const { rerender } = render(<EditingStudio {...props} transcription={null} candidates={[]}/>);
    expect(screen.getByText(/Transcribe a source/)).toBeInTheDocument();
    rerender(<EditingStudio {...props} clips={[clip]} transcription={transcript} candidates={[candidate]}/>);
    fireEvent.click(screen.getByRole("button", { name: "Select clip candidate 1" }));
    expect(await screen.findByText("Measured speech")).toBeInTheDocument();
    expect(screen.getByText(/not a probability/i)).toBeInTheDocument();
    expect(screen.getByText("emotional tone")).toBeInTheDocument();
  });

  it("previews an actual managed clip and prevents duplicate render submission", async () => {
    const onJob = vi.fn();
    render(<EditingStudio clips={[clip]} jobs={[baseClipJob]} media={{ input_path: "source.mp4", size_bytes: 200 }} transcription={transcript} candidates={[candidate]} onJob={onJob}/>);
    await screen.findByText("Measured speech");
    expect(screen.getByText(/interval verified/)).toBeInTheDocument();
    expect(screen.getByLabelText("Source media preview")).toHaveAttribute("src", "/source-preview");
    fireEvent.click(screen.getByRole("button", { name: "Render selected edit" }));
    await waitFor(() => expect(mocks.renderEditing).toHaveBeenCalledOnce());
    expect(onJob).toHaveBeenCalledWith({ job_id: "job1", status: "queued" });
    expect(mocks.renderEditing).toHaveBeenCalledWith(clip.filename, 10, decision.configuration, [{ text: "Contoh ucapan.", start: 1, end: 4, words: [{ text: "Contoh", start: 1, end: 2 }] }]);
  });

  it("keeps caption word timings inside cues and chunks oversized word groups", async () => {
    const words = Array.from({ length: 43 }, (_, index) => ({ start: index * 0.2 - 0.05, end: index * 0.2 + 0.03, word: `w${index}` }));
    const longTranscript: Transcription = { ...transcript, segments: [{ start: -0.1, end: 8, text: "Caption words", words }] };
    render(<EditingStudio clips={[clip]} jobs={[baseClipJob]} media={{ input_path: "source.mp4", size_bytes: 200 }} transcription={longTranscript} candidates={[candidate]} onJob={() => undefined}/>);
    await screen.findByText("Measured speech");
    fireEvent.click(screen.getByRole("button", { name: "Render selected edit" }));
    await waitFor(() => expect(mocks.renderEditing).toHaveBeenCalledOnce());
    const captions = mocks.renderEditing.mock.calls[0]![3] as Array<{ text: string; start: number; end: number; words: Array<{ text: string; start: number; end: number }> }>;
    expect(captions).toHaveLength(2);
    expect(captions[0]!.words).toHaveLength(40);
    expect(captions[1]!.words).toHaveLength(1);
    for (const cue of captions) for (const word of cue.words) {
      expect(word.start).toBeGreaterThanOrEqual(cue.start);
      expect(word.end).toBeLessThanOrEqual(cue.end);
    }
  });

  it("ignores a stale Director response after selecting a different highlight", async () => {
    let finishFirst!: (value: EditingDecision) => void;
    const first = new Promise<EditingDecision>((resolve) => { finishFirst = resolve; });
    mocks.direct.mockReturnValueOnce(first).mockResolvedValueOnce({ ...decision, selection: { ...decision.selection, family_id: "dynamic_social", reasons: ["New selection"] } });
    const second = { ...candidate, id: "h2", rank: 2, start: 10, end: 20 };
    render(<EditingStudio clips={[]} jobs={[]} media={null} transcription={transcript} candidates={[candidate, second]} onJob={() => undefined}/>);
    fireEvent.click(screen.getByRole("button", { name: "Select clip candidate 1" }));
    fireEvent.click(screen.getByRole("button", { name: "Select clip candidate 2" }));
    expect(await screen.findByText("New selection")).toBeInTheDocument();
    finishFirst(decision);
    await waitFor(() => expect(screen.queryByText("Measured speech")).not.toBeInTheDocument());
  });

  it("keeps registered style overrides per candidate and restores the Director choice", async () => {
    const second = { ...candidate, id: "h2", rank: 2, start: 10, end: 20 };
    render(<EditingStudio clips={[]} jobs={[]} media={null} transcription={transcript} candidates={[candidate, second]} onJob={() => undefined}/>);
    const style = await screen.findByLabelText("Effective registered style");
    fireEvent.change(style, { target: { value: "other_variant" } });
    expect(screen.getByText("User override · session only")).toBeInTheDocument();
    expect(style).toHaveValue("other_variant");
    fireEvent.click(screen.getByRole("button", { name: "Select clip candidate 2" }));
    await waitFor(() => expect(screen.getByLabelText("Effective registered style")).toHaveValue("editorial_classic"));
    expect(screen.getByText("AI selection · no override")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Select clip candidate 1" }));
    expect(await screen.findByLabelText("Effective registered style")).toHaveValue("other_variant");
    fireEvent.click(screen.getByRole("button", { name: "Restore AI selection" }));
    expect(screen.getByLabelText("Effective registered style")).toHaveValue("editorial_classic");
  });

  it("seeks source playback to a real transcript timestamp", async () => {
    render(<EditingStudio clips={[]} jobs={[]} media={{ input_path: "source.mp4", size_bytes: 100 }} transcription={transcript} candidates={[candidate]} onJob={() => undefined}/>);
    await screen.findByText("Measured speech");
    const video = screen.getByLabelText("Source media preview");
    let currentTime = 0;
    Object.defineProperty(video, "readyState", { configurable: true, value: 2 });
    Object.defineProperty(video, "duration", { configurable: true, value: 42 });
    Object.defineProperty(video, "currentTime", { configurable: true, get: () => currentTime, set: (value: number) => { currentTime = value; } });
    fireEvent.click(screen.getByRole("button", { name: "0:01" }));
    expect(currentTime).toBe(1);
  });

  it("displays transcript text with missing timestamps without inventing a seek time", async () => {
    const untimed = { language: "id", duration: 42, segments: [{ text: "Untimed words" }] } as unknown as Transcription;
    render(<EditingStudio clips={[]} jobs={[]} media={{ input_path: "source.mp4", size_bytes: 100 }} transcription={untimed} candidates={[candidate]} onJob={() => undefined}/>);
    expect(await screen.findByText("Untimed words")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Time unavailable" })).toBeDisabled();
  });

  it("plays the real managed completed output and shows returned metadata", async () => {
    const rendered: Job = { job_id: "edit-1", status: "completed", created_at: "2026-01-01T00:00:00Z", started_at: "2026-01-01T00:00:01Z", completed_at: "2026-01-01T00:00:05Z", output_filename: `${"c".repeat(32)}.mp4`, metadata: { kind: "remotion_editing_render", duration: 10, width: 720, height: 1280, fps: 30 } };
    render(<EditingStudio clips={[]} jobs={[rendered]} media={null} transcription={transcript} candidates={[candidate]} onJob={() => undefined}/>);
    fireEvent.click(screen.getByRole("button", { name: "Rendered output" }));
    expect(await screen.findByLabelText("Rendered editing output preview")).toHaveAttribute("src", "/preview");
    expect(screen.getByText(/10.0 sec · 720 × 1280 · managed rendered output/)).toBeInTheDocument();
  });

  it("shows managed asset rights status and scanning feedback", async () => {
    mocks.listAssets.mockResolvedValue([asset]);
    render(<AssetLibrary/>);
    expect(await screen.findByText(/Rights: unverified · Not approved/)).toBeInTheDocument();
    expect(screen.getByText(/not independently verified/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Scan library folders" }));
    expect(await screen.findByRole("status")).toHaveTextContent("1 indexed");
  });

  it("saves user-entered provenance and refuses approval for unverified rights", async () => {
    mocks.listAssets.mockResolvedValue([asset]);
    mocks.updateAsset.mockImplementation(async (_id: string, metadata: Partial<Asset>) => ({ ...asset, ...metadata }));
    render(<AssetLibrary/>);
    await screen.findByText(/Rights: unverified/);
    expect(screen.getByLabelText("Allow automatic use")).toBeDisabled();
    fireEvent.click(screen.getByText("Rights & metadata"));
    fireEvent.change(screen.getByLabelText("Provenance"), { target: { value: "User owned recording" } });
    fireEvent.change(screen.getByLabelText("Rights status"), { target: { value: "public_domain" } });
    fireEvent.click(screen.getByLabelText("Allow automatic use"));
    fireEvent.click(screen.getByRole("button", { name: "Save metadata" }));
    await waitFor(() => expect(mocks.updateAsset).toHaveBeenCalledWith(asset.asset_id, expect.objectContaining({ provenance: "User owned recording", rights_status: "public_domain", approved_for_use: true })));
  });
});
