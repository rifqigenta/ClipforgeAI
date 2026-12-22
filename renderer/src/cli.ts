import {spawn, spawnSync, type ChildProcess} from 'node:child_process';
import {link, lstat, mkdir, open, readFile, realpath, rm, stat, unlink, writeFile} from 'node:fs/promises';
import {basename, dirname, extname, isAbsolute, join, relative, resolve, sep} from 'node:path';
import {fileURLToPath} from 'node:url';
import {randomUUID} from 'node:crypto';
import {bundle} from '@remotion/bundler';
import {makeCancelSignal, renderMedia, selectComposition} from '@remotion/renderer';
import {validateEditingConfiguration} from './contract.js';
import type {AudioLayer, BrollPlacement, CaptionCue, CompositionProps, MotionGraphic, RenderPlan, SoundDesignPlan} from './types.js';

const RENDERER_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..', '..');
const WORKSPACE = resolve(RENDERER_ROOT, 'workspace');
const INPUTS = resolve(WORKSPACE, 'inputs');
const PLANS = resolve(WORKSPACE, 'plans');
const OUTPUTS = resolve(WORKSPACE, 'outputs');
const JOBS = resolve(WORKSPACE, 'jobs');
const LOCK = resolve(WORKSPACE, '.render.lock');
const ENTRY = resolve(RENDERER_ROOT, 'src', 'index.ts');
const RENDER_TIMEOUT_MS = 300_000;
const OUTPUT_CAP_BYTES = 512 * 1024 * 1024;
const OFFTHREAD_CACHE_BYTES = 128 * 1024 * 1024;
const MAX_PLAN_BYTES = 4 * 1024 * 1024;
const REMOTION_BROWSER_VERSION = '158.0.8127.2-remotion-v3';
const SIZE_POLL_MS = 100;
const MAX_DIAGNOSTIC_BYTES = 8_000;

class RendererError extends Error {
  readonly exitCode: number;
  constructor(message: string, exitCode = 2) {
    super(message);
    this.exitCode = exitCode;
  }
}

