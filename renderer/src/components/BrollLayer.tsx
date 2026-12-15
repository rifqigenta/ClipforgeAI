import {AbsoluteFill, OffthreadVideo, Sequence, interpolate, staticFile, useCurrentFrame, useVideoConfig} from 'remotion';
import type {BrollPlan} from '../types.js';

const GraphicCard: React.FC<{treatment: string; text: string; styleFamilyId: string}> = ({treatment, text, styleFamilyId}) => {
  const frame = useCurrentFrame();
  const {fps} = useVideoConfig();
  const opacity = interpolate(frame, [0, Math.max(1, fps * 0.25), fps * 2.7, fps * 3], [0, 1, 1, 0], {extrapolateRight: 'clamp'});
  const y = interpolate(frame, [0, fps * 0.35], [20, 0], {extrapolateRight: 'clamp'});
  const accent = ({kinetic_podcast: '#53e0dc', cinematic_storytelling: '#e7cb92', modern_explainer: '#77d5d0', minimal_editorial: '#d9e1e8', dynamic_social: '#ff6b6b', premium_luxury: '#d8c09a'} as Record<string, string>)[styleFamilyId] ?? '#70d9d4';
  if (treatment === 'abstract_shapes') return <AbsoluteFill style={{pointerEvents: 'none', opacity, justifyContent: 'center', alignItems: 'center'}}>
    <div style={{width: 300, height: 180, border: `2px solid ${accent}`, borderRadius: 28, transform: `rotate(${frame / fps * 2}deg)`, boxShadow: `0 0 60px ${accent}55`}}/>
  </AbsoluteFill>;
  if (treatment === 'timeline') return <AbsoluteFill style={{pointerEvents: 'none', justifyContent: 'center', alignItems: 'center', opacity}}>
    <div style={{marginTop: -150, width: 560, padding: '26px 32px', background: 'rgba(12,16,20,.78)', color: '#fff', fontFamily: 'Arial, sans-serif', textAlign: 'left', transform: `translateY(${y}px)`}}>
      <div style={{fontSize: 32, fontWeight: 700, lineHeight: 1.2, overflowWrap: 'anywhere'}}>{text}</div>
      <div style={{height: 3, margin: '26px 8px 10px', background: accent, display: 'flex', justifyContent: 'space-between', alignItems: 'center'}}>
        {[0, 1, 2].map((point) => <span key={point} style={{width: 13, height: 13, borderRadius: '50%', background: accent, boxShadow: `0 0 12px ${accent}`}}/>)}
      </div>
    </div>
  </AbsoluteFill>;
  return <AbsoluteFill style={{pointerEvents: 'none', justifyContent: 'center', alignItems: 'center', opacity}}>
    <div style={{marginTop: -150, maxWidth: 600, padding: '28px 36px', borderLeft: `5px solid ${accent}`, background: 'rgba(12,16,20,.78)', color: '#fff', fontFamily: 'Arial, sans-serif', fontSize: treatment === 'keyword_card' ? 42 : 36, fontWeight: 700, lineHeight: 1.2, textAlign: 'left', transform: `translateY(${y}px)`, overflowWrap: 'anywhere'}}>{text}</div>
  </AbsoluteFill>;
};

export const BrollLayer: React.FC<{plan: BrollPlan; fps: number; styleFamilyId: string}> = ({plan, fps, styleFamilyId}) => <>
  {plan.placements.map((placement) => <Sequence key={placement.asset_id} from={Math.round(placement.start * fps)} durationInFrames={Math.max(1, Math.round(placement.duration * fps))}>
    <div style={{position: 'absolute', top: 230, left: 72, right: 72, height: 410, overflow: 'hidden', borderRadius: 24, border: '2px solid rgba(255,255,255,.72)', boxShadow: '0 12px 40px rgba(0,0,0,.5)'}}>
      <OffthreadVideo src={staticFile(placement.asset_file)} muted style={{width: '100%', height: '100%', objectFit: 'cover'}}/>
    </div>
  </Sequence>)}
  {plan.motion_graphics.map((graphic, index) => <Sequence key={`${graphic.treatment}-${index}`} from={Math.round(graphic.start * fps)} durationInFrames={Math.max(1, Math.round(graphic.duration * fps))}>
    <GraphicCard treatment={graphic.treatment} text={graphic.text} styleFamilyId={styleFamilyId}/>
  </Sequence>)}
</>;

