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
export type JobStatus = "queued" | "processing" | "completed" | "failed";
export type Job = {
  job_id: string;
  status: JobStatus;
  created_at: string;
  started_at: string | null;
  completed_at: string | null;
  output_filename?: string;
  error?: string;
  metadata?: Record<string, unknown>;
};
export type Clip = {
  filename: string;
  size_bytes: number;
  created_at: string;
  media_type: string;
};
export type ClipList = { clips: Clip[]; total: number; limit: number; offset: number };
export type UploadedMedia = { input_path: string; size_bytes: number };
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