const sanitizeDiagnostic = (message: string): string => message
  .replace(/(?:[A-Za-z]:\\|\\\\)[^\r\n\"']+/g, '[local path]')
  .replace(/\/(?:[^/\s]+\/)+[^/\s]+/g, '[local path]')
  .slice(0, 500);

const ensureInside = (root: string, candidate: string): boolean => {
  const rel = relative(root, candidate);
  return rel !== '' && rel !== '..' && !rel.startsWith(`..${sep}`) && !isAbsolute(rel);
};

const resolveManagedFile = async (root: string, userPath: string, mustExist: boolean): Promise<string> => {
  if (!userPath || typeof userPath !== 'string' || isAbsolute(userPath) || userPath.includes('\0')) {
    throw new RendererError('Paths must be non-empty workspace-relative values.');
  }
  const candidate = resolve(root, userPath);
  if (!ensureInside(root, candidate)) throw new RendererError('Path must remain inside its approved renderer workspace.');
  const parentReal = await realpath(dirname(candidate)).catch((error: NodeJS.ErrnoException) => {
    if (error.code === 'ENOENT' && !mustExist) return realpath(root);
    throw new RendererError(`Workspace ${basename(root)} directory is unavailable.`);
  });
  if (!ensureInside(root, parentReal) && parentReal !== root) throw new RendererError('Symlinked paths outside the workspace are not allowed.');
  if (mustExist) {
    const resolved = await realpath(candidate).catch(() => { throw new RendererError('Workspace input file was not found.'); });
    if (!ensureInside(root, resolved)) throw new RendererError('Symlinked paths outside the workspace are not allowed.');
    const info = await lstat(candidate).catch(() => { throw new RendererError('Workspace input file was not found.'); });
    if (!info.isFile() || info.isSymbolicLink()) throw new RendererError('Workspace input must be a regular file.');
    return resolved;
  }
  return candidate;
};

const finiteNumber = (value: unknown, label: string, minimum: number, maximum: number): number => {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < minimum || value > maximum) {
    throw new RendererError(`${label} is outside its supported range.`);
  }
  return value;
};

const parseCueData = (value: unknown, durationSeconds: number): CaptionCue[] => {
  if (!Array.isArray(value) || value.length > 200) throw new RendererError('Plan captions must be an array of at most 200 cues.');
  return value.map((cue, cueIndex) => {
    if (!cue || typeof cue !== 'object' || Array.isArray(cue)) throw new RendererError(`Caption cue ${cueIndex} is invalid.`);
    const item = cue as Record<string, unknown>;
    if (Object.keys(item).some((key) => !['text', 'start', 'end', 'words'].includes(key))) throw new RendererError('Caption cues contain unsupported fields.');
    if (typeof item.text !== 'string' || item.text.length > 300 || !Array.isArray(item.words) || item.words.length > 40) {
      throw new RendererError(`Caption cue ${cueIndex} has invalid text or words.`);
    }
    const start = finiteNumber(item.start, 'Caption start', 0, durationSeconds);
    const end = finiteNumber(item.end, 'Caption end', 0.001, durationSeconds);
    if (end <= start) throw new RendererError('Caption cue end must be later than its start.');
    const words = item.words.map((word, wordIndex) => {
      if (!word || typeof word !== 'object' || Array.isArray(word)) throw new RendererError('Caption word is invalid.');
      const candidate = word as Record<string, unknown>;
      if (Object.keys(candidate).some((key) => !['text', 'start', 'end', 'keyword'].includes(key))) throw new RendererError('Caption words contain unsupported fields.');
      if (typeof candidate.text !== 'string' || candidate.text.length > 100 || (candidate.keyword !== undefined && typeof candidate.keyword !== 'boolean')) {
        throw new RendererError(`Caption word ${wordIndex} has invalid fields.`);
      }
      const wordStart = finiteNumber(candidate.start, 'Word start', start, end);
      const wordEnd = finiteNumber(candidate.end, 'Word end', start, end);
      if (wordEnd <= wordStart) throw new RendererError('Caption word end must be later than its start.');
      return {text: candidate.text, start: wordStart, end: wordEnd, ...(candidate.keyword === undefined ? {} : {keyword: candidate.keyword})};
    });
    return {text: item.text, start, end, words};
  });
};

const exactKeys = (item: Record<string, unknown>, allowed: string[]) =>
  Object.keys(item).every((key) => allowed.includes(key));

const parseBrollPlan = (value: unknown, duration: number): RenderPlan['broll_plan'] => {
  const empty = {placements: [], motion_graphics: [], rationale: 'No optional visual plan supplied.', visual_analysis: 'not_performed' as const};
  if (value === undefined) return empty;
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new RendererError('B-roll plan must be an object.');
  const plan = value as Record<string, unknown>;
  if (!exactKeys(plan, ['placements', 'motion_graphics', 'rationale', 'visual_analysis']) || !Array.isArray(plan.placements) || plan.placements.length > 2 || !Array.isArray(plan.motion_graphics) || plan.motion_graphics.length > 2 || typeof plan.rationale !== 'string' || plan.rationale.length > 240 || plan.visual_analysis !== 'not_performed') {
    throw new RendererError('B-roll plan is malformed or exceeds supported limits.');
  }
  const placements: BrollPlacement[] = plan.placements.map((raw) => {
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) throw new RendererError('B-roll placement is malformed.');
    const item = raw as Record<string, unknown>;
    if (!exactKeys(item, ['asset_id', 'asset_file', 'start', 'duration', 'rationale', 'relevance_basis']) || typeof item.asset_id !== 'string' || !/^[0-9a-f]{32}$/.test(item.asset_id) || typeof item.asset_file !== 'string' || item.asset_file !== `assets/${item.asset_id}.${item.asset_file.split('.').at(-1)}` || !/^assets\/[0-9a-f]{32}\.(mp4|mov|mkv|webm|m4v|avi)$/.test(item.asset_file) || typeof item.rationale !== 'string' || item.rationale.length > 180 || !Array.isArray(item.relevance_basis) || item.relevance_basis.length > 3 || item.relevance_basis.some((basis) => !['transcript_token_overlap', 'preference_tag_overlap', 'style_compatibility'].includes(String(basis)))) {
      throw new RendererError('B-roll placement contains unsupported values.');
    }
    const start = finiteNumber(item.start, 'B-roll start', 0, duration);
    const length = finiteNumber(item.duration, 'B-roll duration', 0.01, 5);
    if (start + length > duration + 0.001) throw new RendererError('B-roll placement exceeds the clip duration.');
    return {...item, start, duration: length, relevance_basis: item.relevance_basis as string[]} as BrollPlacement;
  });
  const motion_graphics: MotionGraphic[] = plan.motion_graphics.map((raw) => {
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) throw new RendererError('Motion graphic is malformed.');
    const item = raw as Record<string, unknown>;
    if (!exactKeys(item, ['treatment', 'start', 'duration', 'text', 'rationale', 'content_source']) || !['keyword_card', 'topic_card', 'timeline', 'abstract_shapes'].includes(String(item.treatment)) || typeof item.text !== 'string' || item.text.length > 72 || typeof item.rationale !== 'string' || item.rationale.length > 180 || !['transcript_excerpt', 'registered_abstract'].includes(String(item.content_source))) {
      throw new RendererError('Motion graphic contains unsupported values.');
    }
    const start = finiteNumber(item.start, 'Graphic start', 0, duration);
    const length = finiteNumber(item.duration, 'Graphic duration', 0.01, 4);
    if (start + length > duration + 0.001 || (item.content_source === 'registered_abstract' && item.text !== '')) throw new RendererError('Motion graphic content or timing is unsafe.');
    return {...item, start, duration: length} as MotionGraphic;
  });
  return {placements, motion_graphics, rationale: plan.rationale, visual_analysis: 'not_performed'};
};

