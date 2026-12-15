import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import {createHash} from 'node:crypto';
import {copyFile, mkdir, readFile, readdir, rm, writeFile} from 'node:fs/promises';
import {relative, resolve} from 'node:path';
import {fileURLToPath} from 'node:url';

const renderer = resolve(fileURLToPath(new URL('..', import.meta.url)));
const backend = resolve(renderer, '..', 'backend');
const workspace = resolve(renderer, 'workspace');
const plans = resolve(workspace, 'plans');
const inputs = resolve(workspace, 'inputs');
const outputs = resolve(workspace, 'outputs');
const python = process.env.CLIPFORGE_PYTHON ?? resolve(backend, '.venv', 'Scripts', 'python.exe');
const ffmpeg = (args, timeout = 60_000) => {
  const result = spawnSync('ffmpeg', args, {encoding: 'utf8', timeout, windowsHide: true, maxBuffer: 2 * 1024 * 1024});
  if (result.error || result.status !== 0) throw new Error(`Synthetic FFmpeg fixture failed: ${result.stderr?.slice(-1000) ?? result.error?.message}`);
  return result.stdout;
};
const run = (command, args, options = {}) => {
  const result = spawnSync(command, args, {cwd: renderer, encoding: 'utf8', timeout: 330_000, windowsHide: true, maxBuffer: 2 * 1024 * 1024, ...options});
  return {status: result.status, stdout: result.stdout ?? '', stderr: result.stderr ?? '', error: result.error};
};
const fingerprint = (file) => createHash('sha256').update(file).digest('hex');
const captureCaptionRegion = (file) => {
  const result = spawnSync('ffmpeg', ['-y', '-v', 'error', '-ss', '1', '-i', file, '-vf', 'crop=600:250:60:900,format=rgb24', '-frames:v', '1', '-f', 'rawvideo', '-'], {timeout: 30_000, windowsHide: true, maxBuffer: 2 * 1024 * 1024});
  if (result.error || result.status !== 0 || !Buffer.isBuffer(result.stdout)) throw new Error('Could not inspect the rendered caption region.');
  return result.stdout;
};
const captureRegion = (file, seek, crop) => {
  const result = spawnSync('ffmpeg', ['-y', '-v', 'error', '-ss', String(seek), '-i', file, '-vf', `crop=${crop},format=rgb24`, '-frames:v', '1', '-f', 'rawvideo', '-'], {timeout: 30_000, windowsHide: true, maxBuffer: 2 * 1024 * 1024});
  if (result.error || result.status !== 0 || !Buffer.isBuffer(result.stdout)) throw new Error('Could not inspect a synthetic visual treatment.');
  return result.stdout;
};

