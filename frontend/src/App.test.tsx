import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import App, { formatTime, HighlightCard, StatusBadge } from "./App";
import type { HighlightCandidate, HighlightResult, Job, JobStatus, Transcription } from "./types";

const mockApi = vi.hoisted(() => ({
  listClips: vi.fn(), uploadMedia: vi.fn(), transcribe: vi.fn(), analyzeHighlights: vi.fn(),
  render: vi.fn(), quickClip: vi.fn(), getJob: vi.fn(), previewUrl: vi.fn(), downloadUrl: vi.fn(), deleteClip: vi.fn(),
}));

vi.mock("./api", () => ({
  api: mockApi,
  ApiError: class ApiError extends Error { status?: number; },
  formatApiError: (error: unknown) => error instanceof Error ? error.message : "Request failed.",
  isSupportedVideo: (file: File) => /\.(mp4|mov|mkv|webm|avi|m4v)$/i.test(file.name),
}));

const candidate: HighlightCandidate = {
  id: "candidate-001", rank: 1, start: 125, end: 155, duration: 30, score: 82.25,
  score_components: { lexical_novelty: 0.8, segment_density: 0.6 },
  reasons: ["Distinct phrasing", "A question is followed by another utterance"],
  transcript_excerpt: "Ini momen yang menarik untuk diperiksa.",
};
const transcription: Transcription = {
  language: "id", duration: 180,
  segments: [{ start: 125, end: 130, text: "Ini momen yang menarik untuk diperiksa.", words: [{ start: 125, end: 127, word: "Ini" }] }],
};
const highlights: HighlightResult = {
  analysis: "local_transcript_signals_v2",
  scoring: { algorithm: "local_transcript_signals_v2", weights: { novelty: 0.2 }, formula: "weighted sum", score_scale: 100, component_rounding_decimals: 4, score_rounding_decimals: 2, unavailable_components: [] },
  source_duration: 180, candidate_count: 1, warnings: [], candidates: [candidate],
};
const queuedJob: Job = { job_id: "job-test-1", status: "queued", created_at: "2026-01-01T00:00:00Z", started_at: null, completed_at: null };

beforeEach(() => {
  vi.clearAllMocks();
  sessionStorage.clear();
  localStorage.clear();
  mockApi.listClips.mockResolvedValue({ clips: [], total: 0, limit: 100, offset: 0 });
  mockApi.uploadMedia.mockResolvedValue({ input_path: "sample.mp4", size_bytes: 1024 });
  mockApi.transcribe.mockResolvedValue(transcription);
  mockApi.analyzeHighlights.mockResolvedValue(highlights);
  mockApi.render.mockResolvedValue(queuedJob);
  mockApi.quickClip.mockResolvedValue(queuedJob);
  mockApi.getJob.mockResolvedValue(queuedJob);
  mockApi.previewUrl.mockImplementation((filename: string) => `/api/clips/${filename}/preview`);
  mockApi.downloadUrl.mockImplementation((filename: string) => `/api/clips/${filename}/download`);
});