const parseSoundDesignPlan = (value: unknown, duration: number): SoundDesignPlan => {
  const empty: SoundDesignPlan = {enabled: false, duration, source_gain: 1, layers: [], ducking: 'none', limiter: 'sample_peak_0_95', rationale: 'No optional sound-design plan supplied.'};
  if (value === undefined) return empty;
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new RendererError('Sound-design plan must be an object.');
  const plan = value as Record<string, unknown>;
  if (!exactKeys(plan, ['enabled', 'duration', 'source_gain', 'layers', 'ducking', 'limiter', 'rationale']) || typeof plan.enabled !== 'boolean' || !Array.isArray(plan.layers) || plan.layers.length > 4 || !['speech_sidechain', 'none'].includes(String(plan.ducking)) || plan.limiter !== 'sample_peak_0_95' || typeof plan.rationale !== 'string' || plan.rationale.length > 240) {
    throw new RendererError('Sound-design plan is malformed or exceeds supported limits.');
  }
  if (Math.abs(finiteNumber(plan.duration, 'Sound duration', 0.1, 90) - duration) > 0.001) throw new RendererError('Sound-design duration must match the clip.');
  const source_gain = finiteNumber(plan.source_gain, 'Source gain', 0.5, 1);
  const layers: AudioLayer[] = plan.layers.map((raw) => {
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) throw new RendererError('Sound layer is malformed.');
    const item = raw as Record<string, unknown>;
    if (!exactKeys(item, ['asset_id', 'asset_file', 'role', 'start', 'duration', 'volume', 'fade_in', 'fade_out', 'duck_under_speech', 'rationale']) || typeof item.asset_id !== 'string' || !/^[0-9a-f]{32}$/.test(item.asset_id) || typeof item.asset_file !== 'string' || !/^assets\/[0-9a-f]{32}\.(mp3|wav|m4a|aac|flac|ogg)$/.test(item.asset_file) || !item.asset_file.startsWith(`assets/${item.asset_id}.`) || !['music', 'ambience', 'sfx'].includes(String(item.role)) || typeof item.duck_under_speech !== 'boolean' || typeof item.rationale !== 'string' || item.rationale.length > 160) {
      throw new RendererError('Sound layer contains unsupported values.');
    }
    const start = finiteNumber(item.start, 'Sound start', 0, duration);
    const length = finiteNumber(item.duration, 'Sound duration', 0.01, duration);
    const volume = finiteNumber(item.volume, 'Sound volume', 0.0001, 0.35);
    const fade_in = finiteNumber(item.fade_in, 'Sound fade-in', 0, 5);
    const fade_out = finiteNumber(item.fade_out, 'Sound fade-out', 0, 5);
    if (start + length > duration + 0.001 || fade_in > length || fade_out > length) throw new RendererError('Sound layer timing exceeds supported bounds.');
    return {...item, start, duration: length, volume, fade_in, fade_out} as AudioLayer;
  });
  if (!plan.enabled && layers.length > 0 || new Set(layers.map((layer) => layer.asset_id)).size !== layers.length) throw new RendererError('Sound-design layer state is inconsistent.');
  return {enabled: plan.enabled, duration, source_gain, layers, ducking: plan.ducking as SoundDesignPlan['ducking'], limiter: 'sample_peak_0_95', rationale: plan.rationale};
};

