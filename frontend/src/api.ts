import type {
  ClipList,
  HighlightResult,
  Job,
  SubtitleSettings,
  Transcription,
  UploadedMedia,
} from "./types";

const configuredBase = import.meta.env.VITE_API_BASE_URL?.trim() || "/api";
const API_BASE = configuredBase.replace(/\/$/, "");
const requestTimeoutMs = 30 * 60 * 1000;
const jobStates = new Set(["queued", "processing", "completed", "failed"]);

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
        const detail = (body as { detail?: unknown }).detail;
        message = typeof detail === "string" ? detail : message;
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

  transcribe(inputPath: string): Promise<Transcription> {
    return request<unknown>("/video/transcribe", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ input_path: inputPath }),
    }).then(asTranscription);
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

  listClips(limit = 100, offset = 0): Promise<ClipList> {
    return request<unknown>(`/clips?limit=${limit}&offset=${offset}`).then(asClipList);
  },

  deleteClip(filename: string): Promise<void> {
    return request(`/clips/${encodeURIComponent(filename)}`, { method: "DELETE" });
  },

  previewUrl(filename: string): string {
    return `${API_BASE}/clips/${encodeURIComponent(filename)}/preview`;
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
