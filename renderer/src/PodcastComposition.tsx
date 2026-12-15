import {AbsoluteFill, OffthreadVideo, interpolate, staticFile, useCurrentFrame, useVideoConfig} from 'remotion';
import type {CompositionProps} from './types.js';
import {CaptionLayer} from './components/CaptionLayer.js';
import {MotionLayer} from './components/MotionLayer.js';
import {TransitionLayer} from './components/TransitionLayer.js';
import {BrollLayer} from './components/BrollLayer.js';

export const PodcastComposition: React.FC<CompositionProps> = (props) => {
  const frame = useCurrentFrame();
  const {fps, durationInFrames} = useVideoConfig();
  const {configuration} = props;
  const intensity = configuration.camera.intensity;
  const movement = configuration.camera.movement_preset;
  const zoom = movement === 'static' ? 1 : interpolate(frame, [0, durationInFrames], [1, 1 + intensity * 0.1], {extrapolateRight: 'clamp'});
  const horizontalDrift = movement === 'slow_drift'
    ? interpolate(frame, [0, durationInFrames], [-intensity * 11, intensity * 11], {extrapolateRight: 'clamp'})
    : 0;

  return <AbsoluteFill style={{backgroundColor: '#101215', overflow: 'hidden'}}>
    <OffthreadVideo
      src={staticFile(props.sourceAsset)}
      startFrom={Math.round(props.sourceStartSeconds * fps)}
      endAt={Math.round((props.sourceStartSeconds + props.duration_seconds) * fps)}
      style={{width: '100%', height: '100%', objectFit: 'cover', transform: `scale(${zoom}) translateX(${horizontalDrift}px)`}}
    />
    <AbsoluteFill style={{pointerEvents: 'none', background: 'linear-gradient(180deg, rgba(0,0,0,.16) 0%, transparent 30%, transparent 58%, rgba(0,0,0,.58) 100%)'}}/>
    <BrollLayer plan={props.broll_plan} fps={fps} styleFamilyId={configuration.style_family_id}/>
    <MotionLayer configuration={configuration}/>
    <CaptionLayer cues={props.captions} configuration={configuration}/>
    <TransitionLayer configuration={configuration}/>
  </AbsoluteFill>;
};