const parsePlan = (value: unknown): RenderPlan => {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new RendererError('Render plan must be a JSON object.');
  const plan = value as Record<string, unknown>;
  if (Object.keys(plan).some((key) => !['schema_version', 'configuration', 'source_start_seconds', 'duration_seconds', 'fps', 'captions', 'broll_plan', 'sound_design_plan'].includes(key))) {
    throw new RendererError('Render plan contains unsupported fields.');
  }
  if (plan.schema_version !== 1) throw new RendererError('Only render plan schema version 1 is supported.');
  const configuration = validateEditingConfiguration(plan.configuration);
  if (configuration.aspect_ratio !== '9:16') throw new RendererError('The initial composition supports only 9:16 output.');
  const sourceStart = finiteNumber(plan.source_start_seconds, 'Source start time', 0, 86_400);
  const duration = finiteNumber(plan.duration_seconds, 'Render duration', 0.1, 90);
  if (sourceStart + duration > 86_400) throw new RendererError('Clip range exceeds the supported source bound.');
  if (![24, 30, 60].includes(Number(plan.fps))) throw new RendererError('Frame rate must be 24, 30, or 60 fps.');
  return {
    schema_version: 1,
    configuration,
    source_start_seconds: sourceStart,
    duration_seconds: duration,
    fps: Number(plan.fps) as RenderPlan['fps'],
    captions: parseCueData(plan.captions, duration),
    broll_plan: parseBrollPlan(plan.broll_plan, duration),
    sound_design_plan: parseSoundDesignPlan(plan.sound_design_plan, duration),
  };
};

const runProbe = (path: string): Record<string, unknown> => {
  const result = spawnSync('ffprobe', ['-v', 'error', '-show_format', '-show_streams', '-of', 'json', path], {
    encoding: 'utf8', timeout: 15_000, maxBuffer: 2 * 1024 * 1024, windowsHide: true,
  });
  if (result.error || result.status !== 0) throw new RendererError('FFprobe could not validate the input or output media.');
  try { return JSON.parse(result.stdout) as Record<string, unknown>; }
  catch { throw new RendererError('FFprobe returned invalid media metadata.'); }
};

const videoFacts = (probe: Record<string, unknown>) => {
  const format = probe.format as Record<string, unknown> | undefined;
  const streams = Array.isArray(probe.streams) ? probe.streams as Array<Record<string, unknown>> : [];
  const video = streams.find((stream) => stream.codec_type === 'video');
  if (!video) throw new RendererError('Input must contain a video stream.');
  const duration = Number(format?.duration ?? video.duration);
  if (!Number.isFinite(duration) || duration <= 0) throw new RendererError('Input duration is unavailable or invalid.');
  return {duration, hasAudio: streams.some((stream) => stream.codec_type === 'audio')};
};

const getProvisionedBrowser = async (): Promise<string> => {
  let platformDirectory: string;
  let executable: string;
  if (process.platform === 'win32' && process.arch === 'x64') {
    platformDirectory = 'win64';
    executable = join('chrome-headless-shell-win64', 'chrome-headless-shell.exe');
  } else if (process.platform === 'linux' && process.arch === 'x64') {
    platformDirectory = 'linux64';
    executable = join('chrome-headless-shell-linux64', 'chrome-headless-shell');
  } else if (process.platform === 'linux' && process.arch === 'arm64') {
    platformDirectory = 'linux-arm64';
    executable = join('chrome-headless-shell-linux-arm64', 'chrome-headless-shell');
  } else if (process.platform === 'darwin' && process.arch === 'arm64') {
    platformDirectory = 'mac-arm64';
    executable = join('chrome-headless-shell-mac-arm64', 'chrome-headless-shell');
  } else if (process.platform === 'darwin' && process.arch === 'x64') {
    platformDirectory = 'mac-x64';
    executable = join('chrome-headless-shell-mac-x64', 'chrome-headless-shell');
  } else {
    throw new RendererError('No pinned Remotion browser build is configured for this operating system.');
  }
  const browserPath = join(RENDERER_ROOT, 'node_modules', '.remotion', 'chrome-headless-shell', REMOTION_BROWSER_VERSION, platformDirectory, executable);
  if (!(await stat(browserPath).then((info) => info.isFile()).catch(() => false))) {
    throw new RendererError('The pinned Remotion browser is missing. Run npm run browser:ensure before rendering.');
  }
  return browserPath;
};

