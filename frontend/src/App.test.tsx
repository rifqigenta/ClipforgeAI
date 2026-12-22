import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import App, {
  formatTime,
  HighlightCard,
  normalizeYouTubeUrl,
  StatusBadge,
} from "./App";
import type {
  Clip,
  HighlightCandidate,
  HighlightResult,
  Job,
  JobStatus,
  Transcription,
} from "./types";

const mockApi = vi.hoisted(() => ({
  listClips: vi.fn(),
  listManagedSources: vi.fn(),
  downloadMediaUrl: vi.fn(),
  acquireYouTubeSource: vi.fn(),
  uploadMedia: vi.fn(),
  startTranscription: vi.fn(),
  getTranscriptionJob: vi.fn(),
  getTranscriptionResult: vi.fn(),
  cancelTranscription: vi.fn(),
  analyzeHighlights: vi.fn(),
  render: vi.fn(),
  quickClip: vi.fn(),
  getJob: vi.fn(),
  previewUrl: vi.fn(),
  downloadUrl: vi.fn(),
  deleteClip: vi.fn(),
  direct: vi.fn(),
  renderEditing: vi.fn(),
  listAssets: vi.fn(),
  scanAssets: vi.fn(),
  updateAsset: vi.fn(),
  listStyles: vi.fn(),
  inspectEditingPlan: vi.fn(),
  sourcePreviewUrl: vi.fn(),
  getSourceInfo: vi.fn(),
  inspectYouTubeSource: vi.fn(),
  youtubeAccount: vi.fn(),
  youtubeConnectUrl: vi.fn(),
  disconnectYouTube: vi.fn(),
  startYouTubeUpload: vi.fn(),
  cancelYouTubeUpload: vi.fn(),
}));

vi.mock("./api", () => ({
  api: mockApi,
  ApiError: class ApiError extends Error {
    status?: number;
  },
  formatApiError: (error: unknown) =>
    error instanceof Error ? error.message : "Request failed.",
  isSupportedVideo: (file: File) =>
    /\.(mp4|mov|mkv|webm|avi|m4v)$/i.test(file.name),
}));

const candidate: HighlightCandidate = {
  id: "candidate-001",
  rank: 1,
  start: 125,
  end: 155,
  duration: 30,
  score: 82.25,
  score_components: { lexical_novelty: 0.8, segment_density: 0.6 },
  reasons: ["Distinct phrasing", "A question is followed by another utterance"],
  transcript_excerpt: "Ini momen yang menarik untuk diperiksa.",
};
const transcription: Transcription = {
  language: "id",
  duration: 180,
  segments: [
    {
      start: 125,
      end: 130,
      text: "Ini momen yang menarik untuk diperiksa.",
      words: [{ start: 125, end: 127, word: "Ini" }],
    },
  ],
};
const highlights: HighlightResult = {
  analysis: "local_transcript_signals_v2",
  scoring: {
    algorithm: "local_transcript_signals_v2",
    weights: { novelty: 0.2 },
    formula: "weighted sum",
    score_scale: 100,
    component_rounding_decimals: 4,
    score_rounding_decimals: 2,
    unavailable_components: [],
  },
  source_duration: 180,
  candidate_count: 1,
  warnings: [],
  candidates: [candidate],
};
const queuedJob: Job = {
  job_id: "job-test-1",
  status: "queued",
  created_at: "2026-01-01T00:00:00Z",
  started_at: null,
  completed_at: null,
};

