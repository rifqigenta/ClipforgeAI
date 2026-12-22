export type TranscriptWord = { start: number; end: number; word: string };
export type TranscriptSegment = {
  start: number;
  end: number;
  text: string;
  words?: TranscriptWord[];
};
export type Transcription = {
  language: string;
  duration: number;
  segments: TranscriptSegment[];
};
export type TranscriptionJobStatus = "queued" | "running" | "completed" | "failed" | "cancelled";
export type TranscriptionJob = {
  job_id: string;
  status: TranscriptionJobStatus;
  created_at: string;
  started_at: string | null;
  completed_at: string | null;
  stage?: string;
  error?: string;
};
export type HighlightCandidate = {
  id: string;
  rank: number;
  start: number;
  end: number;
  duration: number;
  score: number;
  score_components: Record<string, number>;
  reasons: string[];
  transcript_excerpt: string;
};
export type HighlightResult = {
  analysis: string;
  scoring: {
    algorithm: string;
    weights: Record<string, number>;
    formula: string;
    score_scale: number;
    component_rounding_decimals: number;
    score_rounding_decimals: number;
    unavailable_components: string[];
  };
  source_duration: number;
  candidate_count: number;
  warnings: { code: string; count: number }[];
  candidates: HighlightCandidate[];
};
export type JobStatus = "queued" | "processing" | "completed" | "failed" | "cancelled";
export type Job = {
  job_id: string;
  status: JobStatus;
  created_at: string;
  started_at: string | null;
  completed_at: string | null;
  output_filename?: string;
  error?: string;
  metadata?: Record<string, unknown>;
  stage?: string | null;
  progress?: number;
};
export type Clip = {
  filename: string;
  size_bytes: number;
  created_at: string;
  media_type: string;
};
export type ClipList = { clips: Clip[]; total: number; limit: number; offset: number };
export type UploadedMedia = { input_path: string; size_bytes: number };
export type ManagedSource = { filename: string; title: string; duration_seconds: number | null; source_url: string | null; source_type: "local_upload" | "direct_download" | "youtube_download"; relative_path: string; size_bytes: number; imported_at: string };
export type SourceTechnicalInfo = { width: number | null; height: number | null; video_codec: string | null; audio_codec: string | null; bitrate: number | null; duration_seconds: number | null; quality_source: "original_managed_media" };
export type YouTubeSourceIntake = {
  status: "metadata_retrieved" | "metadata_unavailable" | "unavailable";
  acquisition_status: "unsupported_source";
  canonical_url: string;
  video_id: string;
  metadata: { video_id: string; title: string; channel_title: string; duration: string | null; published_at: string | null; thumbnail_url: string | null } | null;
  message: string;
};
export type YouTubeAccount = { configured: boolean; connected: boolean };
export type YouTubeUploadDetails = {
  title: string;
  description: string;
  tags: string[];
  category_id: string;
  visibility: "private" | "unlisted" | "public";
  confirm_upload: true;
  request_id: string;
};
export type SubtitleSettings = {
  template_id: "clean" | "bold" | "highlight";
  font_size: number;
  margin_vertical: number;
  margin_horizontal: number;
  text_color: string;
  highlight_color: string;
  outline_width: number;
  background: boolean;
  background_color: string;
  background_opacity: number;
  alignment: 2 | 5 | 8;
};

export type EditingConfiguration = {
  schema_version: 1;
  style_family_id: string;
  style_variant_id: string;
  aspect_ratio: "9:16" | "16:9" | "1:1";
  captions: { enabled: boolean; animation_preset: string; keyword_highlighting: boolean; position: string; typography_preset: string };
  camera: { movement_preset: string; intensity: number };
  motion_graphics: { preset: string; enabled: boolean };
  transition_preset: string;
  sound_design: { preset: string; enabled: boolean };
  b_roll_strategy: string;
};
export type EditingDecision = {
  decision_schema_version: 1;
  selection: { family_id: string; variant_id: string; confidence: number; method: string; reasons: string[]; used_signals: string[]; unavailable_signals: string[]; confidence_meaning: string };
  configuration: EditingConfiguration;
  analysis: Record<string, unknown> | null;
};
export type Asset = {
  asset_id: string; category: "footage" | "music" | "ambience" | "sfx"; relative_path: string;
  file_type: string; duration_seconds: number | null; width: number | null; height: number | null; file_size: number;
  tags: string[]; description: string; provenance: string; rights_status: "commercial" | "personal_noncommercial" | "public_domain" | "restricted" | "unverified" | "prohibited";
  license_name: string; restrictions: string; approved_for_use: boolean;
};
export type RegisteredStyle = { id: string; name: string; description: string; configuration: EditingConfiguration };
export type RegisteredStyleFamily = { id: string; name: string; description: string; default_variant_id: string; variants: RegisteredStyle[] };
export type PlannedAsset = { asset_id: string; category: Asset["category"]; relative_path: string; description: string; tags: string[]; rights_status: string; approved_for_use: boolean };
export type EditingPlan = {
  broll: {
    placements: Array<{ asset_id: string; start: number; duration: number; rationale: string; relevance_basis: string[]; asset: PlannedAsset | null; availability: "available" | "unavailable" }>;
    motion_graphics: Array<{ treatment: string; start: number; duration: number; text: string; rationale: string; content_source: string }>;
    rationale: string; visual_analysis: "not_performed";
  };
  sound_design: {
    enabled: boolean; duration: number; source_gain: number;
    layers: Array<{ asset_id: string; role: "music" | "ambience" | "sfx"; start: number; duration: number; volume: number; fade_in: number; fade_out: number; duck_under_speech: boolean; rationale: string; asset: PlannedAsset | null; availability: "available" | "unavailable" }>;
    ducking: "speech_sidechain" | "none"; limiter: "sample_peak_0_95"; rationale: string;
  };
};
export type EditingJobRequest = {
  input_clip_filename: string;
  source_start_seconds: number;
  duration_seconds: number;
  fps: 30;
  configuration: EditingConfiguration;
  captions: Array<{ text: string; start: number; end: number; words: Array<{ text: string; start: number; end: number }> }>;
};
