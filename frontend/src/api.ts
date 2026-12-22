import type {
  ClipList,
  Asset,
  EditingDecision,
  EditingConfiguration,
  EditingPlan,
  EditingJobRequest,
  HighlightResult,
  Job,
  SubtitleSettings,
  Transcription,
  TranscriptionJob,
  RegisteredStyleFamily,
  UploadedMedia,
  ManagedSource,
  SourceTechnicalInfo,
  YouTubeAccount,
  YouTubeSourceIntake,
  YouTubeUploadDetails,
} from "./types";

const configuredBase = import.meta.env.VITE_API_BASE_URL?.trim() || "/api";
const API_BASE = configuredBase.replace(/\/$/, "");
const requestTimeoutMs = 30 * 60 * 1000;
const jobStates = new Set(["queued", "processing", "completed", "failed", "cancelled"]);

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status?: number,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

function invalidResponse(kind: string): never {
  throw new ApiError(`The backend returned invalid ${kind} data.`);
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function asJob(value: unknown): Job {
  if (!isRecord(value) || typeof value.job_id !== "string" || !jobStates.has(String(value.status))) {
    return invalidResponse("job status");
  }
  if (value.progress !== undefined && (!Number.isFinite(value.progress) || Number(value.progress) < 0 || Number(value.progress) > 100)) return invalidResponse("job status");
  return value as Job;
}

function asTranscription(value: unknown): Transcription {
  if (!isRecord(value) || typeof value.language !== "string" || !Number.isFinite(value.duration) || !Array.isArray(value.segments)) {
    return invalidResponse("transcription");
  }
  const validSegments = value.segments.every((segment) => isRecord(segment)
    && Number.isFinite(segment.start) && Number.isFinite(segment.end) && typeof segment.text === "string"
    && (segment.words === undefined || Array.isArray(segment.words)));
  return validSegments ? value as Transcription : invalidResponse("transcription");
}

function editingJobRequest(inputFilename: string, duration: number, configuration: EditingConfiguration, captions: EditingJobRequest["captions"]): EditingJobRequest {
  return {
    input_clip_filename: inputFilename,
    source_start_seconds: 0,
    duration_seconds: duration,
    fps: 30,
    configuration,
    captions,
  };
}

function asTranscriptionJob(value: unknown): TranscriptionJob {
  const statuses = new Set(["queued", "running", "completed", "failed", "cancelled"]);
  if (!isRecord(value) || typeof value.job_id !== "string" || !statuses.has(String(value.status))
    || typeof value.created_at !== "string"
    || (value.started_at !== null && typeof value.started_at !== "string")
    || (value.completed_at !== null && typeof value.completed_at !== "string")
    || (value.stage !== undefined && typeof value.stage !== "string")
    || (value.error !== undefined && typeof value.error !== "string")) return invalidResponse("transcription job");
  return value as TranscriptionJob;
}

function asHighlights(value: unknown): HighlightResult {
  if (!isRecord(value) || !Number.isInteger(value.candidate_count) || !Number.isFinite(value.source_duration)
    || !Array.isArray(value.candidates) || !isRecord(value.scoring)
    || typeof value.scoring.algorithm !== "string" || !Array.isArray(value.scoring.unavailable_components)) {
    return invalidResponse("highlight analysis");
  }
  const validCandidates = value.candidates.every((candidate) => isRecord(candidate)
    && typeof candidate.id === "string" && Number.isInteger(candidate.rank)
    && Number.isFinite(candidate.start) && Number.isFinite(candidate.end)
    && Number.isFinite(candidate.duration) && Number.isFinite(candidate.score)
    && isRecord(candidate.score_components) && Object.values(candidate.score_components).every((score) => Number.isFinite(score)) && Array.isArray(candidate.reasons)
    && candidate.reasons.every((reason) => typeof reason === "string")
    && typeof candidate.transcript_excerpt === "string");
  return validCandidates ? value as HighlightResult : invalidResponse("highlight analysis");
}

function asClipList(value: unknown): ClipList {
  if (!isRecord(value) || !Array.isArray(value.clips) || !Number.isInteger(value.total)
    || !Number.isInteger(value.limit) || !Number.isInteger(value.offset)) {
    return invalidResponse("clip list");
  }
  const validClips = value.clips.every((clip) => isRecord(clip)
    && typeof clip.filename === "string" && !/[\\/]/.test(clip.filename)
    && Number.isFinite(clip.size_bytes) && typeof clip.created_at === "string"
    && typeof clip.media_type === "string");
  return validClips ? value as ClipList : invalidResponse("clip list");
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(`${API_BASE}${path}`, {
      ...init,
      signal: init?.signal ?? AbortSignal.timeout(requestTimeoutMs),
    });
  } catch (error) {
    if (error instanceof DOMException && error.name === "TimeoutError") {
      throw new ApiError("The request took too long. Check the backend and try again.");
    }
    throw new ApiError("Cannot reach the local backend. Make sure ClipForge API is running.");
  }

  if (!response.ok) {
    let message = `Request failed (${response.status}).`;
    try {
      const body: unknown = await response.json();
      if (typeof body === "object" && body !== null && "detail" in body) {
        const payload = body as { detail?: unknown; fields?: unknown };
        if (typeof payload.detail === "string") message = payload.detail;
        if (Array.isArray(payload.fields)) {
          const fields = payload.fields.flatMap((item) => isRecord(item) && typeof item.field === "string" && typeof item.reason === "string"
            ? [`${item.field} (${item.reason.replaceAll("_", " ")})`]
            : []);
          if (fields.length) message = `${message} Fields: ${fields.join(", ")}.`;
        }
      }
    } catch {
      // Some HTTP failures have no JSON body.
    }
    throw new ApiError(message, response.status);
  }

  if (response.status === 204) return undefined as T;
  try {
    return (await response.json()) as T;
  } catch {
    throw new ApiError("The backend returned an unreadable response.", response.status);
  }
}