describe("dashboard review components", () => {
  it("formats timestamps as readable media time", () => {
    expect(formatTime(65)).toBe("1:05");
    expect(formatTime(3661)).toBe("1:01:01");
    expect(formatTime(-3)).toBe("0:00");
  });

  it.each(["queued", "processing", "completed", "failed"] as JobStatus[])("shows the actual %s job state", (status) => {
    render(<StatusBadge status={status}/>);
    expect(screen.getByText({ queued: "Queued", processing: "In progress", completed: "Ready", failed: "Failed" }[status])).toBeInTheDocument();
    expect(screen.getByText(/Queued|In progress|Ready|Failed/)).toHaveClass(`status-${status}`);
  });

  it("shows score, heuristic explanation, transcript excerpt and components for selection", () => {
    const onSelect = vi.fn();
    render(<HighlightCard candidate={candidate} selected={false} onSelect={onSelect}/>);
    expect(screen.getByText("82.3")).toBeInTheDocument();
    expect(screen.getByText("Distinct phrasing")).toBeInTheDocument();
    expect(screen.getByText("Ini momen yang menarik untuk diperiksa.", { exact: false })).toBeInTheDocument();
    expect(screen.getByText("lexical novelty")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Select this moment/ }));
    expect(onSelect).toHaveBeenCalledOnce();
  });

  it("marks a selected candidate clearly", () => {
    render(<HighlightCard candidate={candidate} selected onSelect={() => undefined}/>);
    expect(screen.getByRole("button", { name: /Selected for render/ })).toHaveAttribute("aria-pressed", "true");
  });

  it("connects import, transcript review, highlight selection, and a queued render", async () => {
    render(<App/>);
    const file = new File(["synthetic fixture"], "sample.mp4", { type: "video/mp4" });
    fireEvent.change(screen.getByLabelText("Choose a video file"), { target: { files: [file] } });

    expect(await screen.findByText(/Ready to transcribe/)).toBeInTheDocument();
    expect(mockApi.uploadMedia).toHaveBeenCalledWith(file);
    fireEvent.click(screen.getByRole("button", { name: /Transcribe video/ }));
    expect(await screen.findByText(transcription.segments[0]!.text)).toBeInTheDocument();
    expect(mockApi.transcribe).toHaveBeenCalledWith("sample.mp4");
    fireEvent.click(screen.getByRole("button", { name: /Find highlights/ }));
    expect(await screen.findByText("82.3")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Selected for render/ }));
    fireEvent.click(screen.getByRole("button", { name: /Render selected moment/ }));

    await waitFor(() => expect(mockApi.render).toHaveBeenCalledWith(
      "sample.mp4", candidate, transcription, expect.objectContaining({ template_id: "clean" }),
    ));
    expect(await screen.findByText("Vertical render queued. Its status will update here while it runs.")).toBeInTheDocument();
    expect(await screen.findByText("Queued")).toBeInTheDocument();
  });

  it("rejects unsupported files before sending them to the API", async () => {
    render(<App/>);
    const file = new File(["not media"], "notes.txt", { type: "text/plain" });
    fireEvent.change(screen.getByLabelText("Choose a video file"), { target: { files: [file] } });
    expect(await screen.findByRole("alert")).toHaveTextContent("Choose a video in MP4, MOV, MKV, WebM, AVI, or M4V format.");
    expect(mockApi.uploadMedia).not.toHaveBeenCalled();
  });

  it("shows server validation feedback when upload fails", async () => {
    mockApi.uploadMedia.mockRejectedValue(new Error("Upload exceeds the configured media size limit."));
    render(<App/>);
    const file = new File(["synthetic fixture"], "large.mp4", { type: "video/mp4" });
    fireEvent.change(screen.getByLabelText("Choose a video file"), { target: { files: [file] } });
    expect(await screen.findByRole("alert")).toHaveTextContent("Upload exceeds the configured media size limit.");
  });

  it("renders managed clip preview, metadata, and download links", async () => {
    const filename = `${"a".repeat(32)}.mp4`;
    mockApi.listClips.mockResolvedValue({
      clips: [{ filename, size_bytes: 1024 * 1024, created_at: "2026-01-01T00:00:00Z", media_type: "video/mp4" }],
      total: 1, limit: 100, offset: 0,
    });
    render(<App/>);
    const preview = await screen.findByLabelText(`Preview ${filename}`);
    expect(preview).toHaveAttribute("src", `/api/clips/${filename}/preview`);
    fireEvent.error(preview);
    expect(screen.getByText("Preview unavailable")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Download/ })).toHaveAttribute("href", `/api/clips/${filename}/download`);
    expect(screen.getByText(/1\.0 MB/)).toBeInTheDocument();
  });
});
