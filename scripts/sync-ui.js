// Replaces src/ with the shared web UI from the Mac mini's working tree (not git: some of it is
// uncommitted there). src/ is a copy: change the UI on the Mac, never here.
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const remote = process.env.SPOTIFY_SORTER_UI ?? 'mac-mini:GitHub/SuperHub/iOS-Super-App/Services/SpotifySorter/web/src';
const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const target = path.join(root, 'src');
const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'spotify-sorter-ui-'));

try {
  const copy = spawnSync('scp', ['-r', '-q', remote, path.join(temp, 'src')], { stdio: 'inherit' });
  if (copy.status !== 0) throw new Error(`scp from ${remote} failed; src/ is unchanged`);
  for (const needed of ['main.tsx', 'App.tsx', 'api.ts']) {
    if (!fs.existsSync(path.join(temp, 'src', needed))) {
      throw new Error(`${remote} has no ${needed}; src/ is unchanged`);
    }
  }
  fs.rmSync(target, { recursive: true, force: true });
  fs.cpSync(path.join(temp, 'src'), target, { recursive: true });
  console.log(`src/ replaced with ${remote}. Check "git diff --stat src", then "npm run typecheck".`);
} catch (e) {
  console.error(e.message);
  process.exitCode = 1;
} finally {
  fs.rmSync(temp, { recursive: true, force: true });
}
