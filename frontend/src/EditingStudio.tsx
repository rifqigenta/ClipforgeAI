import { useEffect, useRef, useState, type FormEvent } from "react";
import { api, formatApiError } from "./api";
import type { Asset, Clip, EditingDecision, EditingPlan, HighlightCandidate, Job, RegisteredStyle, RegisteredStyleFamily, Transcription, UploadedMedia } from "./types";

function time(seconds: number) { const n = Math.max(0, Math.floor(seconds)); return `${Math.floor(n / 60)}:${String(n % 60).padStart(2, "0")}`; }

const transcriptSessionIds = new WeakMap<object, number>();
let nextTranscriptSessionId = 1;
function transcriptSessionId(transcription: Transcription | null) {
  if (!transcription) return "none";
  let id = transcriptSessionIds.get(transcription);
  if (!id) { id = nextTranscriptSessionId++; transcriptSessionIds.set(transcription, id); }
  return String(id);
}

type EditingStudioProps = { clips: Clip[]; jobs: Job[]; media: UploadedMedia | null; transcription: Transcription | null; candidates: HighlightCandidate[]; onJob: (job: Job) => void };
type CaptionRequest = Array<{ text: string; start: number; end: number; words: Array<{ text: string; start: number; end: number }> }>;

function makeCaptions(transcription: Transcription | null, candidate: HighlightCandidate): CaptionRequest {
  return (transcription?.segments ?? []).filter((segment) => Number.isFinite(segment.start) && Number.isFinite(segment.end) && segment.end > candidate.start && segment.start < candidate.end).slice(0, 200).map((segment) => {
    const start = Math.max(segment.start, candidate.start) - candidate.start;
    const end = Math.min(segment.end, candidate.end) - candidate.start;
    let previousEnd = start;
    const words = (segment.words ?? []).filter((word) => Number.isFinite(word.start) && Number.isFinite(word.end) && word.end > candidate.start && word.start < candidate.end && word.word.length <= 100).map((word) => {
      const wordStart = Math.max(start, Math.max(word.start, candidate.start) - candidate.start);
      const wordEnd = Math.min(end, Math.min(word.end, candidate.end) - candidate.start);
      if (wordEnd <= wordStart || wordStart < previousEnd) return null;
      previousEnd = wordEnd;
      return { text: word.word, start: wordStart, end: wordEnd };
    }).filter((word): word is NonNullable<typeof word> => word !== null);
    if (words.length > 40) {
      const cues: CaptionRequest = [];
      for (let index = 0; index < words.length; index += 40) {
        const group = words.slice(index, index + 40);
        cues.push({ text: group.map((word) => word.text).join(" ").slice(0, 500), start: group[0]!.start, end: group[group.length - 1]!.end, words: group });
      }
      return cues;
    }
    return { text: segment.text, start, end, words };
  }).flat().slice(0, 200);
}

function transcriptForCandidate(transcription: Transcription | null, candidate: HighlightCandidate) {
  return (transcription?.segments ?? []).filter((segment) => {
    if (!Number.isFinite(segment.start) || !Number.isFinite(segment.end)) return true;
    return segment.end > candidate.start && segment.start < candidate.end;
  });
}

function jobPlan(job: Job | undefined): EditingPlan | null {
  const value = job?.metadata?.editing_plan;
  if (!value || typeof value !== "object") return null;
  const plan = value as Partial<EditingPlan>;
  return plan.broll && Array.isArray(plan.broll.placements) && Array.isArray(plan.broll.motion_graphics) && plan.sound_design && Array.isArray(plan.sound_design.layers) ? value as EditingPlan : null;
}