const writeWorkerPayload = async (jobDir: string, input: string, partialOutput: string, plan: RenderPlan, workerToken: string, cancelFile?: string): Promise<string> => {
  const payloadPath = join(jobDir, 'worker-input.json');
  await writeFile(payloadPath, JSON.stringify({input, partialOutput, plan, workerToken, cancelFile}), {flag: 'wx'});
  return payloadPath;
};

const boundedRender = async (workerInput: string, partialOutput: string, workerToken: string, cancellationFile?: string): Promise<void> => {
  const worker = spawn(process.execPath, [fileURLToPath(import.meta.url), '--worker', workerInput, workerToken], {
    cwd: RENDERER_ROOT, shell: false, detached: process.platform !== 'win32', windowsHide: true,
    env: {...process.env, CLIPFORGE_RENDER_WORKER_TOKEN: workerToken}, stdio: ['ignore', 'ignore', 'pipe'],
  });
  let diagnostics = '';
  worker.stderr?.setEncoding('utf8');
  worker.stderr?.on('data', (chunk: string) => { diagnostics = `${diagnostics}${chunk}`.slice(-MAX_DIAGNOSTIC_BYTES); });
  worker.stderr?.resume();
  worker.stderr?.resume();
  await new Promise<void>((resolvePromise, rejectPromise) => {
    let done = false;
    let requestedStop: Error | undefined;
    let forceKill: NodeJS.Timeout | undefined;
    let cancellationPoll: NodeJS.Timeout | undefined;
    const finish = (error?: Error) => {
      if (done) return;
      done = true;
      clearInterval(poll);
      if (cancellationPoll) clearInterval(cancellationPoll);
      clearTimeout(timeout);
      if (forceKill) clearTimeout(forceKill);
      process.removeListener('SIGINT', onInterrupt);
      process.removeListener('SIGTERM', onTerminate);
      if (process.platform === 'win32') process.removeListener('SIGBREAK', onTerminate);
      if (error) rejectPromise(error); else resolvePromise();
    };
    const terminateWorkerTree = () => {
      if (!worker.pid) return;
      if (process.platform === 'win32') {
        spawn('taskkill.exe', ['/PID', String(worker.pid), '/T', '/F'], {windowsHide: true, stdio: 'ignore'});
        return;
      }
      try { process.kill(-worker.pid, 'SIGTERM'); }
      catch { worker.kill('SIGTERM'); }
      forceKill = setTimeout(() => {
        try { process.kill(-worker.pid!, 'SIGKILL'); }
        catch { worker.kill('SIGKILL'); }
      }, 5_000);
    };
    const requestStop = (error: Error, terminateWorker = true) => {
      if (requestedStop) return;
      requestedStop = error;
      if (terminateWorker) terminateWorkerTree();
    };
    const onInterrupt = () => requestStop(new RendererError('Render cancelled by interrupt signal.', 3));
    const onTerminate = () => requestStop(new RendererError('Render cancelled by termination signal.', 3));
    const poll = setInterval(async () => {
      try {
        const size = (await stat(partialOutput)).size;
        if (size > OUTPUT_CAP_BYTES) {
          requestStop(new RendererError('Render exceeded the 512 MiB output limit.'));
        }
      } catch (error) {
        if ((error as NodeJS.ErrnoException).code !== 'ENOENT') {
          requestStop(new RendererError('Unable to monitor the temporary render output.'));
        }
      }
    }, SIZE_POLL_MS);
    const timeout = setTimeout(() => {
      requestStop(new RendererError('Render exceeded the 300-second time limit.', 3));
    }, RENDER_TIMEOUT_MS);
    if (cancellationFile) {
      cancellationPoll = setInterval(async () => {
        const info = await lstat(cancellationFile).catch(() => null);
        if (info?.isFile() && !info.isSymbolicLink()) {
          requestStop(new RendererError('Render cancelled by the application.', 3), false);
        }
      }, 100);
    }
    process.once('SIGINT', onInterrupt);
    process.once('SIGTERM', onTerminate);
    // Python sends CTRL_BREAK_EVENT to the dedicated Windows process group so
    // this parent can terminate the worker and release the renderer lock.
    if (process.platform === 'win32') process.once('SIGBREAK', onTerminate);
    worker.once('error', () => finish(new RendererError('Could not start the isolated Remotion render worker.')));
    worker.once('exit', (code, signal) => {
      if (requestedStop) finish(requestedStop);
      else if (code === 0) finish();
      else finish(new RendererError(`Remotion render worker failed${signal ? ` (${signal})` : ''}: ${sanitizeDiagnostic(diagnostics.trim().slice(-2_000)) || 'check the browser, FFmpeg, codecs, and input media.'}`, 4));
    });
  });
};

