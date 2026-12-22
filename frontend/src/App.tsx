import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent, type ReactNode } from "react";
import { api, formatApiError, isSupportedVideo, ApiError } from "./api";
import type { Clip, HighlightCandidate, HighlightResult, Job, JobStatus, ManagedSource, SourceTechnicalInfo, SubtitleSettings, Transcription, TranscriptionJob, UploadedMedia, YouTubeAccount, YouTubeUploadDetails } from "./types";
import { AssetLibrary, EditingStudio } from "./EditingStudio";

const JOB_STORAGE_KEY = "clipforge.jobs.v1";
const TRANSCRIPTION_POLL_INITIAL_MS = 2500;
const TRANSCRIPTION_POLL_MAX_MS = 15000;
const TRANSCRIPTION_POLL_MAX_DURATION_MS = 6 * 60 * 60 * 1000;
const TRANSCRIPTION_MAX_POLL_ERRORS = 5;
const TEMPLATE_DEFAULTS = {
  template_id: "clean" as const,
  font_size: 48,
  margin_vertical: 110,
  margin_horizontal: 48,
  text_color: "#FFFFFF",
  highlight_color: "#00D7FF",
  outline_width: 3,
  background: false,
  background_color: "#101010",
  background_opacity: 65,
  alignment: 2 as const,
};

function readSavedJobs(): Job[] {
  try {
    const value: unknown = JSON.parse(sessionStorage.getItem(JOB_STORAGE_KEY) ?? "[]");
    return Array.isArray(value) ? value.filter((job): job is Job => typeof job?.job_id === "string") : [];
  } catch {
    return [];
  }
}

export function formatTime(seconds: number): string {
  const safe = Math.max(0, Math.floor(seconds));
  const hours = Math.floor(safe / 3600);
  const minutes = Math.floor((safe % 3600) / 60);
  const remainder = safe % 60;
  return hours > 0
    ? `${hours}:${String(minutes).padStart(2, "0")}:${String(remainder).padStart(2, "0")}`
    : `${minutes}:${String(remainder).padStart(2, "0")}`;
}

function waitForNextTranscriptionPoll(milliseconds: number): Promise<void> {
  return new Promise((resolve) => window.setTimeout(resolve, milliseconds));
}

export function normalizeYouTubeUrl(value: string): string | null {
  if (!value || value.length > 2048 || value.trim() !== value) return null;
  try {
    const url = new URL(value);
    if (url.protocol !== "https:" || url.username || url.password || url.port || url.hash) return null;
    const host = url.hostname.toLowerCase().replace(/\.$/, "");
    let id: string | undefined;
    const segments = url.pathname.split("/").filter(Boolean);
    if (["youtube.com", "www.youtube.com", "m.youtube.com"].includes(host)) {
      if (segments.length === 1 && segments[0] === "watch") {
        const ids = url.searchParams.getAll("v");
        if (ids.length === 1) id = ids[0];
      } else if (segments.length === 2 && ["shorts", "embed", "live"].includes(segments[0]!)) id = segments[1];
    } else if (["youtu.be", "www.youtu.be"].includes(host) && segments.length === 1) id = segments[0];
    return id && /^[A-Za-z0-9_-]{11}$/.test(id) ? `https://www.youtube.com/watch?v=${id}` : null;
  } catch {
    return null;
  }
}

export function StatusBadge({ status }: { status: JobStatus }) {
  const labels: Record<JobStatus, string> = {
    queued: "Queued",
    processing: "In progress",
    completed: "Ready",
    failed: "Failed",
    cancelled: "Cancelled",
  };
  return <span className={`status-badge status-${status}`}><i aria-hidden="true" />{labels[status]}</span>;
}

export function HighlightCard({ candidate, selected, onSelect }: {
  candidate: HighlightCandidate;
  selected: boolean;
  onSelect: () => void;
}) {
  return (
    <button className={`highlight-card${selected ? " selected" : ""}`} onClick={onSelect} aria-pressed={selected}>
      <span className="candidate-topline"><span className="candidate-rank">#{String(candidate.rank).padStart(2, "0")}</span><span className="score-pill">{candidate.score.toFixed(1)} <small>/ 100</small></span></span>
      <span className="candidate-time">{formatTime(candidate.start)} <span>→</span> {formatTime(candidate.end)} <small>{Math.round(candidate.duration)} sec</small></span>
      <span className="candidate-excerpt">“{candidate.transcript_excerpt || "No transcript excerpt available."}”</span>
      <span className="reason-list">{candidate.reasons.map((reason) => <span key={reason}>{reason}</span>)}</span>
      <span className="component-list">{Object.entries(candidate.score_components).map(([key, value]) => <span key={key}><small>{key.replaceAll("_", " ")}</small><b>{Math.round(value * 100)}</b></span>)}</span>
      <span className="candidate-select">{selected ? "Selected for render" : "Select this moment"}<span aria-hidden="true">↗</span></span>
    </button>
  );
}