export const api = {
  async inspectYouTubeSource(url: string): Promise<YouTubeSourceIntake> {
    const value: unknown = await request("/youtube/source", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ url }) });
    if (!isRecord(value) || !["metadata_retrieved", "metadata_unavailable", "unavailable"].includes(String(value.status))
      || value.acquisition_status !== "unsupported_source" || typeof value.video_id !== "string" || typeof value.canonical_url !== "string" || typeof value.message !== "string") return invalidResponse("YouTube source intake");
    return value as YouTubeSourceIntake;
  },

  youtubeAccount(): Promise<YouTubeAccount> {
    return request<unknown>("/youtube/account").then((value) => {
      if (!isRecord(value) || typeof value.configured !== "boolean" || typeof value.connected !== "boolean") return invalidResponse("YouTube account status");
      return value as YouTubeAccount;
    });
  },

  youtubeConnectUrl(): string {
    return `${API_BASE}/youtube/connect`;
  },

  disconnectYouTube(): Promise<void> {
    return request("/youtube/account", { method: "DELETE" });
  },

  startYouTubeUpload(filename: string, details: YouTubeUploadDetails): Promise<Job> {
    return request<unknown>("/youtube/uploads", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ output_filename: filename, ...details }),
    }).then(asJob);
  },

  cancelYouTubeUpload(jobId: string): Promise<{ job_id: string; status: string }> {
    return request<{ job_id: string; status: string }>(`/youtube/uploads/${encodeURIComponent(jobId)}/cancel`, { method: "POST" });
  },

  async direct(transcription: Transcription, start: number, end: number, candidate?: { rank: number; score: number; reasons: string[] }, signal?: AbortSignal): Promise<EditingDecision> {
    const value: unknown = await request("/editing/direct", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ transcription, clip_start: start, clip_end: end, highlight_metadata: candidate ? { rank: candidate.rank, score: candidate.score, reasons: candidate.reasons } : undefined }), signal });
    if (!isRecord(value) || !isRecord(value.selection) || !isRecord(value.configuration) || !Number.isFinite(value.selection.confidence) || typeof value.selection.family_id !== "string" || typeof value.selection.variant_id !== "string" || !Array.isArray(value.selection.reasons)) return invalidResponse("editing decision");
    return value as EditingDecision;
  },

  async listStyles(signal?: AbortSignal): Promise<RegisteredStyleFamily[]> {
    const value: unknown = await request("/editing/styles", { signal });
    if (!isRecord(value) || !Array.isArray(value.families) || !value.families.every((family) => isRecord(family) && typeof family.id === "string" && Array.isArray(family.variants) && family.variants.every((variant) => isRecord(variant) && typeof variant.id === "string" && isRecord(variant.configuration)))) return invalidResponse("registered style list");
    return value.families as RegisteredStyleFamily[];
  },

  async inspectEditingPlan(inputFilename: string, duration: number, configuration: EditingConfiguration, captions: Array<{ text: string; start: number; end: number; words: Array<{ text: string; start: number; end: number }> }>, signal?: AbortSignal): Promise<EditingPlan> {
    const value: unknown = await request("/editing/plan", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(editingJobRequest(inputFilename, duration, configuration, captions)), signal });
    if (!isRecord(value) || !isRecord(value.broll) || !Array.isArray(value.broll.placements) || !Array.isArray(value.broll.motion_graphics) || !isRecord(value.sound_design) || !Array.isArray(value.sound_design.layers)) return invalidResponse("editing plan");
    return value as EditingPlan;
  },

  async renderEditing(inputFilename: string, duration: number, configuration: EditingConfiguration, captions: Array<{ text: string; start: number; end: number; words: Array<{ text: string; start: number; end: number }> }>): Promise<Job> {
    const value = await request<unknown>("/jobs/editing", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(editingJobRequest(inputFilename, duration, configuration, captions)) });
    return asJob(value);
  },

  async listAssets(category?: Asset["category"]): Promise<Asset[]> {
    const value: unknown = await request(`/library/assets?limit=200${category ? `&category=${encodeURIComponent(category)}` : ""}`);
    if (!isRecord(value) || !Array.isArray(value.assets) || !value.assets.every((asset) => isRecord(asset) && typeof asset.asset_id === "string" && typeof asset.category === "string" && typeof asset.rights_status === "string" && typeof asset.approved_for_use === "boolean")) return invalidResponse("asset list");
    return value.assets as Asset[];
  },

  scanAssets(category?: Asset["category"]): Promise<{ indexed: number; updated: number; rejected: number; limit: number }> {
    return request<{ indexed: number; updated: number; rejected: number; limit: number }>("/library/scan", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(category ? { category } : {}) });
  },

  updateAsset(assetId: string, metadata: Pick<Asset, "tags" | "description" | "provenance" | "rights_status" | "license_name" | "restrictions" | "approved_for_use">): Promise<Asset> {
    return request<Asset>("/library/metadata", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ asset_id: assetId, metadata }) });
  },
  uploadMedia(file: File): Promise<UploadedMedia> {
    return request<unknown>("/media", {
      method: "POST",
      headers: {
        "Content-Type": "application/octet-stream",
        "X-Filename": encodeURIComponent(file.name),
      },
      body: file,
    }).then((value) => {
      if (!isRecord(value) || typeof value.input_path !== "string" || !value.input_path || /[\\/]/.test(value.input_path)
        || !Number.isFinite(value.size_bytes) || Number(value.size_bytes) < 0) return invalidResponse("media upload");
      return value as UploadedMedia;
    });
  },

  async listManagedSources(): Promise<ManagedSource[]> {
    const value: unknown = await request("/media/sources");
    if (!isRecord(value) || !Array.isArray(value.sources) || !value.sources.every((source) => isRecord(source) && typeof source.filename === "string" && typeof source.title === "string" && typeof source.size_bytes === "number" && typeof source.imported_at === "string")) return invalidResponse("managed sources");
    return value.sources as ManagedSource[];
  },

  async getSourceInfo(filename: string): Promise<SourceTechnicalInfo> {
    const value: unknown = await request(`/media/${encodeURIComponent(filename)}/info`);
    if (!isRecord(value) || value.quality_source !== "original_managed_media"
      || !["width", "height", "bitrate", "duration_seconds"].every((key) => value[key] === null || Number.isFinite(value[key]))
      || !["video_codec", "audio_codec"].every((key) => value[key] === null || typeof value[key] === "string")) return invalidResponse("source media properties");
    return value as SourceTechnicalInfo;
  },

  async downloadMediaUrl(url: string): Promise<ManagedSource> {
    const value: unknown = await request("/media/import-url", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ url }) });
    if (!isRecord(value) || typeof value.filename !== "string" || typeof value.title !== "string" || typeof value.size_bytes !== "number" || typeof value.imported_at !== "string" || value.source_type !== "direct_download") return invalidResponse("downloaded source media");
    return value as ManagedSource;
  },

  async acquireYouTubeSource(url: string, confirmRights: boolean): Promise<ManagedSource> {
    const value: unknown = await request("/youtube/acquire", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ url, confirm_rights: confirmRights }) });
    if (!isRecord(value) || typeof value.filename !== "string" || typeof value.title !== "string" || typeof value.size_bytes !== "number" || typeof value.imported_at !== "string" || value.source_type !== "youtube_download") return invalidResponse("YouTube source media");
    return value as ManagedSource;
  },

  startTranscription(inputPath: string): Promise<TranscriptionJob> {
    return request<unknown>("/video/transcribe", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ input_path: inputPath }),
    }).then(asTranscriptionJob);
  },

  getTranscriptionJob(jobId: string): Promise<TranscriptionJob> {
    return request<unknown>(`/video/transcribe/${encodeURIComponent(jobId)}`).then(asTranscriptionJob);
  },

  getTranscriptionResult(jobId: string): Promise<Transcription> {
    return request<unknown>(`/video/transcribe/${encodeURIComponent(jobId)}/result`).then(asTranscription);
  },

  cancelTranscription(jobId: string): Promise<{ job_id: string; status: string }> {
    return request<{ job_id: string; status: string }>(`/video/transcribe/${encodeURIComponent(jobId)}/cancel`, { method: "POST" });
  },

  analyzeHighlights(transcription: Transcription): Promise<HighlightResult> {
    return request<unknown>("/video/highlights", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ duration: transcription.duration, segments: transcription.segments }),
    }).then(asHighlights);
  },

  render(inputPath: string, candidate: { start: number; end: number }, transcription: Transcription, settings: SubtitleSettings): Promise<Job> {
    return request<unknown>("/jobs/renders", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        input_path: inputPath,
        clip_start: candidate.start,
        clip_end: candidate.end,
        transcription,
        ...settings,
      }),
    }).then(asJob);
  },

  quickClip(inputPath: string, start: number, duration: number): Promise<Job> {
    return request<unknown>("/jobs/clips", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ input_path: inputPath, start, duration, vertical: true }),
    }).then(asJob);
  },

  getJob(jobId: string): Promise<Job> {
    return request<unknown>(`/jobs/${encodeURIComponent(jobId)}`).then(asJob);
  },

  cancelJob(jobId: string): Promise<{ job_id: string; status: string }> {
    return request<{ job_id: string; status: string }>(`/jobs/${encodeURIComponent(jobId)}/cancel`, { method: "POST" });
  },

  listClips(limit = 100, offset = 0): Promise<ClipList> {
    return request<unknown>(`/clips?limit=${limit}&offset=${offset}`).then(asClipList);
  },

  deleteClip(filename: string): Promise<void> {
    return request(`/clips/${encodeURIComponent(filename)}`, { method: "DELETE" });
  },

  previewUrl(filename: string): string {
    return `${API_BASE}/clips/${encodeURIComponent(filename)}/preview`;
  },

  sourcePreviewUrl(filename: string): string {
    return `${API_BASE}/media/${encodeURIComponent(filename)}/preview`;
  },

  downloadUrl(filename: string): string {
    return `${API_BASE}/clips/${encodeURIComponent(filename)}/download`;
  },
};

export function isSupportedVideo(file: File): boolean {
  return /\.(mp4|mov|mkv|webm|avi|m4v)$/i.test(file.name);
}

export function formatApiError(error: unknown): string {
  return error instanceof Error ? error.message : "Something went wrong. Please try again.";
}