export function EditingStudio({ clips, jobs, media, transcription, candidates, onJob }: EditingStudioProps) {
  const [candidateId, setCandidateId] = useState("");
  const [decision, setDecision] = useState<EditingDecision | null>(null);
  const [styles, setStyles] = useState<RegisteredStyleFamily[]>([]);
  const [styleError, setStyleError] = useState("");
  const [overrides, setOverrides] = useState<Record<string, RegisteredStyle>>({});
  const [plan, setPlan] = useState<EditingPlan | null>(null);
  const [planError, setPlanError] = useState("");
  const [previewMode, setPreviewMode] = useState<"source" | "output">("source");
  const [selectedOutputId, setSelectedOutputId] = useState("");
  const [pendingSeek, setPendingSeek] = useState<number | null>(null);
  const [sourcePreviewError, setSourcePreviewError] = useState("");
  const [outputPreviewError, setOutputPreviewError] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [rendering, setRendering] = useState(false);
  const [preparingClip, setPreparingClip] = useState(false);
  const preparingClipRef = useRef(false);
  const sourceVideo = useRef<HTMLVideoElement>(null);
  const candidate = candidates.find((item) => item.id === candidateId) ?? null;
  const candidateKey = candidate ? `${transcriptSessionId(transcription)}:${media?.input_path ?? "none"}:${candidate.id}:${candidate.start}:${candidate.end}` : "";
  const preparation = candidate && media ? jobs.find((job) => job.metadata?.kind === "editing_base_clip"
    && job.metadata.source_input_path === media.input_path
    && typeof job.metadata.source_start_seconds === "number"
    && Math.abs(job.metadata.source_start_seconds - candidate.start) < 0.001
    && typeof job.metadata.duration_seconds === "number"
    && Math.abs(job.metadata.duration_seconds - candidate.duration) < 0.001
    && job.status !== "failed" && job.status !== "cancelled") : undefined;
  const source = preparation?.status === "completed" && preparation.output_filename
    ? clips.find((item) => item.filename === preparation.output_filename) ?? null
    : null;
  const override = candidateKey ? overrides[candidateKey] : undefined;
  const configuration = override?.configuration ?? decision?.configuration ?? null;
  const outputJobs = jobs.filter((job) => job.metadata?.kind === "remotion_editing_render" && job.status === "completed" && job.output_filename)
    .sort((left, right) => String(right.completed_at ?? right.created_at).localeCompare(String(left.completed_at ?? left.created_at)));
  const outputJob = outputJobs.find((job) => job.job_id === selectedOutputId) ?? outputJobs[0];
  const outputPlan = jobPlan(outputJob);

  useEffect(() => {
    let active = true;
    void api.listStyles().then((value) => { if (active) setStyles(value); }).catch((reason: unknown) => { if (active) setStyleError(formatApiError(reason)); });
    return () => { active = false; };
  }, []);

  useEffect(() => {
    if (!candidateId && candidates.length) setCandidateId(candidates[0]!.id);
    else if (candidateId && !candidates.some((item) => item.id === candidateId)) setCandidateId(candidates[0]?.id ?? "");
  }, [candidateId, candidates]);

  useEffect(() => { if (candidate && Number.isFinite(candidate.start)) setPendingSeek(candidate.start); }, [candidateId]);

  useEffect(() => {
    let current = true;
    setDecision(null);
    if (!transcription || !candidate) { setBusy(false); return () => { current = false; }; }
    setBusy(true); setError("");
    void api.direct(transcription, candidate.start, candidate.end, candidate).then((result) => { if (current) setDecision(result); }).catch((reason: unknown) => { if (current) setError(formatApiError(reason)); }).finally(() => { if (current) setBusy(false); });
    return () => { current = false; };
  }, [transcription, candidateId, candidate?.start, candidate?.end]);

  useEffect(() => {
    const video = sourceVideo.current;
    if (!video || !candidate || previewMode !== "source") return;
    const target = pendingSeek;
    if (target === null || !Number.isFinite(target)) return;
    const seek = () => { if (Number.isFinite(video.duration) && target <= video.duration) { video.currentTime = target; setPendingSeek(null); } };
    if (video.readyState >= 1) seek(); else video.addEventListener("loadedmetadata", seek, { once: true });
    return () => video.removeEventListener("loadedmetadata", seek);
  }, [candidateId, candidate?.start, media?.input_path, previewMode, pendingSeek]);

  useEffect(() => {
    if (!candidate || !source || !configuration) { setPlan(null); setPlanError(""); return; }
    let current = true;
    const controller = new AbortController();
    setPlan(null); setPlanError("");
    void api.inspectEditingPlan(source.filename, candidate.duration, configuration, makeCaptions(transcription, candidate), controller.signal)
      .then((value) => { if (current) setPlan(value); })
      .catch((reason: unknown) => { if (current) setPlanError(formatApiError(reason)); });
    return () => { current = false; controller.abort(); };
  }, [candidateId, candidate?.duration, source?.filename, configuration, transcription]);

  useEffect(() => { if (outputJob) { setSelectedOutputId(outputJob.job_id); setPreviewMode("output"); setOutputPreviewError(""); } }, [outputJob?.job_id]);
  useEffect(() => { setSourcePreviewError(""); setPreviewMode("source"); }, [media?.input_path]);

  const render = async () => {
    if (!candidate || !source || !decision || rendering) return;
    setRendering(true); setError(""); setMessage("");
    const captions = makeCaptions(transcription, candidate);
    try {
      const job = await api.renderEditing(source.filename, candidate.duration, configuration ?? decision.configuration, captions);
      onJob(job);
      const renderedPlan = jobPlan(job);
      if (renderedPlan) setPlan(renderedPlan);
      setMessage(`Render queued · ${job.job_id}. Job status is available in the Overview; in-memory history is lost if the API restarts.`);
    } catch (reason) { setError(formatApiError(reason)); }
    finally { setRendering(false); }
  };

  const createManagedBaseClip = async () => {
    if (!candidate || !media || preparingClipRef.current || (preparation && preparation.status !== "failed" && preparation.status !== "cancelled")) return;
    preparingClipRef.current = true;
    setPreparingClip(true); setError(""); setMessage("");
    try {
      const job = await api.quickClip(media.input_path, candidate.start, candidate.duration);
      onJob(job);
      setMessage(`Managed base clip queued for ${time(candidate.start)}–${time(candidate.end)}. The clip becomes selectable when its job completes.`);
    } catch (reason) { setError(formatApiError(reason)); }
    finally { preparingClipRef.current = false; setPreparingClip(false); }
  };

  return <section className="section-block studio-block" id="editing-studio" aria-labelledby="studio-title">
    <div className="section-title"><div><span className="section-kicker">EDITING ENGINE</span><h2 id="studio-title">Editing Studio</h2></div><span className="section-aside">Browser-session edit session · overrides last until refresh</span></div>
    {media && <div className="studio-source-meta"><b>Source media</b><span>{media.input_path}</span><span>{Math.ceil(media.size_bytes / 1024 / 1024)} MB · local workspace</span></div>}
    <div className="studio-selectors">
      <div className="studio-selected-source"><b>Candidate-matched managed clip</b><span>{source ? `${source.filename} · ${candidate?.duration.toFixed(2)} sec · interval verified` : preparation ? `Base clip ${preparation.status} · ${preparation.job_id}` : "Create a managed clip for the selected candidate before rendering."}</span></div>
      <label>Completed Editing Engine output<select aria-label="Select rendered output" value={outputJob?.job_id ?? ""} onChange={(event) => { setSelectedOutputId(event.target.value); if (outputJobs.some((job) => job.job_id === event.target.value)) setPreviewMode("output"); }}><option value="">{outputJobs.length ? "Latest completed output" : "No completed editing output yet"}</option>{outputJobs.map((job) => <option key={job.job_id} value={job.job_id}>{job.job_id} · {String(job.metadata?.style_variant_id ?? "edit")}</option>)}</select></label>
    </div>
    <div className="studio-nav-preview">
      <div className="studio-navigator"><div className="studio-subheading"><b>Clip navigator</b><span>{candidates.length} candidates</span></div>
        {!transcription && <p className="studio-note">Import and transcribe a source in Overview to begin.</p>}{transcription && !candidates.length && <p className="studio-note">No generated candidates yet. Run highlight analysis in Overview.</p>}
        {candidates.map((item) => <button key={item.id} className={`studio-clip${candidateId === item.id ? " selected" : ""}`} onClick={() => { setCandidateId(item.id); setPendingSeek(item.start); setPreviewMode("source"); }} aria-label={`Select clip candidate ${item.rank}`} aria-pressed={candidateId === item.id}><b>#{String(item.rank).padStart(2, "0")} · {time(item.start)}–{time(item.end)}</b><span>{Math.round(item.duration)} sec · signal score {item.score.toFixed(1)}</span><small>{item.transcript_excerpt || "Transcript excerpt unavailable."}</small></button>)}
      </div>
      <div className="studio-preview"><div className="studio-preview-head"><div><b>{previewMode === "output" && outputJob ? "Rendered output preview" : "Source media preview"}</b><span>{previewMode === "output" && outputJob ? "Actual completed Editing Engine render" : "Uploaded source · click transcript timestamps to seek"}</span></div><div className="preview-mode-toggle"><button className={previewMode === "source" ? "selected" : ""} onClick={() => setPreviewMode("source")} aria-pressed={previewMode === "source"}>Source</button><button className={previewMode === "output" ? "selected" : ""} onClick={() => setPreviewMode("output")} disabled={!outputJob} aria-pressed={previewMode === "output"}>Rendered output</button></div></div>
        {previewMode === "output" && outputJob?.output_filename ? <><video key={outputJob.output_filename} controls preload="metadata" src={api.previewUrl(outputJob.output_filename)} aria-label="Rendered editing output preview" onError={() => setOutputPreviewError("The managed output is unavailable or has expired.")} onLoadedMetadata={() => setOutputPreviewError("")}/>{outputPreviewError && <p role="alert" className="inline-error">{outputPreviewError}</p>}<p>{typeof outputJob.metadata?.duration === "number" ? `${outputJob.metadata.duration.toFixed(1)} sec` : "Duration unavailable"}{typeof outputJob.metadata?.width === "number" && typeof outputJob.metadata?.height === "number" ? ` · ${outputJob.metadata.width} × ${outputJob.metadata.height}` : ""} · managed rendered output</p></> : previewMode === "source" && media ? <><video ref={sourceVideo} controls preload="metadata" src={api.sourcePreviewUrl(media.input_path)} aria-label="Source media preview" onError={() => setSourcePreviewError("Source media is unavailable or unreadable.")} onLoadedMetadata={() => setSourcePreviewError("")}/>{sourcePreviewError && <p role="alert" className="inline-error">{sourcePreviewError}</p>}<p>Source preview contains original media/audio; it does not show planned edits.</p></> : <div className="studio-preview-empty">{previewMode === "output" ? outputPreviewError || "A completed rendered output is not available yet." : "Source media is unavailable. Select or upload it in Overview."}</div>}
      </div>
    </div>
    {!transcription && <div className="empty-panel slim"><div><b>Transcribe a source to inspect a Director decision</b><p>Transcript and highlight context is kept in this browser session.</p></div></div>}
    {busy && <p role="status">Loading Editing Director decision…</p>}{error && <p className="inline-error" role="alert">{error}</p>}{message && <p className="notice-banner" role="status">{message}</p>}
    {decision && candidate && configuration && <div className="studio-grid">
      <div className="studio-transcript"><div className="studio-subheading"><b>Transcript · {transcription?.language.toUpperCase()}</b><span>Click a timestamp to seek source media</span></div>{transcriptForCandidate(transcription, candidate).map((segment, index) => <div className="studio-transcript-row" key={`${segment.start}-${index}`}><button onClick={() => { if (Number.isFinite(segment.start)) setPendingSeek(segment.start); setPreviewMode("source"); }} disabled={!media || !Number.isFinite(segment.start)}>{Number.isFinite(segment.start) ? time(segment.start) : "Time unavailable"}</button><p>{segment.text}</p></div>)}{!transcriptForCandidate(transcription, candidate).some((segment) => Number.isFinite(segment.start) && Number.isFinite(segment.end)) && <p className="studio-note">No timestamped transcript segments are available for this interval. Any displayed untimed text cannot seek the preview.</p>}</div>
      <div className="studio-panel"><div className="studio-panel-head"><span className="section-kicker">DIRECTOR'S ORIGINAL SELECTION</span><h3>{decision.selection.family_id.replaceAll("_", " ")}</h3><p>{decision.selection.variant_id.replaceAll("_", " ")} · {decision.selection.method}</p></div><div className="director-reasons">{decision.selection.reasons.map((reason) => <p key={reason}>{reason}</p>)}</div><p className="studio-note">Rule separation: {Math.round(decision.selection.confidence * 100)} / 100. This is not a probability. The rationale remains tied to the original AI choice.</p>
        <div className="style-override"><label>Effective registered style<select aria-label="Effective registered style" value={configuration.style_variant_id} disabled={!styles.length} onChange={(event) => { const selected = styles.flatMap((family) => family.variants).find((item) => item.id === event.target.value); if (selected && candidateKey) setOverrides((current) => ({ ...current, [candidateKey]: selected })); }}>{styles.flatMap((family) => family.variants.map((variant) => <option key={variant.id} value={variant.id}>{family.name} · {variant.name}</option>))}</select></label>{override ? <p className="override-label">User override · session only</p> : <p className="override-label">AI selection · no override</p>}{override && <button className="text-button" onClick={() => setOverrides((current) => { const next = { ...current }; delete next[candidateKey]; return next; })}>Restore AI selection</button>}{styleError && <small role="status">Registered alternatives unavailable: {styleError}</small>}</div>
        <div className="signal-columns"><div><b>Signals used</b>{decision.selection.used_signals.length ? decision.selection.used_signals.map((signal) => <span key={signal}>{signal.replaceAll("_", " ")}</span>) : <small>None supplied</small>}</div><div><b>Unavailable</b>{decision.selection.unavailable_signals.map((signal) => <span key={signal}>{signal.replaceAll("_", " ")}</span>)}</div></div><div className="studio-config"><b>Effective validated configuration</b><span>9:16 · {configuration.camera.movement_preset.replaceAll("_", " ")} camera</span><span>Captions {configuration.captions.enabled ? "enabled" : "disabled"} · {configuration.captions.typography_preset.replaceAll("_", " ")}</span><span>B-roll {configuration.b_roll_strategy.replaceAll("_", " ")} · Sound design {configuration.sound_design.enabled ? "enabled" : "disabled"}</span></div><button className="button button-secondary render-button" onClick={() => void createManagedBaseClip()} disabled={!media || !candidate || preparingClip || Boolean(preparation && preparation.status !== "failed" && preparation.status !== "cancelled")}>{preparingClip ? "Submitting base clip…" : preparation?.status === "failed" || preparation?.status === "cancelled" ? "Retry managed clip creation" : "Create managed clip for this interval"}</button><button className="button button-primary render-button" onClick={() => void render()} disabled={!source || rendering}>{rendering ? "Submitting…" : "Render selected edit"}</button>{!source && <small className="studio-note">Rendering is enabled only for a base clip created from this exact source interval.</small>}</div>
      <div className="studio-plan-note"><div className="plan-section"><b>B-roll plan</b><p>{plan?.broll.rationale ?? (planError || "Select a managed clip to inspect the current plan.")}</p>{plan && plan.broll.visual_analysis === "not_performed" && <small>Selection uses transcript and supplied asset metadata; footage pixels are not analyzed.</small>}{plan?.broll.placements.map((placement) => <div className="plan-row" key={placement.asset_id}><b>Local footage · {time(placement.start)} · {placement.duration.toFixed(1)} sec</b><span>{placement.availability === "unavailable" ? "Selected asset unavailable" : placement.asset?.relative_path}</span>{placement.asset && <span>{placement.asset.description || "No description"} · {placement.asset.tags.join(", ") || "No supplied tags"}</span>}<small>{placement.rationale}</small></div>)}{plan?.broll.motion_graphics.map((graphic, index) => <div className="plan-row" key={`${graphic.treatment}-${index}`}><b>Motion graphic · {graphic.treatment.replaceAll("_", " ")} · {time(graphic.start)} · {graphic.duration.toFixed(1)} sec</b><span>{graphic.text || "No text"} · {graphic.content_source.replaceAll("_", " ")}</span><small>{graphic.rationale}</small></div>)}{plan && !plan.broll.placements.length && !plan.broll.motion_graphics.length && <small>Empty plan · no B-roll or motion graphic placements.</small>}</div>
        <div className="plan-section"><b>Sound-design plan</b>{plan ? <><p>{plan.sound_design.rationale}</p><div className="plan-row"><b>Original source audio</b><span>Gain {plan.sound_design.source_gain.toFixed(2)} · limiter {plan.sound_design.limiter.replaceAll("_", " ")}</span></div><div className="plan-row"><b>Ducking: {plan.sound_design.ducking === "speech_sidechain" ? "automatic speech sidechain" : "off"}</b><span>{plan.sound_design.ducking === "speech_sidechain" ? "Music and ambience are reduced under source speech." : "No ducking is applied."}</span></div>{plan.sound_design.layers.map((layer, index) => <div className="plan-row audio-layer" key={`${layer.asset_id}-${index}`}><b>{layer.role === "sfx" ? "Sound effect" : layer.role} · {time(layer.start)} · {layer.duration.toFixed(1)} sec</b><span>{layer.availability === "unavailable" ? "Selected asset unavailable" : layer.asset?.relative_path}</span>{layer.asset && <span>{layer.asset.description || "No description"} · {layer.asset.tags.join(", ") || "No supplied tags"}</span>}<span>Gain {layer.volume.toFixed(2)} · fade-in {layer.fade_in.toFixed(1)} sec · fade-out {layer.fade_out.toFixed(1)} sec · {layer.duck_under_speech ? "ducked under speech" : "not ducked"}</span><small>{layer.rationale}</small></div>)}{!plan.sound_design.layers.length && <small>No additional audio layers selected.</small>}</> : <p>{planError || "Sound plan unavailable until a managed clip is selected."}</p>}</div></div>
    </div>}
    {outputJob && outputPlan && <RenderedPlanDetails job={outputJob} plan={outputPlan}/>}
  </section>;
}

function RenderedPlanDetails({ job, plan }: { job: Job; plan: EditingPlan }) {
  return <section className="studio-rendered-plan" aria-label="Plan used by rendered output"><div className="studio-subheading"><b>Plan used by rendered output</b><span>{job.job_id}</span></div><div className="studio-plan-note">
    <div className="plan-section"><b>B-roll</b><p>{plan.broll.rationale}</p>{plan.broll.placements.map((placement) => <div className="plan-row" key={placement.asset_id}><b>Footage · {time(placement.start)} · {placement.duration.toFixed(1)} sec</b><span>{placement.availability === "available" ? placement.asset?.relative_path : "Asset unavailable in catalog"}</span>{placement.asset && <span>{placement.asset.description} · {placement.asset.tags.join(", ")}</span>}<small>{placement.rationale}</small></div>)}{plan.broll.motion_graphics.map((graphic, index) => <div className="plan-row" key={`${graphic.treatment}-${index}`}><b>{graphic.treatment.replaceAll("_", " ")} · {time(graphic.start)} · {graphic.duration.toFixed(1)} sec</b><span>{graphic.text || "Abstract treatment"}</span><small>{graphic.rationale}</small></div>)}{!plan.broll.placements.length && !plan.broll.motion_graphics.length && <small>No B-roll or motion graphics were used.</small>}</div>
    <div className="plan-section"><b>Sound design</b><p>{plan.sound_design.rationale}</p><div className="plan-row"><b>Original audio</b><span>Gain {plan.sound_design.source_gain.toFixed(2)} · {plan.sound_design.ducking === "speech_sidechain" ? "speech sidechain ducking" : "no ducking"} · limiter {plan.sound_design.limiter}</span></div>{plan.sound_design.layers.map((layer, index) => <div className="plan-row audio-layer" key={`${layer.asset_id}-${index}`}><b>{layer.role} · {time(layer.start)} · {layer.duration.toFixed(1)} sec</b><span>{layer.availability === "available" ? layer.asset?.relative_path : "Asset unavailable in catalog"}</span><span>Gain {layer.volume.toFixed(2)} · fade {layer.fade_in.toFixed(1)} in / {layer.fade_out.toFixed(1)} out · {layer.duck_under_speech ? "ducked" : "not ducked"}</span><small>{layer.rationale}</small></div>)}{!plan.sound_design.layers.length && <small>No additional audio layers were used.</small>}</div>
  </div></section>;
}

export function AssetLibrary() {
  const [assets, setAssets] = useState<Asset[]>([]);
  const [category, setCategory] = useState<"" | Asset["category"]>("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const requestVersion = useRef(0);
  const reload = async () => { const version = ++requestVersion.current; setBusy(true); setError(""); try { const next = await api.listAssets(category || undefined); if (version === requestVersion.current) setAssets(next); } catch (reason) { if (version === requestVersion.current) setError(formatApiError(reason)); } finally { if (version === requestVersion.current) setBusy(false); } };
  useEffect(() => { void reload(); }, [category]);
  const scan = async () => { setBusy(true); setError(""); try { const result = await api.scanAssets(category || undefined); setMessage(`Scan complete · ${result.indexed} indexed, ${result.updated} updated, ${result.rejected} rejected.`); await reload(); } catch (reason) { setError(formatApiError(reason)); } finally { setBusy(false); } };
  const saveAsset = async (assetId: string, metadata: Pick<Asset, "tags" | "description" | "provenance" | "rights_status" | "license_name" | "restrictions" | "approved_for_use">) => {
    try { const updated = await api.updateAsset(assetId, metadata); setAssets((current) => current.map((item) => item.asset_id === updated.asset_id ? updated : item)); setError(""); setMessage("Asset rights and metadata saved."); }
    catch (reason) { setError(formatApiError(reason)); }
  };
  return <section className="section-block asset-library" id="asset-library"><div className="section-title"><div><span className="section-kicker">LOCAL MEDIA</span><h2>Asset Library</h2></div><button className="button button-secondary compact" onClick={() => void scan()} disabled={busy}>{busy ? "Scanning…" : "Scan library folders"}</button></div><p className="studio-note">Place files in the configured local category folders, then scan. Rights and provenance are user-entered and are not independently verified.</p><label className="asset-filter">Category<select value={category} onChange={(event) => setCategory(event.target.value as typeof category)}><option value="">All categories</option><option value="footage">Footage</option><option value="music">Music</option><option value="ambience">Ambience</option><option value="sfx">Sound effects</option></select></label>{message && <p role="status">{message}</p>}{error && <p role="alert" className="inline-error">{error}</p>}{!busy && !error && assets.length === 0 ? <div className="empty-panel slim"><div><b>No indexed assets</b><p>Scan one of the local library folders to list supported media.</p></div></div> : <div className="asset-list">{assets.map((asset) => <AssetRow key={asset.asset_id} asset={asset} onSave={saveAsset}/>)}</div>}</section>;
}

function AssetRow({ asset, onSave }: { asset: Asset; onSave: (assetId: string, metadata: Pick<Asset, "tags" | "description" | "provenance" | "rights_status" | "license_name" | "restrictions" | "approved_for_use">) => Promise<void> }) {
  const [tags, setTags] = useState(asset.tags.join(", ")); const [description, setDescription] = useState(asset.description); const [provenance, setProvenance] = useState(asset.provenance); const [rights, setRights] = useState(asset.rights_status); const [license, setLicense] = useState(asset.license_name); const [restrictions, setRestrictions] = useState(asset.restrictions); const [approved, setApproved] = useState(asset.approved_for_use); const [saving, setSaving] = useState(false);
  const submit = async (event: FormEvent) => { event.preventDefault(); setSaving(true); await onSave(asset.asset_id, { tags: tags.split(",").map((tag) => tag.trim()).filter(Boolean), description, provenance, rights_status: rights, license_name: license, restrictions, approved_for_use: approved }); setSaving(false); };
  const approvalMissing = !provenance.trim() || (["commercial", "personal_noncommercial", "restricted"].includes(rights) && !license.trim()) || (rights === "restricted" && !restrictions.trim());
  return <article className="asset-row"><div className="asset-summary"><b>{asset.relative_path}</b><span>{asset.category} · {asset.file_type} · {asset.duration_seconds ? `${asset.duration_seconds.toFixed(1)} sec` : "duration unavailable"}</span><span>Rights: {asset.rights_status} · {asset.approved_for_use ? "Approved for automatic use" : "Not approved"}</span><small>{asset.description || "No description"}{asset.tags.length ? ` · ${asset.tags.join(", ")}` : ""}</small></div><details><summary>Rights & metadata</summary><form className="asset-metadata-form" onSubmit={(event) => void submit(event)}><label>Tags<input value={tags} onChange={(event) => setTags(event.target.value)} placeholder="comma-separated tags"/></label><label>Description<input value={description} onChange={(event) => setDescription(event.target.value)}/></label><label>Provenance<input value={provenance} onChange={(event) => setProvenance(event.target.value)}/></label><label>Rights status<select value={rights} onChange={(event) => setRights(event.target.value as Asset["rights_status"])}>{["commercial", "personal_noncommercial", "public_domain", "restricted", "unverified", "prohibited"].map((value) => <option key={value}>{value}</option>)}</select></label><label>License name<input value={license} onChange={(event) => setLicense(event.target.value)}/></label><label>Restrictions<input value={restrictions} onChange={(event) => setRestrictions(event.target.value)}/></label><label className="asset-approval"><input type="checkbox" checked={approved} onChange={(event) => setApproved(event.target.checked)} disabled={rights === "unverified" || rights === "prohibited" || (approved && approvalMissing)}/>Allow automatic use</label><button className="button button-secondary compact" disabled={saving}>{saving ? "Saving…" : "Save metadata"}</button></form></details></article>;
}