function formatBytes(bytes: number): string {
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function Icon({ name }: { name: "grid" | "film" | "wave" | "spark" | "folder" | "sun" | "moon" | "upload" | "play" | "download" | "refresh" | "check" | "clock" }) {
  const paths: Record<typeof name, ReactNode> = {
    grid: <><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></>,
    film: <><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M7 4v16M17 4v16M3 9h4m-4 6h4m10-6h4m-4 6h4"/></>,
    wave: <path d="M3 12h2l2-7 4 14 4-14 3 14 2-7h2"/>,
    spark: <><path d="m12 3 1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8L12 3Z"/><path d="m19 15 .9 2.1L22 18l-2.1.9L19 21l-.9-2.1L16 18l2.1-.9L19 15Z"/></>,
    folder: <path d="M3 7a2 2 0 0 1 2-2h5l2 2h7a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7Z"/>,
    sun: <><circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M4.9 4.9l1.4 1.4m11.4 11.4 1.4 1.4M2 12h2m16 0h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></>,
    moon: <path d="M20.8 13A8.7 8.7 0 0 1 11 3.2 8.9 8.9 0 1 0 20.8 13Z"/>,
    upload: <><path d="M12 16V4m-5 5 5-5 5 5"/><path d="M4 16v4h16v-4"/></>,
    play: <path d="m8 5 12 7-12 7V5Z"/>,
    download: <><path d="M12 3v12m-5-5 5 5 5-5"/><path d="M4 17v4h16v-4"/></>,
    refresh: <><path d="M20 7v5h-5M4 17v-5h5"/><path d="M5.6 9a7 7 0 0 1 11.7-2L20 12M4 12l2.7 5a7 7 0 0 0 11.7-2"/></>,
    check: <path d="m5 12 4 4L19 6"/>,
    clock: <><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></>,
  };
  return <svg className="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">{paths[name]}</svg>;
}

export default function App() {
  const [media, setMedia] = useState<UploadedMedia | null>(null);
  const [managedSources, setManagedSources] = useState<ManagedSource[]>([]);
  const [sourceInfo, setSourceInfo] = useState<SourceTechnicalInfo | null>(null);
  const [selectedFileName, setSelectedFileName] = useState("");
  const [uploadState, setUploadState] = useState<"idle" | "uploading">("idle");
  const [uploadError, setUploadError] = useState("");
  const [transcription, setTranscription] = useState<Transcription | null>(null);
  const [transcribing, setTranscribing] = useState(false);
  const transcriptionInFlightRef = useRef(false);
  const sourceGenerationRef = useRef(0);
  const [transcriptionJobId, setTranscriptionJobId] = useState<string | null>(null);
  const [transcriptionJobStatus, setTranscriptionJobStatus] = useState<TranscriptionJob["status"] | null>(null);
  const [transcriptionJobStage, setTranscriptionJobStage] = useState("");
  const [transcriptError, setTranscriptError] = useState("");
  const [highlights, setHighlights] = useState<HighlightResult | null>(null);
  const [analyzing, setAnalyzing] = useState(false);
  const [highlightError, setHighlightError] = useState("");
  const [selectedCandidate, setSelectedCandidate] = useState<HighlightCandidate | null>(null);
  const [clips, setClips] = useState<Clip[]>([]);
  const [clipsTotal, setClipsTotal] = useState(0);
  const [clipsError, setClipsError] = useState("");
  const [loadingMoreClips, setLoadingMoreClips] = useState(false);
  const [jobs, setJobs] = useState<Job[]>(readSavedJobs);
  const [jobErrors, setJobErrors] = useState<Record<string, string>>({});
  const [quickStart, setQuickStart] = useState("0");
  const [quickDuration, setQuickDuration] = useState("30");
  const [rendering, setRendering] = useState(false);
  const [subtitles, setSubtitles] = useState<SubtitleSettings>(TEMPLATE_DEFAULTS);
  const [theme, setTheme] = useState<"light" | "dark">(() => {
    try { return localStorage.getItem("clipforge.theme") === "dark" ? "dark" : "light"; } catch { return "light"; }
  });
  const [dragging, setDragging] = useState(false);
  const [previewErrors, setPreviewErrors] = useState<Record<string, boolean>>({});
  const [notice, setNotice] = useState("");
  const [youtubeUrl, setYoutubeUrl] = useState("");
  const [mediaUrl, setMediaUrl] = useState("");
  const [mediaUrlState, setMediaUrlState] = useState<"idle" | "downloading">("idle");
  const [mediaUrlError, setMediaUrlError] = useState("");
  const [youtubeSourceState, setYoutubeSourceState] = useState<"idle" | "validating" | "downloading" | "failed">("idle");
  const [youtubeSource, setYoutubeSource] = useState<ManagedSource | null>(null);
  const [confirmYouTubeRights, setConfirmYouTubeRights] = useState(false);
  const [youtubeSourceError, setYoutubeSourceError] = useState("");
  const [youtubeAccount, setYoutubeAccount] = useState<YouTubeAccount | null>(null);
  const [youtubeAccountError, setYoutubeAccountError] = useState("");
  const [youtubeAccountLoading, setYoutubeAccountLoading] = useState(false);

  const refreshYouTubeAccount = useCallback(async () => {
    setYoutubeAccountLoading(true);
    try {
      setYoutubeAccount(await api.youtubeAccount());
      setYoutubeAccountError("");
    } catch (error) {
      setYoutubeAccountError(formatApiError(error));
    } finally {
      setYoutubeAccountLoading(false);
    }
  }, []);

  const refreshClips = useCallback(async () => {
    try {
      const result = await api.listClips();
      setClips(result.clips);
      setClipsTotal(result.total);
      setClipsError("");
    } catch (error) {
      setClipsError(formatApiError(error));
    }
  }, []);

  const refreshManagedSources = useCallback(async () => {
    try { setManagedSources(await api.listManagedSources()); } catch { /* source catalog is shown after successful imports */ }
  }, []);

  const beginSourceSession = () => {
    sourceGenerationRef.current += 1;
    setMedia(null);
    setTranscription(null);
    setTranscribing(false);
    setTranscriptionJobId(null);
    setTranscriptionJobStatus(null);
    setTranscriptionJobStage("");
    setTranscriptError("");
    setHighlights(null);
    setSelectedCandidate(null);
    setHighlightError("");
    return sourceGenerationRef.current;
  };

  const loadMoreClips = async () => {
    setLoadingMoreClips(true);
    try {
      const result = await api.listClips(100, clips.length);
      setClips((current) => [...current, ...result.clips]);
      setClipsTotal(result.total);
      setClipsError("");
    } catch (error) {
      setClipsError(formatApiError(error));
    } finally {
      setLoadingMoreClips(false);
    }
  };

  useEffect(() => { void refreshClips(); }, [refreshClips]);
  useEffect(() => { void refreshManagedSources(); }, [refreshManagedSources]);
  useEffect(() => { void refreshYouTubeAccount(); }, [refreshYouTubeAccount]);
  useEffect(() => {
    let current = true;
    setSourceInfo(null);
    if (media?.input_path) {
      void api.getSourceInfo(media.input_path).then((result) => {
        if (current) setSourceInfo(result);
      }).catch(() => {
        if (current) setSourceInfo(null);
      });
    }
    return () => { current = false; };
  }, [media?.input_path]);
  useEffect(() => {
    try { sessionStorage.setItem(JOB_STORAGE_KEY, JSON.stringify(jobs)); } catch { /* storage can be disabled */ }
  }, [jobs]);
  useEffect(() => {
    try { localStorage.setItem("clipforge.theme", theme); } catch { /* storage can be disabled */ }
    document.documentElement.dataset.theme = theme;
  }, [theme]);

  const activeJobIds = useMemo(() => jobs.filter((job) => job.status === "queued" || job.status === "processing").map((job) => job.job_id), [jobs]);
  useEffect(() => {
    if (!activeJobIds.length) return;
    let stopped = false;
    const activeIds = new Set(activeJobIds);
    const poll = async () => {
      const results = await Promise.all(jobs.filter((job) => activeIds.has(job.job_id)).map(async (job) => {
        try {
          const latest = await api.getJob(job.job_id);
          return { job: latest, error: "" };
        } catch (error) {
          const unavailable = error instanceof ApiError && error.status === 404;
          return {
            job: unavailable ? { ...job, status: "failed" as const, error: "Job history is unavailable; the backend may have restarted." } : job,
            error: unavailable ? "This job is no longer available (the backend may have restarted)." : formatApiError(error),
          };
        }
      }));
      if (stopped) return;
      setJobs((current) => current.map((job) => results.find((result) => result.job.job_id === job.job_id)?.job ?? job));
      setJobErrors(Object.fromEntries(results.filter((result) => result.error).map((result) => [result.job.job_id, result.error])));
      if (results.some((result) => result.job.status === "completed")) void refreshClips();
    };
    void poll();
    const timer = window.setInterval(() => { void poll(); }, 2500);
    return () => { stopped = true; window.clearInterval(timer); };
  }, [activeJobIds.join(","), refreshClips]);

  const importFile = async (file: File) => {
    const generation = beginSourceSession();
    setUploadError("");
    setNotice("");
    setSelectedFileName(file.name);
    if (!isSupportedVideo(file)) {
      setUploadError("Choose a video in MP4, MOV, MKV, WebM, AVI, or M4V format.");
      return;
    }
    if (file.size === 0) {
      setUploadError("This file is empty. Choose a video with content.");
      return;
    }
    setUploadState("uploading");
    try {
      const uploaded = await api.uploadMedia(file);
      if (generation !== sourceGenerationRef.current) return;
      setMedia(uploaded);
      await refreshManagedSources();
      setNotice("Video imported and validated. It is stored in your local media workspace.");
    } catch (error) {
      setUploadError(formatApiError(error));
    } finally {
      setUploadState("idle");
    }
  };

  const inspectYouTubeUrl = async () => {
    setYoutubeSourceError("");
    setYoutubeSource(null);
    setYoutubeSourceState("validating");
    const normalized = normalizeYouTubeUrl(youtubeUrl);
    if (!normalized) {
      setYoutubeSourceState("failed");
      setYoutubeSourceError("Enter a supported secure YouTube video URL.");
      return;
    }
    setYoutubeUrl(normalized);
    if (!confirmYouTubeRights) {
      setYoutubeSourceState("failed");
      setYoutubeSourceError("Confirm that you own this video or have permission to download and process it.");
      return;
    }
    const generation = beginSourceSession();
    setYoutubeSourceState("downloading");
    try {
      const result = await api.acquireYouTubeSource(normalized, true);
      if (generation !== sourceGenerationRef.current) return;
      setYoutubeSource(result);
      setYoutubeSourceState("idle");
      setMedia({ input_path: result.filename, size_bytes: result.size_bytes });
      setSelectedFileName(result.title);
      setNotice("YouTube video downloaded, validated, and added to managed source media.");
      await refreshManagedSources();
    } catch (error) {
      setYoutubeSourceState("failed");
      setYoutubeSourceError(formatApiError(error));
    }
  };

  const downloadMediaUrl = async () => {
    setMediaUrlError("");
    setNotice("");
    const generation = beginSourceSession();
    setMediaUrlState("downloading");
    try {
      const source = await api.downloadMediaUrl(mediaUrl.trim());
      if (generation !== sourceGenerationRef.current) return;
      setMedia({ input_path: source.filename, size_bytes: source.size_bytes });
      setSelectedFileName(source.title);
      setNotice("Video downloaded, validated, and added to managed source media.");
      await refreshManagedSources();
    } catch (error) {
      setMediaUrlError(formatApiError(error));
    } finally {
      setMediaUrlState("idle");
    }
  };

  const waitForTranscription = async (jobId: string, generation: number): Promise<Transcription> => {
    const pollStartedAt = Date.now();
    let pollDelay = TRANSCRIPTION_POLL_INITIAL_MS;
    let consecutiveErrors = 0;
    while (Date.now() - pollStartedAt < TRANSCRIPTION_POLL_MAX_DURATION_MS) {
      let job: TranscriptionJob;
      try {
        job = await api.getTranscriptionJob(jobId);
        consecutiveErrors = 0;
      } catch (error) {
        consecutiveErrors += 1;
        if (consecutiveErrors >= TRANSCRIPTION_MAX_POLL_ERRORS) {
          throw new Error(`Could not check transcription status after ${consecutiveErrors} attempts. ${formatApiError(error)}`);
        }
        await waitForNextTranscriptionPoll(pollDelay);
        pollDelay = Math.min(TRANSCRIPTION_POLL_MAX_MS, pollDelay * 2);
        continue;
      }

      if (generation === sourceGenerationRef.current) {
        setTranscriptionJobStatus(job.status);
        setTranscriptionJobStage(job.stage ?? "");
      }
      if (job.status === "failed") throw new Error(job.error || "Transcription failed.");
      if (job.status === "cancelled") throw new Error("Transcription was cancelled.");
      if (job.status === "completed") return api.getTranscriptionResult(jobId);

      await waitForNextTranscriptionPoll(pollDelay);
      pollDelay = Math.min(TRANSCRIPTION_POLL_MAX_MS, pollDelay * 1.5);
    }
    throw new Error("Status checks paused after six hours. The backend job may still be running; resume status checks to reconnect.");
  };

  const runTranscription = async () => {
    if (!media || transcriptionInFlightRef.current) return;
    if (transcriptionJobId && (transcriptionJobStatus === "queued" || transcriptionJobStatus === "running")) return;
    const generation = sourceGenerationRef.current;
    const sourcePath = media.input_path;
    transcriptionInFlightRef.current = true;
    setTranscribing(true);
    setTranscriptError("");
    setHighlights(null);
    setSelectedCandidate(null);
    try {
      const job = await api.startTranscription(sourcePath);
      if (generation !== sourceGenerationRef.current) return;
      setTranscriptionJobId(job.job_id);
      setTranscriptionJobStatus(job.status);
      setTranscriptionJobStage(job.stage ?? "");
      const result = await waitForTranscription(job.job_id, generation);
      if (generation !== sourceGenerationRef.current) return;
      setTranscription(result);
      setNotice("Transcription is ready for review.");
    } catch (error) {
      setTranscriptError(formatApiError(error));
    } finally {
      transcriptionInFlightRef.current = false;
      setTranscribing(false);
    }
  };

  const resumeTranscription = async () => {
    if (!transcriptionJobId || transcriptionInFlightRef.current) return;
    const generation = sourceGenerationRef.current;
    transcriptionInFlightRef.current = true;
    setTranscribing(true);
    setTranscriptError("");
    try {
      const result = transcriptionJobStatus === "completed"
        ? await api.getTranscriptionResult(transcriptionJobId)
        : await waitForTranscription(transcriptionJobId, generation);
      if (generation !== sourceGenerationRef.current) return;
      setTranscription(result);
      setNotice("Transcription is ready for review.");
    } catch (error) {
      setTranscriptError(formatApiError(error));
    } finally {
      transcriptionInFlightRef.current = false;
      setTranscribing(false);
    }
  };

  const runHighlights = async () => {
    if (!transcription) return;
    setAnalyzing(true);
    setHighlightError("");
    try {
      const result = await api.analyzeHighlights(transcription);
      setHighlights(result);
      setSelectedCandidate(result.candidates[0] ?? null);
      setNotice(result.candidate_count ? "Candidate moments are ready to review." : "No highlight candidates were found for this transcript.");
    } catch (error) {
      setHighlightError(formatApiError(error));
    } finally {
      setAnalyzing(false);
    }
  };

  const addJob = (job: Job) => setJobs((current) => [job, ...current.filter((item) => item.job_id !== job.job_id)].slice(0, 12));

  const submitQuickClip = async () => {
    if (!media) return;
    const start = Number(quickStart);
    const duration = Number(quickDuration);
    if (!Number.isFinite(start) || !Number.isFinite(duration) || start < 0 || duration <= 0 || duration > 90) {
      setNotice("Enter a start time of 0 or more and a duration between 1 and 90 seconds.");
      return;
    }
    if (transcription && start + duration > transcription.duration) {
      setNotice(`This clip ends beyond the source duration (${formatTime(transcription.duration)}).`);
      return;
    }
    setRendering(true);
    setNotice("");
    try {
      const job = await api.quickClip(media.input_path, start, duration);
      addJob(job);
      setNotice("Clip job queued. Status will update here while it runs.");
    } catch (error) {
      setNotice(formatApiError(error));
    } finally {
      setRendering(false);
    }
  };

  const submitRender = async () => {
    if (!media || !transcription || !selectedCandidate) return;
    setRendering(true);
    setNotice("");
    try {
      const job = await api.render(media.input_path, selectedCandidate, transcription, subtitles);
      addJob(job);
      setNotice("Vertical render queued. Its status will update here while it runs.");
    } catch (error) {
      setNotice(formatApiError(error));
    } finally {
      setRendering(false);
    }
  };

  return (
    <div className="app-frame" data-testid="dashboard" data-theme={theme}>
      <aside className="sidebar">
        <a href="#workspace" className="brand" aria-label="ClipForge home"><span className="brand-mark"><span /><span /><span /></span><span>clipforge<small>LOCAL STUDIO</small></span></a>
        <div className="sidebar-label">WORKSPACE</div>
        <nav className="side-nav" aria-label="Main navigation">
          <a className="nav-link active" href="#workspace"><Icon name="grid"/><span>Overview</span><b className="nav-dot"/></a>
          <a className="nav-link" href="#transcript"><Icon name="wave"/><span>Transcript</span></a>
          <a className="nav-link" href="#highlights"><Icon name="spark"/><span>Highlights</span></a>
          <a className="nav-link" href="#clips"><Icon name="film"/><span>Rendered clips</span><em>{clipsTotal}</em></a>
          <a className="nav-link" href="#editing-studio"><Icon name="spark"/><span>Editing Studio</span></a>
          <a className="nav-link" href="#asset-library"><Icon name="folder"/><span>Asset Library</span></a>
        </nav>
        <div className="sidebar-spacer" />
        <div className="local-card"><span className="local-indicator"/><div><b>Running on your machine</b><small>Media stays in your workspace</small></div></div>
        <div className="sidebar-foot"><span>CLIPFORGE AI</span><span>v0.1 · LOCAL</span></div>
      </aside>

      <main className="main-content" id="workspace">
        <header className="topbar"><div className="mobile-brand"><span className="brand-mark"><span/><span/><span/></span>clipforge</div><div className="breadcrumb"><span>Workspace</span><b>/</b><strong>Overview</strong></div><div className="topbar-actions"><span className="connection-pill"><i/>Local API</span><button className="icon-button theme-toggle" onClick={() => setTheme(theme === "dark" ? "light" : "dark")} aria-label={`Switch to ${theme === "dark" ? "light" : "dark"} theme`}><Icon name={theme === "dark" ? "sun" : "moon"}/></button></div></header>

        <section className="page-heading"><div><div className="eyebrow"><span className="eyebrow-line"/> YOUR VIDEO WORKSPACE</div><h1>Make every moment <span>count.</span></h1><p>Bring in a video, review the transcript, and shape the clips worth sharing.</p></div><div className="heading-chip"><span className="chip-icon"><Icon name="wave"/></span><span><b>Local-first</b><small>Private by design</small></span></div></section>

        {notice && <div className="notice-banner" role="status"><Icon name="check"/><span>{notice}</span><button aria-label="Dismiss notice" onClick={() => setNotice("")}>×</button></div>}

        <section className="workflow-strip" aria-label="Workflow steps">
          <a className={`workflow-step ${media ? "done" : "current"}`} href="#import"><span className="step-number">{media ? <Icon name="check"/> : "01"}</span><span><b>Import media</b><small>Choose a source video</small></span></a><span className="step-connector"/>
          <a className={`workflow-step ${transcription ? "done" : media ? "current" : ""}`} href="#transcript"><span className="step-number">{transcription ? <Icon name="check"/> : "02"}</span><span><b>Review transcript</b><small>Transcribe and inspect</small></span></a><span className="step-connector"/>
          <a className={`workflow-step ${highlights ? "done" : transcription ? "current" : ""}`} href="#highlights"><span className="step-number">{highlights ? <Icon name="check"/> : "03"}</span><span><b>Pick highlights</b><small>Review moments</small></span></a><span className="step-connector"/>
          <a className={`workflow-step ${jobs.some((job) => job.status === "completed") ? "done" : ""}`} href="#clips"><span className="step-number">{jobs.some((job) => job.status === "completed") ? <Icon name="check"/> : "04"}</span><span><b>Render & export</b><small>Preview your clips</small></span></a>
        </section>

        <section className="section-block" id="import">
          <div className="section-title"><div><span className="section-kicker">01 — SOURCE</span><h2>Start with a video</h2></div><span className="section-aside">Your file is copied to the configured local media workspace.</span></div>
          <div className={`import-panel${dragging ? " dragging" : ""}${media ? " has-media" : ""}`} onDragOver={(event) => { event.preventDefault(); setDragging(true); }} onDragLeave={() => setDragging(false)} onDrop={(event) => { event.preventDefault(); setDragging(false); const file = event.dataTransfer.files[0]; if (file) void importFile(file); }}>
            <input id="media-picker" aria-label="Choose a video file" className="file-input" type="file" accept="video/mp4,video/quicktime,video/x-matroska,video/webm,video/x-msvideo,video/x-m4v,.mp4,.mov,.mkv,.webm,.avi,.m4v" onChange={(event) => { const file = event.currentTarget.files?.[0]; if (file) void importFile(file); event.currentTarget.value = ""; }}/>
            <div className="import-symbol"><Icon name={media ? "film" : "upload"}/></div>
            <div className="import-copy"><b>{uploadState === "uploading" ? "Uploading and checking your video…" : media ? media.input_path : selectedFileName && uploadError ? selectedFileName : "Drop a video here or browse files"}</b><span>{media ? `${formatBytes(media.size_bytes)} · Ready to transcribe` : "MP4, MOV, MKV, WebM, AVI, M4V · files stay on this machine"}</span></div>
            {uploadState === "uploading" ? <span className="spinner" aria-label="Uploading"/> : <label className="button button-secondary browse-button" htmlFor="media-picker">Browse files</label>}
            {media && <span className="ready-check"><Icon name="check"/></span>}
          </div>
          <div className="youtube-source-panel">
            <div><b>Acquire an authorized YouTube video</b><p>ClipForge attempts an unauthenticated download only when YouTube makes a video file accessible. Login, cookies, DRM, and access restriction bypasses are not used.</p></div>
            <div className="youtube-source-form"><label htmlFor="youtube-source-url">YouTube video URL</label><div><input id="youtube-source-url" type="url" inputMode="url" placeholder="https://www.youtube.com/watch?v=…" value={youtubeUrl} onChange={(event) => setYoutubeUrl(event.target.value)} disabled={youtubeSourceState === "downloading"}/><button className="button button-secondary" type="button" onClick={() => void inspectYouTubeUrl()} disabled={youtubeSourceState === "downloading" || !confirmYouTubeRights}>{youtubeSourceState === "downloading" ? <><span className="spinner small"/> Downloading…</> : "Acquire YouTube video"}</button></div></div>
            <label className="youtube-confirm"><input type="checkbox" checked={confirmYouTubeRights} onChange={(event) => setConfirmYouTubeRights(event.target.checked)}/> I own this video or have permission to download and process it.</label>
            {youtubeSourceError && <p className="inline-error" role="alert">{youtubeSourceError}</p>}
            {youtubeSourceState === "downloading" && <p role="status" className="download-progress">Checking availability, downloading, and validating the video locally…</p>}
            {youtubeSource && <div className="youtube-source-result completed" role="status">
              <div><b>{youtubeSource.title}</b><span>{formatBytes(youtubeSource.size_bytes)} · {youtubeSource.duration_seconds ? formatTime(youtubeSource.duration_seconds) : "duration unknown"}</span></div>
              <p>Downloaded and registered in Managed Source Media. The source is selected and ready for transcription.</p>
            </div>}
            {youtubeSourceState === "validating" && <span className="hint-text" role="status">Validating the supported YouTube URL…</span>}
          </div>
          <div className="youtube-source-panel direct-download-panel">
            <div><b>Download an authorized video file</b><p>Paste a direct HTTPS link to a video file that its source allows you to download.</p></div>
            <div className="youtube-source-form"><label htmlFor="direct-media-url">Direct video file URL</label><div><input id="direct-media-url" type="url" inputMode="url" placeholder="https://example.com/video.mp4" value={mediaUrl} onChange={(event) => setMediaUrl(event.target.value)} disabled={mediaUrlState === "downloading"}/><button className="button button-secondary" type="button" onClick={() => void downloadMediaUrl()} disabled={mediaUrlState === "downloading" || !mediaUrl.trim()}>{mediaUrlState === "downloading" ? <><span className="spinner small"/> Downloading…</> : "Download video"}</button></div></div>
            {mediaUrlState === "downloading" && <p role="status" className="download-progress">Downloading and validating video on this machine…</p>}
            {mediaUrlError && <p className="inline-error" role="alert">{mediaUrlError}</p>}
          </div>
          {managedSources.length > 0 && <div className="managed-source-list" aria-label="Managed source media"><b>Managed source media</b>{managedSources.map((source) => <button type="button" key={source.filename} className={`managed-source-row${media?.input_path === source.filename ? " selected" : ""}`} onClick={() => { beginSourceSession(); setMedia({ input_path: source.filename, size_bytes: source.size_bytes }); setSelectedFileName(source.title); setNotice("Managed source selected and ready to process."); }}><span><strong>{source.title}</strong><small>{source.duration_seconds ? `${formatTime(source.duration_seconds)} · ` : ""}{formatBytes(source.size_bytes)} · imported {new Date(source.imported_at).toLocaleString()}</small></span><span>{media?.input_path === source.filename ? "Selected" : "Use source"}</span></button>)}</div>}
          {uploadError && <p className="inline-error" role="alert">{uploadError}</p>}
          {media && <div className="source-bar"><span className="source-dot"/><span>Source ready</span><code>{media.input_path}</code><span className="source-size">{formatBytes(media.size_bytes)}</span>{sourceInfo && <span className="source-quality" title="Measured from the managed original media">Original source · {sourceInfo.width && sourceInfo.height ? `${sourceInfo.width}×${sourceInfo.height}` : "resolution unavailable"}{sourceInfo.video_codec ? ` · ${sourceInfo.video_codec.toUpperCase()}` : ""}{sourceInfo.audio_codec ? ` / ${sourceInfo.audio_codec.toUpperCase()}` : ""}{sourceInfo.bitrate ? ` · ${(sourceInfo.bitrate / 1_000_000).toFixed(1)} Mbps` : ""}</span>}<button className="text-button" onClick={() => { beginSourceSession(); setSelectedFileName(""); setUploadError(""); setNotice("Choose another video to start a new session."); }}>Change video</button></div>}
          {media && <div className="action-row"><button className="button button-primary" onClick={() => void runTranscription()} disabled={transcribing || (transcriptionJobStatus === "queued" || transcriptionJobStatus === "running")}>{transcribing ? <span className="spinner small"/> : <Icon name="wave"/>}{transcribing ? "Transcription job running…" : transcription ? "Run transcription again" : "Transcribe video"}<span className="button-arrow">→</span></button><span className="action-hint">Whisper runs in the local background. Long videos can take a while; this page can keep checking status.</span></div>}
          {transcriptionJobStatus && <div className={`transcription-job-status transcription-${transcriptionJobStatus}`} role="status">
            <b>{transcriptionJobStatus === "queued" ? "Transcription queued" : transcriptionJobStatus === "running" ? "Transcription running locally" : transcriptionJobStatus === "completed" ? "Transcription completed" : transcriptionJobStatus === "cancelled" ? "Transcription cancelled" : "Transcription failed"}</b>
            {transcriptionJobStatus === "queued" && <span>Waiting for the local media worker.</span>}
            {transcriptionJobStatus === "running" && <span>{transcriptionJobStage === "waiting_for_media" ? "Waiting for the media resource permit." : "Processing audio with Whisper on CPU. No percentage estimate is available."}</span>}
            {transcriptionJobId && !transcribing && (transcriptionJobStatus === "queued" || transcriptionJobStatus === "running" || transcriptionJobStatus === "completed") && <button className="text-button" type="button" onClick={() => void resumeTranscription()}>{transcriptionJobStatus === "completed" ? "Load completed transcript" : "Resume status checks"}</button>}
          </div>}
          {transcriptError && <p className="inline-error" role="alert">{transcriptError}</p>}
        </section>

        <section className="section-block" id="transcript">
          <div className="section-title"><div><span className="section-kicker">02 — TRANSCRIPT</span><h2>Transcript review</h2></div>{transcription && <span className="meta-chip">{transcription.language.toUpperCase()} <i/> {formatTime(transcription.duration)} <i/> {transcription.segments.length} segments</span>}</div>
          {!transcription ? <div className="empty-panel"><span className="empty-icon"><Icon name="wave"/></span><div><b>Your transcript will appear here</b><p>Import a video and start transcription to see timestamped speech segments.</p></div>{transcribing && <span className="spinner"/>}</div> : transcription.segments.length === 0 ? <div className="empty-panel"><span className="empty-icon"><Icon name="wave"/></span><div><b>No speech segments found</b><p>The transcription completed without returning any transcript segments.</p></div></div> : <div className="transcript-panel"><div className="transcript-toolbar"><span><i className="live-dot"/> TRANSCRIPT</span><span>Review the words before selecting moments</span></div><div className="transcript-list">{transcription.segments.map((segment, index) => <div className="transcript-row" key={`${segment.start}-${index}`}><span className="timestamp">{formatTime(segment.start)}</span><p>{segment.text}</p>{segment.words?.length ? <span className="word-count">{segment.words.length} words</span> : null}</div>)}</div></div>}
        </section>

        <section className="section-block" id="highlights">
          <div className="section-title"><div><span className="section-kicker">03 — DISCOVERY</span><h2>Moments worth a closer look</h2></div>{transcription && <button className="button button-secondary compact" onClick={() => void runHighlights()} disabled={analyzing}>{analyzing ? <span className="spinner small"/> : <Icon name="spark"/>}{analyzing ? "Finding moments…" : highlights ? "Analyze again" : "Find highlights"}</button>}</div>
          <div className="heuristic-note"><span className="note-mark">i</span><span>Highlights use explainable transcript and timing signals. Scores help you compare moments; they are heuristic suggestions, not a quality guarantee.</span></div>
          {highlightError && <p className="inline-error" role="alert">{highlightError}</p>}
          {!highlights ? <div className="empty-panel slim"><span className="empty-icon"><Icon name="spark"/></span><div><b>Candidate moments will show here</b><p>Run highlight analysis after transcription. No video is sent to an external service.</p></div></div> : highlights.candidates.length === 0 ? <div className="empty-panel slim"><span className="empty-icon"><Icon name="spark"/></span><div><b>No candidates this time</b><p>Try another transcript with more speech, or review your transcript first.</p></div></div> : <><div className="candidate-heading"><div><b>{highlights.candidate_count} candidate moments</b><span>Ranked with <code>{highlights.scoring.algorithm}</code></span></div><span>Click a moment to select it for rendering</span></div><div className="candidate-grid">{highlights.candidates.map((candidate) => <HighlightCard key={candidate.id} candidate={candidate} selected={selectedCandidate?.id === candidate.id} onSelect={() => setSelectedCandidate(candidate)}/>)}</div>{highlights.scoring.unavailable_components.length > 0 && <p className="hint-text">Some signals are unavailable for this transcript length: {highlights.scoring.unavailable_components.join(", ").replaceAll("_", " ")}.</p>}</>}
        </section>

        <section className="section-block render-block" id="render">
          <div className="section-title"><div><span className="section-kicker">04 — MAKE IT YOURS</span><h2>Render a vertical clip</h2></div><span className="section-aside">9:16 · 720 × 1280 · Local FFmpeg</span></div>
          <div className="render-layout"><div className="render-preview"><div className="phone-frame"><div className="phone-screen"><span className="preview-label">9:16 PREVIEW</span><div className="preview-placeholder"><span className="preview-play"><Icon name="play"/></span><span>{selectedCandidate ? `${formatTime(selectedCandidate.start)} — ${formatTime(selectedCandidate.end)}` : "Select a highlight"}</span></div><div className="subtitle-sample">Your caption<br/><b>appears here.</b></div></div></div><div className="render-caption"><b>{selectedCandidate ? `Moment ${String(selectedCandidate.rank).padStart(2, "0")}` : "Choose a candidate"}</b><span>{selectedCandidate ? `${formatTime(selectedCandidate.start)} to ${formatTime(selectedCandidate.end)} · ${selectedCandidate.score.toFixed(1)} signal score` : "Pick a highlight above to preview its interval."}</span></div></div>
            <div className="render-controls"><div className="control-label">SUBTITLE STYLE</div><div className="template-options">{(["clean", "bold", "highlight"] as const).map((template) => <button key={template} className={`template-option${subtitles.template_id === template ? " selected" : ""}`} onClick={() => setSubtitles((value) => ({ ...value, template_id: template }))} aria-pressed={subtitles.template_id === template}><span className={`template-swatch swatch-${template}`}>Aa</span><span><b>{template === "highlight" ? "Active word" : template[0].toUpperCase() + template.slice(1)}</b><small>{template === "clean" ? "Clean outline" : template === "bold" ? "Strong outline" : "Word timing"}</small></span>{subtitles.template_id === template && <Icon name="check"/>}</button>)}</div>
              <label className="setting-toggle"><span><b>Caption background</b><small>Subtle backing behind subtitle text</small></span><input type="checkbox" checked={subtitles.background} onChange={(event) => setSubtitles((value) => ({ ...value, background: event.target.checked }))}/></label>
              <button className="button button-primary render-button" onClick={() => void submitRender()} disabled={!media || !transcription || !selectedCandidate || rendering}>{rendering ? <span className="spinner small"/> : <Icon name="film"/>}{rendering ? "Submitting render…" : "Render selected moment"}<span className="button-arrow">→</span></button><p className="control-footnote">Processing is queued locally. Only one media-intensive job runs at a time.</p>
            </div></div>
        </section>

        <section className="section-block quick-clip-block">
          <div className="section-title"><div><span className="section-kicker">QUICK CUT</span><h2>Make a clip by time</h2></div><span className="section-aside">No transcript or subtitles required</span></div>
          <div className="quick-clip-form"><label>Start time (seconds)<input type="number" min="0" step="0.1" value={quickStart} onChange={(event) => setQuickStart(event.target.value)} disabled={!media}/></label><label>Duration (1–90 seconds)<input type="number" min="1" max="90" step="1" value={quickDuration} onChange={(event) => setQuickDuration(event.target.value)} disabled={!media}/></label><button className="button button-secondary" onClick={() => void submitQuickClip()} disabled={!media || rendering}><Icon name="film"/> Queue quick clip</button></div>
        </section>

        <section className="section-block" id="jobs">
          <div className="section-title"><div><span className="section-kicker">PROCESSING</span><h2>Recent jobs</h2></div>{activeJobIds.length > 0 && <span className="processing-count"><span className="live-dot"/>{activeJobIds.length} active</span>}</div>
          {jobs.length === 0 ? <div className="empty-panel slim"><span className="empty-icon"><Icon name="clock"/></span><div><b>No render jobs yet</b><p>Queued renders and quick clips will appear here. Job history is kept for this browser session.</p></div></div> : <div className="job-list">{jobs.map((job) => <div className="job-row" key={job.job_id}><span className={`job-icon job-${job.status}`}><Icon name={job.status === "completed" ? "check" : job.status === "failed" || job.status === "cancelled" ? "film" : "clock"}/></span><span className="job-copy"><b>{job.metadata?.kind === "remotion_editing_render" ? `Editing render · ${String(job.metadata.style_family_id ?? "Director style")}` : job.metadata?.template_id ? `Vertical render · ${String(job.metadata.template_id)} style` : "Vertical clip"}</b><small>{job.stage ? `Stage: ${job.stage}` : job.status === "processing" ? "Processing locally" : job.status === "queued" ? "Waiting for the local media worker" : job.status === "completed" ? `Ready · ${job.output_filename ?? "output available in clips"}` : job.status === "cancelled" ? "Render cancelled" : job.error ?? "Job failed"}</small>{job.metadata?.kind === "remotion_editing_render" && typeof job.metadata.duration === "number" && typeof job.metadata.width === "number" && typeof job.metadata.height === "number" && <small>{job.metadata.duration.toFixed(1)} sec · {job.metadata.width} × {job.metadata.height} · {String(job.metadata.fps)} fps</small>}{jobErrors[job.job_id] && <small className="job-error">{jobErrors[job.job_id]}</small>}</span><StatusBadge status={job.status}/>{job.metadata?.kind === "remotion_editing_render" && (job.status === "queued" || job.status === "processing") && <button className="text-button" onClick={() => { void api.cancelJob(job.job_id).then(() => setNotice(`Cancellation requested for ${job.job_id}.`)).catch((error) => setJobErrors((current) => ({ ...current, [job.job_id]: formatApiError(error) }))); }}>Cancel</button>}<span className="job-time">{new Date(job.created_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}</span></div>)}</div>}
          <p className="hint-text">The API reports queued, processing, completed, or failed states and timestamps. It does not report percentage progress.</p>
        </section>

        <EditingStudio clips={clips} jobs={jobs} media={media} transcription={transcription} candidates={highlights?.candidates ?? []} onJob={addJob}/>
        <AssetLibrary />

        <section className="section-block clips-block" id="clips">
          <div className="section-title"><div><span className="section-kicker">YOUR OUTPUTS</span><h2>Rendered clips <span className="title-count">{clipsTotal}</span></h2></div><button className="text-button refresh-button" onClick={() => void refreshClips()}><Icon name="refresh"/> Refresh list</button></div>
          <YouTubeAccountPanel account={youtubeAccount} error={youtubeAccountError} loading={youtubeAccountLoading} onRefresh={() => void refreshYouTubeAccount()} onDisconnect={async () => { try { await api.disconnectYouTube(); setYoutubeAccount({ configured: true, connected: false }); setYoutubeAccountError(""); } catch (error) { setYoutubeAccountError(formatApiError(error)); } }}/>
          {clipsError && <div className="inline-error" role="alert">{clipsError}<button className="text-button" onClick={() => void refreshClips()}>Try again</button></div>}
          {!clipsError && clips.length === 0 ? <div className="empty-panel slim"><span className="empty-icon"><Icon name="film"/></span><div><b>Your finished clips will appear here</b><p>Completed outputs are stored locally and can be previewed or downloaded from this workspace.</p></div><button className="text-button" onClick={() => void refreshClips()}>Refresh</button></div> : <div className="clip-grid">{clips.map((clip) => <ClipCard key={clip.filename} clip={clip} youtubeConnected={!!youtubeAccount?.connected} previewError={!!previewErrors[clip.filename]} onPreviewError={() => setPreviewErrors((current) => ({ ...current, [clip.filename]: true }))}/>)}</div>}
          {clips.length < clipsTotal && <div className="load-more-row"><button className="button button-secondary" onClick={() => void loadMoreClips()} disabled={loadingMoreClips}>{loadingMoreClips ? <span className="spinner small"/> : <Icon name="folder"/>}{loadingMoreClips ? "Loading clips…" : `Load more (${clipsTotal - clips.length} remaining)`}</button></div>}
        </section>
        <footer className="page-footer"><span><span className="footer-mark">C</span> CLIPFORGE AI</span><span>Free · Local · Yours</span><a href="#workspace">Back to top ↑</a></footer>
      </main>
    </div>
  );
}

function YouTubeAccountPanel({ account, error, loading, onRefresh, onDisconnect }: {
  account: YouTubeAccount | null; error: string; loading: boolean; onRefresh: () => void; onDisconnect: () => void;
}) {
  return <div className="youtube-account-panel">
    <div><b>YouTube channel</b><span>{account?.connected ? "Authorization saved · checked when an upload starts" : account?.configured ? "Not connected" : "Backend OAuth setup required"}</span>{!account?.configured && <small>Configure backend Google OAuth credentials to enable channel uploads.</small>}{error && <small className="job-error" role="alert">{error}</small>}</div>
    <div className="youtube-account-actions">
      {!account?.connected && account?.configured && <a className="button button-secondary" href={api.youtubeConnectUrl()} target="_blank" rel="noreferrer">Connect account</a>}
      {account?.connected && <button className="button button-secondary" type="button" onClick={onDisconnect}>Disconnect</button>}
      <button className="text-button" type="button" onClick={onRefresh} disabled={loading}>{loading ? "Checking…" : "Refresh status"}</button>
    </div>
  </div>;
}

function YouTubeUploadPanel({ clip, connected }: { clip: Clip; connected: boolean }) {
  const [title, setTitle] = useState(`ClipForge edit — ${clip.filename.slice(0, 8)}`);
  const [description, setDescription] = useState("");
  const [tags, setTags] = useState("");
  const [categoryId, setCategoryId] = useState("22");
  const [visibility, setVisibility] = useState<YouTubeUploadDetails["visibility"]>("private");
  const [confirmed, setConfirmed] = useState(false);
  const [job, setJob] = useState<Job | null>(null);
  const [error, setError] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const requestKey = useRef<{ fingerprint: string; id: string } | null>(null);
  const uploading = job?.status === "queued" || job?.status === "processing";

  useEffect(() => {
    if (!job || !uploading) return;
    let stopped = false;
    const refresh = async () => {
      try {
        const latest = await api.getJob(job.job_id);
        if (!stopped) { setJob(latest); setError(""); }
      } catch (requestError) {
        if (!stopped) setError(formatApiError(requestError));
      }
    };
    void refresh();
    const timer = window.setInterval(() => void refresh(), 2000);
    return () => { stopped = true; window.clearInterval(timer); };
  }, [job?.job_id, job?.status, uploading]);

  useEffect(() => {
    if (job?.status !== "failed" && job?.status !== "cancelled") return;
    requestKey.current = null;
    try { sessionStorage.removeItem(`clipforge.youtube.upload.${clip.filename}`); } catch { /* session storage can be disabled */ }
  }, [job?.status, clip.filename]);

  const startUpload = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!connected || !confirmed || uploading || submitting) return;
    setSubmitting(true);
    setError("");
    const detailsBase = {
      title: title.trim(), description: description.trim(),
      tags: tags.split(",").map((tag) => tag.trim()).filter(Boolean),
      category_id: categoryId, visibility,
    };
    const fingerprint = JSON.stringify(detailsBase);
    if (!requestKey.current) {
      try {
        const saved = JSON.parse(sessionStorage.getItem(`clipforge.youtube.upload.${clip.filename}`) ?? "null") as { fingerprint?: unknown; id?: unknown } | null;
        if (saved && saved.fingerprint === fingerprint && typeof saved.id === "string") requestKey.current = { fingerprint, id: saved.id };
      } catch { /* session storage can be disabled or malformed */ }
    }
    if (requestKey.current?.fingerprint !== fingerprint) {
      requestKey.current = { fingerprint, id: crypto.randomUUID() };
    }
    try { sessionStorage.setItem(`clipforge.youtube.upload.${clip.filename}`, JSON.stringify(requestKey.current)); } catch { /* backend idempotency remains active for the current request */ }
    try {
      const result = await api.startYouTubeUpload(clip.filename, {
        ...detailsBase,
        confirm_upload: true,
        request_id: requestKey.current.id,
      });
      setJob(result);
    } catch (requestError) {
      setError(formatApiError(requestError));
    } finally {
      setSubmitting(false);
    }
  };

  return <details className="youtube-upload-panel">
    <summary>Upload this rendered output to YouTube</summary>
    {!connected ? <p className="hint-text">Connect your YouTube account above before starting an upload.</p> : <form onSubmit={(event) => void startUpload(event)}>
      <label>Title<input value={title} maxLength={100} required onChange={(event) => setTitle(event.target.value)}/></label>
      <label>Description<textarea value={description} maxLength={5000} rows={3} onChange={(event) => setDescription(event.target.value)}/></label>
      <label>Tags, separated by commas<input value={tags} onChange={(event) => setTags(event.target.value)}/></label>
      <div className="youtube-upload-row"><label>Category<select value={categoryId} onChange={(event) => setCategoryId(event.target.value)}><option value="22">People &amp; Blogs</option><option value="24">Entertainment</option><option value="27">Education</option><option value="28">Science &amp; Technology</option><option value="23">Comedy</option><option value="10">Music</option><option value="20">Gaming</option></select></label>
      <label>Visibility<select value={visibility} onChange={(event) => setVisibility(event.target.value as YouTubeUploadDetails["visibility"])}><option value="private">Private (default)</option><option value="unlisted">Unlisted</option><option value="public">Public</option></select></label></div>
      <div className="youtube-upload-review"><b>Review</b><span>{title.trim() || "Untitled video"} · {visibility} · {formatBytes(clip.size_bytes)}</span><small>ClipForge uploads the managed MP4 you previewed above. YouTube may continue processing it after transfer completes.</small></div>
      <label className="youtube-confirm"><input type="checkbox" checked={confirmed} onChange={(event) => setConfirmed(event.target.checked)}/> I confirm this is my video to publish to my channel with the details above.</label>
      <button className="button button-primary" type="submit" disabled={!confirmed || uploading || submitting}>{submitting ? "Submitting…" : uploading ? "Upload in progress…" : "Upload to YouTube"}</button>
    </form>}
    {job && <div className="youtube-upload-status" role="status"><b>{job.status === "completed" ? "Transfer accepted by YouTube" : job.status === "failed" ? "Upload failed" : job.status === "cancelled" ? "Upload cancelled" : job.stage === "queued" ? "Upload queued" : "Uploading to YouTube"}</b>
      {typeof job.progress === "number" && uploading && <progress max={100} value={job.progress} aria-label="YouTube upload progress"/>}
      {job.status === "completed" && <p>YouTube accepted the upload. Processing and public availability are not yet confirmed.</p>}
      {job.error && <p className="job-error">{job.error}</p>}{error && <p className="job-error">{error}</p>}
      {job.status === "completed" && typeof job.metadata?.youtube_url === "string" && <a href={job.metadata.youtube_url} target="_blank" rel="noreferrer">Open YouTube video</a>}
      {uploading && <button className="text-button" type="button" onClick={() => void api.cancelYouTubeUpload(job.job_id).then(() => setError("Cancellation requested.")).catch((cancelError) => setError(formatApiError(cancelError)))}>Cancel upload</button>}
    </div>}
    {error && !job && <p className="inline-error" role="alert">{error}</p>}
  </details>;
}

function ClipCard({ clip, previewError, onPreviewError, youtubeConnected }: { clip: Clip; previewError: boolean; onPreviewError: () => void; youtubeConnected: boolean }) {
  return <article className="clip-card"><div className="clip-player"><video controls preload="metadata" src={api.previewUrl(clip.filename)} onError={onPreviewError} aria-label={`Preview ${clip.filename}`}/>{previewError && <div className="preview-fallback" role="status"><Icon name="film"/><span>Preview unavailable</span><small>The file may have been removed or is temporarily busy.</small></div>}<span className="clip-format">MP4</span></div><div className="clip-details"><b title={clip.filename}>{clip.filename}</b><span>{formatBytes(clip.size_bytes)} <i/> {new Date(clip.created_at).toLocaleDateString()}</span><div className="clip-actions"><a className="button button-secondary" href={api.downloadUrl(clip.filename)}><Icon name="download"/> Download</a><a className="clip-open" href={api.previewUrl(clip.filename)} target="_blank" rel="noreferrer">Open preview ↗</a></div><YouTubeUploadPanel clip={clip} connected={youtubeConnected}/></div></article>;
}
