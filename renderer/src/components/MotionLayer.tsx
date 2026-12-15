import {AbsoluteFill, interpolate, useCurrentFrame, useVideoConfig} from 'remotion';
import type {EditingConfiguration} from '../contract.js';

const accents: Record<string, string> = {
  audio_waveform: '#53e0dc', accent_shapes: '#ffbd59', soft_light: '#e7cb92',
  chapter_card: '#f2d4a0', callout_minimal: '#77d5d0', callout_cards: '#79d7e4',
  kinetic_titles: '#ff6b6b',
};

export const MotionLayer: React.FC<{configuration: EditingConfiguration}> = ({configuration}) => {
  const frame = useCurrentFrame();
  const {fps} = useVideoConfig();
  const preset = configuration.motion_graphics.preset;
  if (!configuration.motion_graphics.enabled || preset === 'none') return null;
  const color = accents[preset] ?? '#ffffff';
  const opacity = interpolate(frame, [0, fps * 0.5], [0, 0.82], {extrapolateRight: 'clamp'});

  if (preset === 'soft_light') {
    return <AbsoluteFill style={{pointerEvents: 'none', opacity, background: `radial-gradient(ellipse at 70% 18%, ${color}38 0%, transparent 48%)`}}/>;
  }

  if (preset === 'audio_waveform') {
    return <div style={{position: 'absolute', top: 95, left: '50%', transform: 'translateX(-50%)', display: 'flex', gap: 7, alignItems: 'center', opacity}}>
      {Array.from({length: 15}, (_, index) => <span key={index} style={{width: 5, height: 14 + ((index * 11 + frame) % 20), borderRadius: 4, background: color, boxShadow: `0 0 15px ${color}88`}}/>)}
    </div>;
  }

  if (preset === 'chapter_card' || preset === 'kinetic_titles') {
    const direction = preset === 'kinetic_titles' ? 1 : -1;
    const offset = interpolate(frame, [0, fps * 0.4], [direction * 50, 0], {extrapolateRight: 'clamp'});
    return <div style={{position: 'absolute', top: 170, left: 64, right: 64, height: 3, background: color, opacity, transform: `translateX(${offset}px)`, boxShadow: `0 0 20px ${color}88`}}/>;
  }

  return <div style={{position: 'absolute', top: 175, right: 56, width: preset === 'callout_cards' ? 112 : 44, height: 8, borderRadius: 8, background: color, opacity, boxShadow: `0 0 24px ${color}77`}}/>;
};
