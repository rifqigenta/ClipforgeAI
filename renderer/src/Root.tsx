import {Composition, type CalculateMetadataFunction} from 'remotion';
import {PodcastComposition} from './PodcastComposition.js';
import type {CompositionProps} from './types.js';

const defaultProps: CompositionProps = {
  schema_version: 1,
  configuration: {
    schema_version: 1,
    style_family_id: 'minimal_editorial',
    style_variant_id: 'editorial_classic',
    aspect_ratio: '9:16',
    captions: {enabled: false, animation_preset: 'none', keyword_highlighting: false, position: 'lower_third', typography_preset: 'clean_sans'},
    camera: {movement_preset: 'static', intensity: 0},
    motion_graphics: {preset: 'none', enabled: false},
    transition_preset: 'clean_cut',
    sound_design: {preset: 'minimal_natural', enabled: true},
    b_roll_strategy: 'none',
  },
  sourceStartSeconds: 0,
  duration_seconds: 3,
  fps: 30,
  captions: [],
  broll_plan: {placements: [], motion_graphics: [], rationale: 'No optional visual plan supplied.', visual_analysis: 'not_performed'},
  sound_design_plan: {enabled: false, duration: 3, source_gain: 1, layers: [], ducking: 'none', limiter: 'sample_peak_0_95', rationale: 'No optional sound-design plan supplied.'},
  sourceAsset: 'source.mp4',
  width: 720,
  height: 1280,
};

const calculateMetadata: CalculateMetadataFunction<CompositionProps> = ({props}) => ({
  durationInFrames: Math.round(props.duration_seconds * props.fps),
  fps: props.fps,
  width: props.width,
  height: props.height,
});

export const RemotionRoot: React.FC = () => <>
  <Composition
    id="ClipForgePodcastVertical"
    component={PodcastComposition}
    durationInFrames={90}
    fps={30}
    width={720}
    height={1280}
    defaultProps={defaultProps}
    calculateMetadata={calculateMetadata}
  />
</>;
