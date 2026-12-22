import {AbsoluteFill, interpolate, Sequence, useCurrentFrame, useVideoConfig} from 'remotion';
import type {CaptionCue, CaptionWord} from '../types.js';
import type {EditingConfiguration} from '../contract.js';

const typeStyles: Record<string, {family: string; weight: number; letterSpacing: number; color: string; accent: string}> = {
  clean_sans: {family: 'Arial, sans-serif', weight: 700, letterSpacing: 0, color: '#ffffff', accent: '#ffe45c'},
  editorial_sans: {family: 'Arial, sans-serif', weight: 600, letterSpacing: 0.4, color: '#f7f4ed', accent: '#d8b97a'},
  editorial_serif: {family: 'Georgia, serif', weight: 600, letterSpacing: 0, color: '#fffaf0', accent: '#e4ca9a'},
  bold_sans: {family: 'Arial Black, Arial, sans-serif', weight: 900, letterSpacing: 0.2, color: '#ffffff', accent: '#53e0dc'},
  cinematic_sans: {family: 'Arial, sans-serif', weight: 700, letterSpacing: 1, color: '#ffffff', accent: '#e8c788'},
  luxury_serif: {family: 'Georgia, serif', weight: 500, letterSpacing: 1.2, color: '#fff8e8', accent: '#e6c980'},
};

const positionStyle = (position: string): React.CSSProperties => {
  if (position === 'upper_third') return {top: '17%'};
  if (position === 'center') return {top: '42%'};
  return {top: '70%'};
};

const wordIsActive = (word: CaptionWord, seconds: number) => seconds >= word.start && seconds < word.end;

const CaptionLine: React.FC<{
  cue: CaptionCue;
  configuration: EditingConfiguration;
  fps: number;
}> = ({cue, configuration, fps}) => {
  const frame = useCurrentFrame();
  const localFrame = frame - Math.floor(cue.start * fps);
  const typography = typeStyles[configuration.captions.typography_preset] ?? typeStyles.clean_sans!;
  const animation = configuration.captions.animation_preset;
  const entryOpacity = animation === 'none'
    ? 1
    : interpolate(localFrame, [0, Math.max(1, Math.round(fps * 0.18))], [0, 1], {extrapolateRight: 'clamp'});
  const revealX = animation === 'phrase_reveal'
    ? interpolate(localFrame, [0, Math.max(1, Math.round(fps * 0.2))], [16, 0], {extrapolateRight: 'clamp'})
    : 0;
  const nowSeconds = frame / fps + cue.start;
  const widthUnits = [...cue.text].reduce((total, character) => {
    if (/\s/.test(character)) return total + 0.32;
    if (/[\u2e80-\u9fff\uf900-\ufaff]/.test(character)) return total + 1;
    return total + 0.56;
  }, 0);
  let fittedFontSize = 16;
  for (let size = 54; size >= 16; size -= 1) {
    const estimatedLines = Math.max(1, Math.ceil((widthUnits * size) / 552));
    if (estimatedLines * size * 1.12 + 24 <= 250) {
      fittedFontSize = size;
      break;
    }
  }

  return (
    <div style={{
      opacity: entryOpacity,
      transform: `translateY(${revealX}px)`,
      fontFamily: typography.family,
      fontWeight: typography.weight,
      letterSpacing: typography.letterSpacing,
      color: typography.color,
      fontSize: Math.min(fittedFontSize, configuration.captions.typography_preset === 'luxury_serif' ? 50 : 54),
      lineHeight: 1.12,
      textAlign: 'center',
      textShadow: '0 3px 16px rgba(0,0,0,0.85)',
      padding: '12px 24px',
      width: '100%',
      maxWidth: 600,
      height: '100%',
      maxHeight: '100%',
      boxSizing: 'border-box',
      overflow: 'hidden',
      margin: '0 auto',
      overflowWrap: 'anywhere',
      wordBreak: 'break-word',
      background: configuration.captions.typography_preset === 'bold_sans' ? 'rgba(0,0,0,0.26)' : 'transparent',
      borderRadius: 16,
    }}>
      {cue.words.length ? cue.words.map((word, index) => {
        const active = wordIsActive(word, nowSeconds);
        const emphasized = configuration.captions.keyword_highlighting && (word.keyword === true || active);
        return <span key={`${index}-${word.start}`} style={{
          color: emphasized ? typography.accent : typography.color,
          display: 'inline-block',
          maxWidth: '100%',
          overflowWrap: 'anywhere',
          wordBreak: 'break-word',
          transform: active && animation === 'word_pop' ? 'scale(1.08)' : 'scale(1)',
          transition: 'none',
          marginRight: '0.23em',
        }}>{word.text}{' '}</span>;
      }) : cue.text}
    </div>
  );
};

export const CaptionLayer: React.FC<{cues: CaptionCue[]; configuration: EditingConfiguration}> = ({cues, configuration}) => {
  const {fps, durationInFrames} = useVideoConfig();
  if (!configuration.captions.enabled) return null;
  return <AbsoluteFill style={{...positionStyle(configuration.captions.position), left: 56, right: 56, height: 250, display: 'flex', justifyContent: 'center', padding: '0 0', boxSizing: 'border-box'}}>
    {cues.filter((cue) => cue.start < durationInFrames / fps && cue.end > 0).map((cue, index) => {
      const from = Math.max(0, Math.floor(cue.start * fps));
      const duration = Math.max(1, Math.min(durationInFrames - from, Math.ceil((cue.end - cue.start) * fps)));
      return <div key={`${index}-${cue.start}`} style={{position: 'absolute', left: 0, right: 0, top: 0, bottom: 0}}>
        <Sequence from={from} durationInFrames={duration} premountFor={0}>
          <CaptionLine cue={cue} configuration={configuration} fps={fps}/>
        </Sequence>
      </div>;
    })}
  </AbsoluteFill>;
};