const lockWorkspace = async (): Promise<string> => {
  await mkdir(WORKSPACE, {recursive: true});
  const token = randomUUID();
  try {
    const handle = await open(LOCK, 'wx');
    await handle.writeFile(token);
    await handle.close();
  } catch {
    throw new RendererError('Another renderer process is active, or a stale renderer lock requires manual review.', 3);
  }
  return token;
};

const releaseWorkspace = async (token: string): Promise<void> => {
  try {
    if ((await readFile(LOCK, 'utf8')) === token) await unlink(LOCK);
  } catch { /* Preserve the render result if lock cleanup is unavailable. */ }
};

const parseArgs = (args: string[]) => {
  const values = new Map<string, string>();
  for (let index = 0; index < args.length; index += 1) {
    const key = args[index];
    const value = args[index + 1];
    if (!key?.startsWith('--') || values.has(key) || !value || value.startsWith('--')) {
      throw new RendererError('Expected --input, --plan, and --output path arguments.');
    }
    values.set(key, value);
    index += 1;
  }
  if ((values.size !== 3 && values.size !== 4) || !values.has('--input') || !values.has('--plan') || !values.has('--output') || [...values.keys()].some((key) => !['--input', '--plan', '--output', '--cancel-file'].includes(key))) {
    throw new RendererError('Expected --input, --plan, --output, and an optional managed --cancel-file path.');
  }
  return {input: values.get('--input')!, plan: values.get('--plan')!, output: values.get('--output')!, cancelFile: values.get('--cancel-file')};
};

