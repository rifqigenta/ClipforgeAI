import {spawnSync} from 'node:child_process';
import {readFile, writeFile} from 'node:fs/promises';
import {resolve} from 'node:path';
import {fileURLToPath} from 'node:url';

const root = resolve(fileURLToPath(new URL('..', import.meta.url)));
const backend = resolve(root, '..', 'backend');
const snapshot = resolve(root, 'src', 'generated', 'editing-contract.json');
const pythonCode = [
  'import json',
  'from app.services.editing_configuration import EditingConfiguration',
  'from app.services.style_registry import STYLE_FAMILIES',
  'payload = {"schema": EditingConfiguration.model_json_schema(), "defaults": EditingConfiguration().model_dump(mode="json"), "styles": [{"family_id": f.id, "variant_ids": [v.id for v in f.variants]} for f in STYLE_FAMILIES]}',
  'print(json.dumps(payload, ensure_ascii=False, indent=2) + "\\n", end="")',
].join('; ');
const candidatePython = process.env.CLIPFORGE_PYTHON;
const venvPython = resolve(backend, '.venv', 'Scripts', 'python.exe');
const python = candidatePython ?? (await import('node:fs')).existsSync(venvPython) ? (candidatePython ?? venvPython) : 'python';
const result = spawnSync(python, ['-c', pythonCode], {cwd: backend, encoding: 'utf8', maxBuffer: 4 * 1024 * 1024});
if (result.error || result.status !== 0) {
  process.stderr.write(result.stderr || result.error?.message || 'Unable to export the backend editing contract.\n');
  process.exit(1);
}

if (process.argv.includes('--write')) {
  await writeFile(snapshot, result.stdout, 'utf8');
  process.stdout.write('Updated renderer contract snapshot from the Batch 2 backend models.\n');
} else {
  const existing = await readFile(snapshot, 'utf8');
  if (existing !== result.stdout) {
    process.stderr.write('Renderer contract snapshot is stale. Run npm run contract:refresh from renderer/.\n');
    process.exit(1);
  }
  process.stdout.write('Renderer contract snapshot matches the Batch 2 backend models.\n');
}