beforeEach(() => {
  vi.clearAllMocks();
  sessionStorage.clear();
  localStorage.clear();
  mockApi.listClips.mockResolvedValue({
    clips: [],
    total: 0,
    limit: 100,
    offset: 0,
  });
  mockApi.listManagedSources.mockResolvedValue([]);
  mockApi.downloadMediaUrl.mockResolvedValue({
    filename: "downloaded.mp4",
    title: "Downloaded",
    duration_seconds: 8,
    source_url: "https://example.com/video.mp4",
    source_type: "direct_download",
    relative_path: "downloaded.mp4",
    size_bytes: 1024,
    imported_at: "2026-01-01T00:00:00Z",
  });
  mockApi.acquireYouTubeSource.mockResolvedValue({
    filename: "youtube.mp4",
    title: "Authorized video",
    duration_seconds: 12,
    source_url: "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    source_type: "youtube_download",
    relative_path: "youtube.mp4",
    size_bytes: 100,
    imported_at: "2026-01-01T00:00:00Z",
  });
  mockApi.listAssets.mockResolvedValue([]);
  mockApi.listStyles.mockResolvedValue([]);
  mockApi.inspectEditingPlan.mockResolvedValue({
    broll: {
      placements: [],
      motion_graphics: [],
      rationale: "None",
      visual_analysis: "not_performed",
    },
    sound_design: {
      enabled: true,
      duration: 1,
      source_gain: 1,
      layers: [],
      ducking: "none",
      limiter: "sample_peak_0_95",
      rationale: "None",
    },
  });
  mockApi.sourcePreviewUrl.mockReturnValue("/api/media/source.mp4/preview");
  mockApi.getSourceInfo.mockResolvedValue({
    width: 1920,
    height: 1080,
    video_codec: "h264",
    audio_codec: "aac",
    bitrate: 2500000,
    duration_seconds: 12,
    quality_source: "original_managed_media",
  });
  mockApi.youtubeAccount.mockResolvedValue({
    configured: false,
    connected: false,
  });
  mockApi.youtubeConnectUrl.mockReturnValue("/api/youtube/connect");
  mockApi.inspectYouTubeSource.mockResolvedValue({
    status: "metadata_retrieved",
    acquisition_status: "unsupported_source",
    canonical_url: `https://www.youtube.com/watch?v=dQw4w9WgXcQ`,
    video_id: "dQw4w9WgXcQ",
    metadata: {
      video_id: "dQw4w9WgXcQ",
      title: "Episode title",
      channel_title: "Podcast",
      duration: "PT10M",
      published_at: null,
      thumbnail_url: null,
    },
    message:
      "Official YouTube APIs do not provide a source video file for transcription. Use a local file you are authorized to process.",
  });
  mockApi.startYouTubeUpload.mockResolvedValue(queuedJob);
  mockApi.direct.mockResolvedValue({
    decision_schema_version: 1,
    selection: {
      family_id: "minimal_editorial",
      variant_id: "editorial_classic",
      confidence: 0.7,
      method: "deterministic_rules_v1",
      reasons: ["Test rationale"],
      used_signals: [],
      unavailable_signals: [],
      confidence_meaning: "Rule-score separation; not a probability.",
    },
    configuration: {
      schema_version: 1,
      style_family_id: "minimal_editorial",
      style_variant_id: "editorial_classic",
      aspect_ratio: "9:16",
      captions: {
        enabled: true,
        animation_preset: "gentle_fade",
        keyword_highlighting: false,
        position: "lower_third",
        typography_preset: "clean_sans",
      },
      camera: { movement_preset: "static", intensity: 0 },
      motion_graphics: { preset: "none", enabled: false },
      transition_preset: "clean_cut",
      sound_design: { preset: "minimal_natural", enabled: true },
      b_roll_strategy: "none",
    },
    analysis: null,
  });
  mockApi.uploadMedia.mockResolvedValue({
    input_path: "sample.mp4",
    size_bytes: 1024,
  });
  mockApi.startTranscription.mockResolvedValue({
    job_id: "transcription-job-1",
    status: "queued",
    created_at: "2026-01-01T00:00:00Z",
    started_at: null,
    completed_at: null,
    stage: "queued",
  });
  mockApi.getTranscriptionJob.mockResolvedValue({
    job_id: "transcription-job-1",
    status: "completed",
    created_at: "2026-01-01T00:00:00Z",
    started_at: "2026-01-01T00:00:01Z",
    completed_at: "2026-01-01T00:00:02Z",
    stage: "completed",
  });
  mockApi.getTranscriptionResult.mockResolvedValue(transcription);
  mockApi.analyzeHighlights.mockResolvedValue(highlights);
  mockApi.render.mockResolvedValue(queuedJob);
  mockApi.quickClip.mockResolvedValue(queuedJob);
  mockApi.getJob.mockResolvedValue(queuedJob);
  mockApi.previewUrl.mockImplementation(
    (filename: string) => `/api/clips/${filename}/preview`,
  );
  mockApi.downloadUrl.mockImplementation(
    (filename: string) => `/api/clips/${filename}/download`,
  );
});