const renderWorker = async (payloadPath: string, suppliedToken: string): Promise<void> => {
  if (!suppliedToken || suppliedToken !== process.env.CLIPFORGE_RENDER_WORKER_TOKEN) {
    throw new RendererError('Internal render worker authentication failed.');
  }
  const resolved = await realpath(payloadPath);
  if (!ensureInside(JOBS, resolved)) throw new RendererError('Internal render payload escaped its managed job directory.');
  const jobParts = relative(JOBS, resolved).split(sep);
  if (jobParts.length !== 2 || !/^[0-9a-f-]{36}$/.test(jobParts[0] ?? '') || jobParts[1] !== 'worker-input.json') {
    throw new RendererError('Internal render payload is not in a renderer-created job directory.');
  }
  const payloadInfo = await lstat(payloadPath).catch(() => null);
  if (!payloadInfo?.isFile() || payloadInfo.isSymbolicLink()) throw new RendererError('Internal render payload must be a regular job file.');
  const payload = JSON.parse(await readFile(resolved, 'utf8')) as {input: string; partialOutput: string; plan: RenderPlan; workerToken: string; cancelFile?: string};
  if (payload.workerToken !== suppliedToken) throw new RendererError('Internal render worker payload authentication failed.');
  if (!payload || typeof payload.input !== 'string' || typeof payload.partialOutput !== 'string') {
    throw new RendererError('Internal render payload is malformed.');
  }
  const inputPath = await realpath(payload.input).catch(() => { throw new RendererError('Internal render input is unavailable.'); });
  const inputInfo = await lstat(payload.input).catch(() => null);
  if (!ensureInside(INPUTS, inputPath) || !inputInfo?.isFile() || inputInfo.isSymbolicLink()) {
    throw new RendererError('Internal render input is outside its managed workspace.');
  }
  const partialOutput = resolve(payload.partialOutput);
  const outputParent = await realpath(dirname(partialOutput)).catch(() => { throw new RendererError('Internal output workspace is unavailable.'); });
  if (outputParent !== OUTPUTS || !/^\.[0-9a-f-]{36}\.partial\.mp4$/.test(basename(partialOutput))) {
    throw new RendererError('Internal temporary output is outside its managed workspace.');
  }
  const plan = parsePlan(payload.plan);
  const cancellationFile = payload.cancelFile ? resolve(WORKSPACE, payload.cancelFile) : undefined;
  if (cancellationFile && !ensureInside(WORKSPACE, cancellationFile)) throw new RendererError('Cancellation marker escaped its managed workspace.');
  const {cancelSignal, cancel} = makeCancelSignal();
  let cancellationRequested = false;
  const cancellationPoll = cancellationFile ? setInterval(async () => {
    const info = await lstat(cancellationFile).catch(() => null);
    if (info?.isFile() && !info.isSymbolicLink()) {
      cancellationRequested = true;
      cancel();
    }
  }, 100) : undefined;
  cancellationPoll?.unref();
  const throwIfCancelled = () => {
    if (cancellationRequested) throw new RendererError('Render cancelled by the application.', 3);
  };
  throwIfCancelled();
  const browserExecutable = await getProvisionedBrowser();
  throwIfCancelled();
  const jobDir = dirname(resolved);
  const bundleDir = join(jobDir, 'bundle');
  const serveUrl = await bundle({
    entryPoint: ENTRY,
    publicDir: resolve(RENDERER_ROOT, 'public'),
    outDir: bundleDir,
    webpackOverride: (configuration) => ({
      ...configuration,
      resolve: {
        ...configuration.resolve,
        extensionAlias: {...configuration.resolve?.extensionAlias, '.js': ['.tsx', '.ts', '.js']},
      },
    }),
  });
  throwIfCancelled();
  try {
    await mkdir(join(bundleDir, 'public'), {recursive: true});
    await link(inputPath, join(bundleDir, 'public', 'source.mp4'));
    const renderAssets = [
      ...plan.broll_plan.placements.map((placement) => placement.asset_file),
      ...plan.sound_design_plan.layers.map((layer) => layer.asset_file),
    ];
    for (const assetName of new Set(renderAssets)) {
      const stagedPath = resolve(dirname(inputPath), assetName);
      const stagedRealPath = await realpath(stagedPath).catch(() => { throw new RendererError('A staged local asset is unavailable.'); });
      const stagedInfo = await lstat(stagedPath).catch(() => null);
      if (!ensureInside(dirname(inputPath), stagedRealPath) || !stagedInfo?.isFile() || stagedInfo.isSymbolicLink()) {
        throw new RendererError('A staged local asset escaped its managed input folder.');
      }
      const publicPath = resolve(bundleDir, 'public', assetName);
      if (!ensureInside(join(bundleDir, 'public'), publicPath)) throw new RendererError('A staged local asset path is unsafe.');
      await mkdir(dirname(publicPath), {recursive: true});
      await link(stagedRealPath, publicPath);
    }
  } catch {
    throw new RendererError('Could not stage the validated render assets into the isolated renderer bundle.');
  }
  throwIfCancelled();
  const {source_start_seconds: sourceStartSeconds, ...renderPlan} = plan;
  const props: CompositionProps = {
    ...renderPlan,
    sourceStartSeconds,
    sourceAsset: 'source.mp4',
    width: 720,
    height: 1280,
  };
  const composition = await selectComposition({serveUrl, id: 'ClipForgePodcastVertical', inputProps: props});
  throwIfCancelled();
  try {
    await renderMedia({
    composition,
    serveUrl,
    codec: 'h264',
    pixelFormat: 'yuv420p',
    crf: 26,
    x264Preset: 'ultrafast',
    concurrency: 1,
    offthreadVideoThreads: 1,
    overwrite: false,
    outputLocation: partialOutput,
    inputProps: props,
    browserExecutable,
    logLevel: 'error',
    timeoutInMilliseconds: 30_000,
    offthreadVideoCacheSizeInBytes: OFFTHREAD_CACHE_BYTES,
      cancelSignal,
    });
  } catch (error) {
    if (cancellationRequested) throw new RendererError('Render cancelled by the application.', 3);
    throw error;
  } finally {
    if (cancellationPoll) clearInterval(cancellationPoll);
  }
};