await Promise.all([mkdir(plans, {recursive: true}), mkdir(inputs, {recursive: true}), mkdir(outputs, {recursive: true})]);
const inputFile = resolve(inputs, 'batch3-synthetic.mp4');
const brollFile = resolve(inputs, 'assets', 'eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee.mp4');
const corruptFile = resolve(inputs, 'batch3-corrupt.mp4');
const outputA = resolve(outputs, 'batch3-minimal.mp4');
const outputB = resolve(outputs, 'batch3-kinetic.mp4');
const outputC = resolve(outputs, 'batch5-hybrid-broll.mp4');
const outputD = resolve(outputs, 'batch5-timeline-graphic.mp4');
const planAPath = resolve(plans, 'batch3-minimal.json');
const planBPath = resolve(plans, 'batch3-kinetic.json');
const planCPath = resolve(plans, 'batch5-hybrid-broll.json');
try {
const fixturePy = [
  'import json',
  'from app.services.editing_configuration import configuration_for_variant',
  'plans = [',
  '  {"schema_version": 1, "configuration": configuration_for_variant("editorial_classic").model_dump(mode="json"), "source_start_seconds": 0, "duration_seconds": 3, "fps": 30, "captions": [{"text": "Synthetic captions stay in the safe area", "start": 0.4, "end": 2.7, "words": [{"text": "Synthetic", "start": 0.4, "end": 0.8}, {"text": "captions", "start": 0.8, "end": 1.2, "keyword": True}, {"text": "stay", "start": 1.2, "end": 1.5}, {"text": "in", "start": 1.5, "end": 1.7}, {"text": "the", "start": 1.7, "end": 1.9}, {"text": "safe", "start": 1.9, "end": 2.3}, {"text": "area", "start": 2.3, "end": 2.7}]}]},',
  '  {"schema_version": 1, "configuration": configuration_for_variant("kinetic_punchy").model_dump(mode="json"), "source_start_seconds": 0, "duration_seconds": 3, "fps": 30, "captions": [{"text": "Synthetic captions stay in the safe area", "start": 0.4, "end": 2.7, "words": [{"text": "Synthetic", "start": 0.4, "end": 0.8}, {"text": "captions", "start": 0.8, "end": 1.2, "keyword": True}, {"text": "stay", "start": 1.2, "end": 1.5}, {"text": "in", "start": 1.5, "end": 1.7}, {"text": "the", "start": 1.7, "end": 1.9}, {"text": "safe", "start": 1.9, "end": 2.3}, {"text": "area", "start": 2.3, "end": 2.7}]}]},',
  ']',
  'print(json.dumps(plans, ensure_ascii=False))',
].join('\n');
const planResult = run(python, ['-c', fixturePy], {cwd: backend});
if (planResult.status !== 0) throw new Error(`Could not create Batch 2 synthetic render plans: ${planResult.stderr}`);
const [planA, planB] = JSON.parse(planResult.stdout);
await Promise.all([writeFile(planAPath, JSON.stringify(planA)), writeFile(planBPath, JSON.stringify(planB))]);
ffmpeg(['-y', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=0x101215:size=360x640:rate=30:duration=3', '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000:duration=3', '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-shortest', inputFile]);
  await mkdir(resolve(inputs, 'assets'), {recursive: true});
  ffmpeg(['-y', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=red:size=320x240:rate=24:duration=2', '-an', '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p', brollFile]);

  for (const [plan, output] of [[planAPath, outputA], [planBPath, outputB]]) {
    const result = run(process.execPath, [resolve(renderer, 'dist', 'src', 'cli.js'), '--input', 'batch3-synthetic.mp4', '--plan', relative(plans, plan), '--output', relative(outputs, output)]);
    if (result.status !== 0) throw new Error(`Synthetic render failed (${result.status}): ${result.stderr}`);
  }

  const hybridPlan = {
    ...planA,
    broll_plan: {
      placements: [{asset_id: 'e'.repeat(32), asset_file: `assets/${'e'.repeat(32)}.mp4`, start: 0.35, duration: 1.0, rationale: 'Synthetic approved local footage fixture.', relevance_basis: ['transcript_token_overlap']}],
      motion_graphics: [
        {treatment: 'topic_card', start: 1.55, duration: 0.7, text: 'Synthetic ocean story', rationale: 'Uses supplied synthetic transcript words.', content_source: 'transcript_excerpt'},
        {treatment: 'abstract_shapes', start: 2.35, duration: 0.45, text: '', rationale: 'Registered abstract fallback.', content_source: 'registered_abstract'},
      ], rationale: 'Synthetic hybrid visual fixture.', visual_analysis: 'not_performed',
    },
    sound_design_plan: {enabled: false, duration: 3, source_gain: 1, layers: [], ducking: 'none', limiter: 'sample_peak_0_95', rationale: 'Audio mixing is covered by the backend FFmpeg integration test.'},
  };
  await writeFile(planCPath, JSON.stringify(hybridPlan));
  const hybridResult = run(process.execPath, [resolve(renderer, 'dist', 'src', 'cli.js'), '--input', 'batch3-synthetic.mp4', '--plan', 'batch5-hybrid-broll.json', '--output', 'batch5-hybrid-broll.mp4']);
  if (hybridResult.status !== 0) throw new Error(`Hybrid B-roll render failed (${hybridResult.status}): ${hybridResult.stderr}`);

  const probe = (file) => {
    const result = run('ffprobe', ['-v', 'error', '-show_format', '-show_streams', '-of', 'json', file]);
    if (result.status !== 0) throw new Error(`Output validation failed: ${result.stderr}`);
    return JSON.parse(result.stdout);
  };
  const first = probe(outputA);
  const streams = first.streams;
  const video = streams.find((stream) => stream.codec_type === 'video');
  assert.equal(video.width, 720);
  assert.equal(video.height, 1280);
  assert.equal(video.avg_frame_rate, '30/1');
  assert.ok(streams.some((stream) => stream.codec_type === 'audio'), 'source audio should be preserved');
  assert.ok(Math.abs(Number(first.format.duration) - 3) <= 0.12, 'output duration should be three seconds');
  assert.notEqual(fingerprint(await readFile(outputA)), fingerprint(await readFile(outputB)), 'style variants should render distinct output');
  const captionPixels = captureCaptionRegion(outputB);
  let visibleCaptionPixels = 0;
  let highlightedKeywordPixels = 0;
  for (let index = 0; index < captionPixels.length; index += 3) {
    const red = captionPixels[index];
    const green = captionPixels[index + 1];
    const blue = captionPixels[index + 2];
    if (red > 150 && green > 150 && blue > 150) visibleCaptionPixels += 1;
    if (red < 170 && green > 120 && blue > 120 && green > red * 1.2) highlightedKeywordPixels += 1;
  }
  assert.ok(visibleCaptionPixels > 100, 'caption text should be visible inside the lower safe region');
  assert.ok(highlightedKeywordPixels > 20, 'registered keyword highlighting should produce accent-colored pixels');
  assert.notEqual(fingerprint(captionPixels), fingerprint(captureCaptionRegion(outputA)), 'different registered caption presets should change rendered caption pixels');
  assert.notEqual(fingerprint(await readFile(outputA)), fingerprint(await readFile(outputC)), 'hybrid B-roll and registered graphics should change the render');
  const brollPixels = captureRegion(outputC, 0.9, '500:350:110:260');
  let redPixels = 0;
  for (let index = 0; index < brollPixels.length; index += 3) {
    if (brollPixels[index] > 150 && brollPixels[index + 1] < 100 && brollPixels[index + 2] < 100) redPixels += 1;
  }
  assert.ok(redPixels > 500, 'registered local footage should render inside its bounded picture-in-picture window');
  const graphicPixels = captureRegion(outputC, 1.9, '520:350:100:260');
  let brightGraphicPixels = 0;
  for (let index = 0; index < graphicPixels.length; index += 3) {
    if (graphicPixels[index] > 170 && graphicPixels[index + 1] > 170 && graphicPixels[index + 2] > 170) brightGraphicPixels += 1;
  }
  assert.ok(brightGraphicPixels > 100, 'registered topic card should render visible transcript-sourced content');

  const timelinePlanPath = resolve(plans, 'batch5-timeline-graphic.json');
  await writeFile(timelinePlanPath, JSON.stringify({...hybridPlan, broll_plan: {...hybridPlan.broll_plan, motion_graphics: [{...hybridPlan.broll_plan.motion_graphics[0], treatment: 'timeline'}]}}));
  const timelineRender = run(process.execPath, [resolve(renderer, 'dist', 'src', 'cli.js'), '--input', 'batch3-synthetic.mp4', '--plan', relative(plans, timelinePlanPath), '--output', relative(outputs, outputD)]);
  if (timelineRender.status !== 0) throw new Error(`Registered timeline render failed (${timelineRender.status}): ${timelineRender.stderr}`);
  assert.ok((await readFile(outputD)).length > 0, 'registered transcript-sourced timeline treatment should render');

  const badPlan = resolve(plans, 'batch3-invalid.json');
  const badOutput = resolve(outputs, 'batch3-invalid.mp4');
  await writeFile(badPlan, JSON.stringify({...planA, configuration: {...planA.configuration, style_variant_id: 'unknown_variant'}}));
  const invalidConfig = run(process.execPath, [resolve(renderer, 'dist', 'src', 'cli.js'), '--input', 'batch3-synthetic.mp4', '--plan', 'batch3-invalid.json', '--output', 'batch3-invalid.mp4']);
  assert.notEqual(invalidConfig.status, 0, 'unknown style configuration must fail before rendering');
  assert.equal((await readdir(outputs)).includes('batch3-invalid.mp4'), false, 'invalid plan must not leave a successful-looking output');

  const badVisualPlan = resolve(plans, 'batch5-invalid-visual.json');
  await writeFile(badVisualPlan, JSON.stringify({...hybridPlan, broll_plan: {...hybridPlan.broll_plan, motion_graphics: [{...hybridPlan.broll_plan.motion_graphics[0], treatment: 'execute-javascript'}]}}));
  const invalidVisual = run(process.execPath, [resolve(renderer, 'dist', 'src', 'cli.js'), '--input', 'batch3-synthetic.mp4', '--plan', 'batch5-invalid-visual.json', '--output', 'batch5-invalid-visual.mp4']);
  assert.notEqual(invalidVisual.status, 0, 'unregistered motion graphic IDs must be rejected');
  assert.equal((await readdir(outputs)).includes('batch5-invalid-visual.mp4'), false, 'invalid visual plans must not publish output');
  const badAudioPlan = resolve(plans, 'batch5-invalid-audio.json');
  await writeFile(badAudioPlan, JSON.stringify({...hybridPlan, sound_design_plan: {...hybridPlan.sound_design_plan, enabled: true, layers: [{asset_id: 'f'.repeat(32), asset_file: `assets/${'f'.repeat(32)}.wav`, role: 'music', start: 0, duration: 3, volume: 0.9, fade_in: 0.2, fade_out: 0.5, duck_under_speech: true, rationale: 'invalid gain fixture'}]}}));
  const invalidAudio = run(process.execPath, [resolve(renderer, 'dist', 'src', 'cli.js'), '--input', 'batch3-synthetic.mp4', '--plan', 'batch5-invalid-audio.json', '--output', 'batch5-invalid-audio.mp4']);
  assert.notEqual(invalidAudio.status, 0, 'unsupported audio gain must be rejected');
  assert.equal((await readdir(outputs)).includes('batch5-invalid-audio.mp4'), false, 'invalid audio plans must not publish output');

  const invalidPath = run(process.execPath, [resolve(renderer, 'dist', 'src', 'cli.js'), '--input', '..\\outside.mp4', '--plan', 'batch3-minimal.json', '--output', 'batch3-invalid-path.mp4']);
  assert.notEqual(invalidPath.status, 0, 'paths outside the managed input directory must be rejected');
  const directWorker = run(process.execPath, [resolve(renderer, 'dist', 'src', 'cli.js'), '--worker', 'C:\\Windows\\win.ini']);
  assert.notEqual(directWorker.status, 0, 'the supervised worker must not be invokable through the public CLI boundary');
  await writeFile(corruptFile, 'not a media file');
  const failedRender = run(process.execPath, [resolve(renderer, 'dist', 'src', 'cli.js'), '--input', 'batch3-corrupt.mp4', '--plan', 'batch3-minimal.json', '--output', 'batch3-failed-input.mp4']);
  assert.notEqual(failedRender.status, 0, 'invalid media should fail before a render is published');
  assert.equal((await readdir(outputs)).includes('batch3-failed-input.mp4'), false, 'failed render must not leave a successful-looking output');
  const partials = (await readdir(outputs)).filter((name) => name.includes('.partial'));
  assert.deepEqual(partials, [], 'failed validation/rendering must not leave partial outputs');
  process.stdout.write('Synthetic render verification passed: source audio, captions, hybrid B-roll, transcript-sourced topic card, distinct styles, invalid config/path rejection, and output cleanup.\n');
} finally {
  await Promise.all([rm(inputFile, {force: true}), rm(brollFile, {force: true}), rm(corruptFile, {force: true}), rm(planAPath, {force: true}), rm(planBPath, {force: true}), rm(planCPath, {force: true}), rm(resolve(plans, 'batch3-invalid.json'), {force: true}), rm(resolve(plans, 'batch5-timeline-graphic.json'), {force: true}), rm(resolve(plans, 'batch5-invalid-visual.json'), {force: true}), rm(resolve(plans, 'batch5-invalid-audio.json'), {force: true}), rm(outputA, {force: true}), rm(outputB, {force: true}), rm(outputC, {force: true}), rm(outputD, {force: true}), rm(resolve(outputs, 'batch3-invalid.mp4'), {force: true}), rm(resolve(outputs, 'batch5-invalid-visual.mp4'), {force: true}), rm(resolve(outputs, 'batch5-invalid-audio.mp4'), {force: true}), rm(resolve(outputs, 'batch3-failed-input.mp4'), {force: true}), rm(resolve(workspace, 'debug-render.png'), {force: true})]);
}
