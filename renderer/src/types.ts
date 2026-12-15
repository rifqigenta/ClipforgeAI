import type {EditingConfiguration} from './contract.js';

export type CaptionWord = {text: string; start: number; end: number; keyword?: boolean};
export type CaptionCue = {text: string; start: number; end: number; words: CaptionWord[]};
export type BrollPlacement = {asset_id: string; asset_file: string; start: number; duration: number; rationale: string; relevance_basis: string[]};
export type MotionGraphic = {treatment: 'keyword_card' | 'topic_card' | 'timeline' | 'abstract_shapes'; start: number; duration: number; text: string; rationale: string; content_source: 'transcript_excerpt' | 'registered_abstract'};
export type AudioLayer = {asset_id: string; asset_file: string; role: 'music' | 'ambience' | 'sfx'; start: number; duration: number; volume: number; fade_in: number; fade_out: number; duck_under_speech: boolean; rationale: string};
export type BrollPlan = {placements: BrollPlacement[]; motion_graphics: MotionGraphic[]; rationale: string; visual_analysis: 'not_performed'};
export type SoundDesignPlan = {enabled: boolean; duration: number; source_gain: number; layers: AudioLayer[]; ducking: 'speech_sidechain' | 'none'; limiter: 'sample_peak_0_95'; rationale: string};

export type RenderPlan = {
  schema_version: 1;
  configuration: EditingConfiguration;
  source_start_seconds: number;
  duration_seconds: number;
  fps: 24 | 30 | 60;
  captions: CaptionCue[];
  broll_plan: BrollPlan;
  sound_design_plan: SoundDesignPlan;
};

export type CompositionProps = Omit<RenderPlan, 'source_start_seconds'> & {
  sourceStartSeconds: number;
  sourceAsset: string;
  width: number;
  height: number;
};