const executeCli = async (): Promise<void> => {
  const args = process.argv.slice(2);
  if (args[0] === '--worker') {
    if (args.length !== 3) throw new RendererError('Invalid internal worker invocation.');
    const workerPayload = args[1];
    const workerToken = args[2];
    if (!workerPayload || !workerToken) throw new RendererError('Invalid internal worker invocation.');
    await renderWorker(workerPayload, workerToken);
    return;
  }

  const parsed = parseArgs(args);
  await Promise.all([mkdir(INPUTS, {recursive: true}), mkdir(PLANS, {recursive: true}), mkdir(OUTPUTS, {recursive: true}), mkdir(JOBS, {recursive: true})]);
  const inputPath = await resolveManagedFile(INPUTS, parsed.input, true);
  const planPath = await resolveManagedFile(PLANS, parsed.plan, true);
  const outputPath = await resolveManagedFile(OUTPUTS, parsed.output, false);
  const cancellationFile = parsed.cancelFile ? await resolveManagedFile(WORKSPACE, parsed.cancelFile, false) : undefined;
  if (extname(outputPath).toLowerCase() !== '.mp4') throw new RendererError('Output filename must use the .mp4 extension.');
  const outputName = basename(outputPath);
  if (outputName.startsWith('.') || outputName.includes('.partial')) throw new RendererError('Output filename is reserved for renderer temporary files.');
  if (await stat(outputPath).then(() => true).catch(() => false)) throw new RendererError('Output file already exists; renderer never overwrites outputs.');
  if ((await stat(planPath)).size > MAX_PLAN_BYTES) throw new RendererError('Render plan exceeds the 4 MiB input limit.');
  const plan = parsePlan(JSON.parse(await readFile(planPath, 'utf8')));
  const sourceFacts = videoFacts(runProbe(inputPath));
  if (plan.source_start_seconds + plan.duration_seconds > sourceFacts.duration + 0.05) throw new RendererError('Clip range extends beyond the input duration.');

  const token = await lockWorkspace();
  const jobDir = join(JOBS, randomUUID());
  const partialOutput = join(OUTPUTS, `.${randomUUID()}.partial.mp4`);
  try {
    await mkdir(jobDir, {recursive: false});
    const workerToken = randomUUID();
    const workerPayload = await writeWorkerPayload(jobDir, inputPath, partialOutput, plan, workerToken, cancellationFile);
    await boundedRender(workerPayload, partialOutput, workerToken, cancellationFile);
    if ((await stat(partialOutput).catch(() => null)) === null) throw new RendererError('Renderer exited without producing an output file.', 4);
    if ((await stat(partialOutput)).size <= 0) throw new RendererError('Renderer produced an empty output file.', 4);
    if ((await stat(partialOutput)).size > OUTPUT_CAP_BYTES) throw new RendererError('Render exceeded the 512 MiB output limit.', 4);
    const outputProbe = runProbe(partialOutput);
    const outputFacts = videoFacts(outputProbe);
    const outputStreams = outputProbe.streams as Array<Record<string, unknown>>;
    const outputVideo = outputStreams.find((stream) => stream.codec_type === 'video')!;
    const frameRateParts = String(outputVideo.avg_frame_rate ?? '').split('/').map(Number);
    const measuredFps = frameRateParts.length === 2 && frameRateParts[1] ? frameRateParts[0]! / frameRateParts[1] : Number.NaN;
    const expectedDuration = Math.round(plan.duration_seconds * plan.fps) / plan.fps;
    if (Number(outputVideo.width) !== 720 || Number(outputVideo.height) !== 1280) throw new RendererError('Rendered output did not match 720x1280.');
    if (!Number.isFinite(measuredFps) || Math.abs(measuredFps - plan.fps) > 0.01) throw new RendererError('Rendered output frame rate did not match the plan.');
    if (Math.abs(outputFacts.duration - expectedDuration) > Math.max(0.12, 1 / plan.fps)) throw new RendererError('Rendered output duration did not match the plan.');
    const hasOutputAudio = outputStreams.some((stream) => stream.codec_type === 'audio');
    if (sourceFacts.hasAudio && !hasOutputAudio) throw new RendererError('Source audio was not preserved in the rendered output.');
    try { await link(partialOutput, outputPath); }
    catch { throw new RendererError('Could not publish output without overwriting an existing file.'); }
    await unlink(partialOutput);
    process.stdout.write(JSON.stringify({status: 'completed', output: relative(WORKSPACE, outputPath).split(sep).join('/'), width: 720, height: 1280, fps: plan.fps, duration_seconds: outputFacts.duration, audio_preserved: sourceFacts.hasAudio}) + '\n');
  } finally {
    await rm(jobDir, {recursive: true, force: true});
    await rm(partialOutput, {force: true});
    await releaseWorkspace(token);
  }
};

void executeCli().catch((error: unknown) => {
  const message = error instanceof RendererError ? error.message : sanitizeDiagnostic(error instanceof Error ? error.message : 'Remotion rendering failed. Check the browser, FFmpeg, codecs, and input media.');
  process.stderr.write(`${message}\n`);
  process.exitCode = error instanceof RendererError ? error.exitCode : 4;
});
