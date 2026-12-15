import {AbsoluteFill, interpolate, useCurrentFrame, useVideoConfig} from 'remotion';
import type {EditingConfiguration} from '../contract.js';

export const TransitionLayer: React.FC<{configuration: EditingConfiguration}> = ({configuration}) => {
  const frame = useCurrentFrame();
  const {fps, durationInFrames} = useVideoConfig();
  const preset = configuration.transition_preset;
  const fadeFrames = Math.max(1, Math.round(fps * (preset === 'quick_cut' ? 0.08 : 0.28)));
  if (preset === 'clean_cut' || preset === 'quick_cut' || preset === 'graphic_wipe') return null;
  const opening = interpolate(frame, [0, fadeFrames], [1, 0], {extrapolateRight: 'clamp'});
  const closing = interpolate(frame, [durationInFrames - fadeFrames, durationInFrames], [0, 1], {extrapolateLeft: 'clamp'});
  return <AbsoluteFill style={{pointerEvents: 'none', background: preset === 'dip_to_black' ? '#000000' : '#13161a', opacity: Math.max(opening, closing)}}/>;
};