describe("dashboard review components", () => {
  it.each([
    `https://www.youtube.com/watch?v=dQw4w9WgXcQ`,
    `https://youtu.be/dQw4w9WgXcQ`,
    `https://www.youtube.com/shorts/dQw4w9WgXcQ`,
  ])("normalizes supported YouTube URL %s", (url) => {
    expect(normalizeYouTubeUrl(url)).toBe(
      "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    );
  });

  it("rejects malformed and non-YouTube links before the API call", async () => {
    expect(
      normalizeYouTubeUrl(
        "https://youtube.com.evil.example/watch?v=dQw4w9WgXcQ",
      ),
    ).toBeNull();
    expect(
      normalizeYouTubeUrl("http://youtube.com/watch?v=dQw4w9WgXcQ"),
    ).toBeNull();
    render(<App />);
    fireEvent.change(screen.getByLabelText("YouTube video URL"), {
      target: { value: "https://example.com/not-youtube" },
    });
    fireEvent.click(screen.getByRole("checkbox", { name: /I own this video/ }));
    fireEvent.click(
      screen.getByRole("button", { name: "Acquire YouTube video" }),
    );
    expect(
      await screen.findByText("Enter a supported secure YouTube video URL."),
    ).toBeInTheDocument();
    expect(mockApi.acquireYouTubeSource).not.toHaveBeenCalled();
  });

  it("requires rights confirmation and selects acquired YouTube media for transcription", async () => {
    render(<App />);
    fireEvent.change(screen.getByLabelText("YouTube video URL"), {
      target: { value: "https://youtu.be/dQw4w9WgXcQ" },
    });
    const button = screen.getByRole("button", {
      name: "Acquire YouTube video",
    });
    expect(button).toBeDisabled();
    fireEvent.click(screen.getByRole("checkbox", { name: /I own this video/ }));
    fireEvent.click(button);
    expect(await screen.findByText("Authorized video")).toBeInTheDocument();
    expect(mockApi.acquireYouTubeSource).toHaveBeenCalledWith(
      "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
      true,
    );
    expect(screen.getByText(/Ready to transcribe/)).toBeInTheDocument();
  });

  it("requires explicit confirmation for a private-by-default managed-output upload", async () => {
    const output: Clip = {
      filename: `${"a".repeat(32)}.mp4`,
      size_bytes: 1024,
      created_at: "2026-01-01T00:00:00Z",
      media_type: "video/mp4",
    };
    mockApi.listClips.mockResolvedValue({
      clips: [output],
      total: 1,
      limit: 100,
      offset: 0,
    });
    mockApi.youtubeAccount.mockResolvedValue({
      configured: true,
      connected: true,
    });
    render(<App />);
    await screen.findByText(
      "Authorization saved · checked when an upload starts",
    );
    fireEvent.click(screen.getByText("Upload this rendered output to YouTube"));
    expect(screen.getByLabelText("Visibility")).toHaveValue("private");
    const uploadButton = screen.getByRole("button", {
      name: "Upload to YouTube",
    });
    expect(uploadButton).toBeDisabled();
    fireEvent.click(
      screen.getByRole("checkbox", { name: /I confirm this is my video/ }),
    );
    fireEvent.click(uploadButton);
    await waitFor(() =>
      expect(mockApi.startYouTubeUpload).toHaveBeenCalledOnce(),
    );
    const [filename, details] = mockApi.startYouTubeUpload.mock.calls[0]!;
    expect(filename).toBe(output.filename);
    expect(details).toMatchObject({
      visibility: "private",
      confirm_upload: true,
      title: expect.any(String),
      request_id: expect.any(String),
    });
  });

  it("formats timestamps as readable media time", () => {
    expect(formatTime(65)).toBe("1:05");
    expect(formatTime(3661)).toBe("1:01:01");
    expect(formatTime(-3)).toBe("0:00");
  });

  it.each([
    "queued",
    "processing",
    "completed",
    "failed",
    "cancelled",
  ] as JobStatus[])("shows the actual %s job state", (status) => {
    render(<StatusBadge status={status} />);
    expect(
      screen.getByText(
        {
          queued: "Queued",
          processing: "In progress",
          completed: "Ready",
          failed: "Failed",
          cancelled: "Cancelled",
        }[status],
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Queued|In progress|Ready|Failed|Cancelled/),
    ).toHaveClass(`status-${status}`);
  });

  it("shows score, heuristic explanation, transcript excerpt and components for selection", () => {
    const onSelect = vi.fn();
    render(
      <HighlightCard
        candidate={candidate}
        selected={false}
        onSelect={onSelect}
      />,
    );
    expect(screen.getByText("82.3")).toBeInTheDocument();
    expect(screen.getByText("Distinct phrasing")).toBeInTheDocument();
    expect(
      screen.getByText("Ini momen yang menarik untuk diperiksa.", {
        exact: false,
      }),
    ).toBeInTheDocument();
    expect(screen.getByText("lexical novelty")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Select this moment/ }));
    expect(onSelect).toHaveBeenCalledOnce();
  });

  it("marks a selected candidate clearly", () => {
    render(
      <HighlightCard
        candidate={candidate}
        selected
        onSelect={() => undefined}
      />,
    );
    expect(
      screen.getByRole("button", { name: /Selected for render/ }),
    ).toHaveAttribute("aria-pressed", "true");
  });

  it("connects import, transcript review, highlight selection, and a queued render", async () => {
    render(<App />);
    const file = new File(["synthetic fixture"], "sample.mp4", {
      type: "video/mp4",
    });
    fireEvent.change(screen.getByLabelText("Choose a video file"), {
      target: { files: [file] },
    });

    expect(await screen.findByText(/Ready to transcribe/)).toBeInTheDocument();
    expect(mockApi.uploadMedia).toHaveBeenCalledWith(file);
    fireEvent.click(screen.getByRole("button", { name: /Transcribe video/ }));
    expect(
      await screen.findByText(transcription.segments[0]!.text),
    ).toBeInTheDocument();
    expect(mockApi.startTranscription).toHaveBeenCalledWith("sample.mp4");
    expect(mockApi.getTranscriptionResult).toHaveBeenCalledWith(
      "transcription-job-1",
    );
    fireEvent.click(screen.getByRole("button", { name: /Find highlights/ }));
    expect(await screen.findByText("82.3")).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: /Selected for render/ }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: /Render selected moment/ }),
    );

    await waitFor(() =>
      expect(mockApi.render).toHaveBeenCalledWith(
        "sample.mp4",
        candidate,
        transcription,
        expect.objectContaining({ template_id: "clean" }),
      ),
    );
    expect(
      await screen.findByText(
        "Vertical render queued. Its status will update here while it runs.",
      ),
    ).toBeInTheDocument();
    expect(await screen.findByText("Queued")).toBeInTheDocument();
  }, 15000);

  it("polls a running transcription job and loads its result after completion", async () => {
    mockApi.getTranscriptionJob
      .mockResolvedValueOnce({
        job_id: "transcription-job-1",
        status: "running",
        created_at: "2026-01-01T00:00:00Z",
        started_at: "2026-01-01T00:00:01Z",
        completed_at: null,
        stage: "transcribing",
      })
      .mockResolvedValueOnce({
        job_id: "transcription-job-1",
        status: "completed",
        created_at: "2026-01-01T00:00:00Z",
        started_at: "2026-01-01T00:00:01Z",
        completed_at: "2026-01-01T00:00:02Z",
        stage: "completed",
      });
    render(<App />);
    const file = new File(["synthetic fixture"], "long-video.mp4", {
      type: "video/mp4",
    });
    fireEvent.change(screen.getByLabelText("Choose a video file"), {
      target: { files: [file] },
    });
    expect(await screen.findByText(/Ready to transcribe/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Transcribe video/ }));

    expect(
      await screen.findByText(
        "Processing audio with Whisper on CPU. No percentage estimate is available.",
      ),
    ).toBeInTheDocument();
    expect(
      await screen.findByText(
        transcription.segments[0]!.text,
        {},
        { timeout: 5000 },
      ),
    ).toBeInTheDocument();
    expect(mockApi.getTranscriptionJob).toHaveBeenCalledTimes(2);
    expect(mockApi.getTranscriptionResult).toHaveBeenCalledWith(
      "transcription-job-1",
    );
  }, 15000);

  it("shows managed source media and lets the user select it for processing", async () => {
    mockApi.listManagedSources.mockResolvedValue([
      {
        filename: "saved.mp4",
        title: "Saved source",
        duration_seconds: 12,
        source_url: null,
        source_type: "local_upload",
        relative_path: "saved.mp4",
        size_bytes: 1024,
        imported_at: "2026-01-01T00:00:00Z",
      },
    ]);
    render(<App />);
    fireEvent.click(
      await screen.findByRole("button", { name: /Saved source/ }),
    );
    expect(await screen.findByText("Source ready")).toBeInTheDocument();
    expect(
      await screen.findByText(/Original source · 1920×1080 · H264 \/ AAC/),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Transcribe video/ }));
    await waitFor(() =>
      expect(mockApi.startTranscription).toHaveBeenCalledWith("saved.mp4"),
    );
  });

  it("does not attach a late transcription result after the user switches sources", async () => {
    mockApi.listManagedSources.mockResolvedValue([
      {
        filename: "saved.mp4",
        title: "Saved source",
        duration_seconds: 12,
        source_url: null,
        source_type: "local_upload",
        relative_path: "saved.mp4",
        size_bytes: 1024,
        imported_at: "2026-01-01T00:00:00Z",
      },
      {
        filename: "other.mp4",
        title: "Other source",
        duration_seconds: 12,
        source_url: null,
        source_type: "local_upload",
        relative_path: "other.mp4",
        size_bytes: 1024,
        imported_at: "2026-01-01T00:00:00Z",
      },
    ]);
    let completeResult!: (value: Transcription) => void;
    mockApi.getTranscriptionResult.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          completeResult = resolve;
        }),
    );
    render(<App />);
    fireEvent.click(
      await screen.findByRole("button", { name: /Saved source/ }),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: /Transcribe video/ }),
    );
    await waitFor(() =>
      expect(mockApi.getTranscriptionResult).toHaveBeenCalledWith(
        "transcription-job-1",
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: /Other source/ }));
    await act(async () => {
      completeResult(transcription);
    });
    expect(
      await screen.findByText("Your transcript will appear here"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("Ini momen yang menarik untuk diperiksa."),
    ).not.toBeInTheDocument();
  });

  it("downloads a direct authorized video URL and makes it ready to transcribe", async () => {
    render(<App />);
    fireEvent.change(screen.getByLabelText("Direct video file URL"), {
      target: { value: "https://example.com/video.mp4" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Download video" }));
    expect(
      await screen.findByText(
        "Video downloaded, validated, and added to managed source media.",
      ),
    ).toBeInTheDocument();
    expect(mockApi.downloadMediaUrl).toHaveBeenCalledWith(
      "https://example.com/video.mp4",
    );
    fireEvent.click(screen.getByRole("button", { name: /Transcribe video/ }));
    await waitFor(() =>
      expect(mockApi.startTranscription).toHaveBeenCalledWith("downloaded.mp4"),
    );
  });

  it("sends only one transcription request for repeated activation while one is pending", async () => {
    mockApi.listManagedSources.mockResolvedValue([
      {
        filename: "saved.mp4",
        title: "Saved source",
        duration_seconds: 12,
        source_url: null,
        source_type: "local_upload",
        relative_path: "saved.mp4",
        size_bytes: 1024,
        imported_at: "2026-01-01T00:00:00Z",
      },
    ]);
    let complete!: (result: Transcription) => void;
    mockApi.startTranscription.mockImplementation(
      () =>
        new Promise((resolve) => {
          complete = () =>
            resolve({
              job_id: "transcription-job-1",
              status: "queued",
              created_at: "2026-01-01T00:00:00Z",
              started_at: null,
              completed_at: null,
              stage: "queued",
            });
        }),
    );
    render(<App />);
    fireEvent.click(
      await screen.findByRole("button", { name: /Saved source/ }),
    );
    const transcribe = await screen.findByRole("button", {
      name: /Transcribe video/,
    });
    act(() => {
      transcribe.dispatchEvent(new MouseEvent("click", { bubbles: true }));
      transcribe.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    expect(mockApi.startTranscription).toHaveBeenCalledTimes(1);
    expect(mockApi.startTranscription).toHaveBeenCalledWith("saved.mp4");
    await act(async () => {
      complete(transcription);
    });
  });

  it("rejects unsupported files before sending them to the API", async () => {
    render(<App />);
    const file = new File(["not media"], "notes.txt", { type: "text/plain" });
    fireEvent.change(screen.getByLabelText("Choose a video file"), {
      target: { files: [file] },
    });
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Choose a video in MP4, MOV, MKV, WebM, AVI, or M4V format.",
    );
    expect(mockApi.uploadMedia).not.toHaveBeenCalled();
  });

  it("shows server validation feedback when upload fails", async () => {
    mockApi.uploadMedia.mockRejectedValue(
      new Error("Upload exceeds the configured media size limit."),
    );
    render(<App />);
    const file = new File(["synthetic fixture"], "large.mp4", {
      type: "video/mp4",
    });
    fireEvent.change(screen.getByLabelText("Choose a video file"), {
      target: { files: [file] },
    });
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Upload exceeds the configured media size limit.",
    );
  });

  it("renders managed clip preview, metadata, and download links", async () => {
    const filename = `${"a".repeat(32)}.mp4`;
    mockApi.listClips.mockResolvedValue({
      clips: [
        {
          filename,
          size_bytes: 1024 * 1024,
          created_at: "2026-01-01T00:00:00Z",
          media_type: "video/mp4",
        },
      ],
      total: 1,
      limit: 100,
      offset: 0,
    });
    render(<App />);
    const preview = await screen.findByLabelText(`Preview ${filename}`);
    expect(preview).toHaveAttribute("src", `/api/clips/${filename}/preview`);
    fireEvent.error(preview);
    expect(screen.getByText("Preview unavailable")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Download/ })).toHaveAttribute(
      "href",
      `/api/clips/${filename}/download`,
    );
    expect(screen.getByText(/1\.0 MB/)).toBeInTheDocument();
  });
});
