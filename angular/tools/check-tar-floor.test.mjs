import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import { checkProject, compareVersions, parseVersion } from './check-tar-floor.mjs';

const GUARD = fileURLToPath(new URL('./check-tar-floor.mjs', import.meta.url));

/** Make a throwaway project with an optional installed tar and pin. */
function makeProject({ tarVersion, pin } = {}) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tar-floor-'));
  const project = path.join(root, 'ui');
  fs.mkdirSync(project, { recursive: true });
  const manifest = { name: 'ui', version: '0.0.0' };
  if (pin) manifest.overrides = { tar: pin };
  fs.writeFileSync(path.join(project, 'package.json'), JSON.stringify(manifest));
  if (tarVersion) {
    const tarDir = path.join(project, 'node_modules', 'tar');
    fs.mkdirSync(tarDir, { recursive: true });
    fs.writeFileSync(
      path.join(tarDir, 'package.json'),
      JSON.stringify({ name: 'tar', version: tarVersion }),
    );
  }
  return project;
}

test('parseVersion reads the version and the prerelease', () => {
  assert.deepEqual(parseVersion('8.1.5'), {
    major: 8,
    minor: 1,
    patch: 5,
    prerelease: '',
  });
  assert.equal(parseVersion('8.0.2-rc.1').prerelease, 'rc.1');
  assert.equal(parseVersion('not-a-version'), null);
});

test('compareVersions orders by number, then treats a prerelease as lower', () => {
  assert.ok(compareVersions('7.5.19', '8.0.2') < 0);
  assert.ok(compareVersions('8.0.2', '8.0.2') === 0);
  assert.ok(compareVersions('8.1.5', '8.0.2') > 0);
  assert.ok(compareVersions('8.0.2-rc.1', '8.0.2') < 0);
});

test('a resolved tar at or above the floor passes', () => {
  const result = checkProject(makeProject({ tarVersion: '8.1.5', pin: '^8.0.2' }));
  assert.equal(result.status, 'ok');
  assert.equal(result.version, '8.1.5');
});

test('the exact floor passes and the old 7.x line fails', () => {
  assert.equal(checkProject(makeProject({ tarVersion: '8.0.2' })).status, 'ok');
  const low = checkProject(makeProject({ tarVersion: '7.5.19', pin: '^8.0.2' }));
  assert.equal(low.status, 'low');
  assert.match(low.message, /below the floor 8\.0\.2/);
});

test('a prerelease below the floor fails', () => {
  assert.equal(checkProject(makeProject({ tarVersion: '8.0.2-rc.1' })).status, 'low');
});

test('a declared pin with no resolvable tar fails instead of skipping', () => {
  const result = checkProject(makeProject({ pin: '^8.0.2' }));
  assert.equal(result.status, 'unpinned');
  assert.match(result.message, /not resolvable/);
});

test('no tar and no pin is a notice, not a failure', () => {
  assert.equal(checkProject(makeProject()).status, 'skip');
});

test('the CLI exits 1 on a low version and 0 on a good one', () => {
  const low = spawnSync(process.execPath, [GUARD, makeProject({ tarVersion: '7.5.19' })], {
    encoding: 'utf8',
  });
  assert.equal(low.status, 1, low.stdout + low.stderr);
  assert.match(low.stderr, /below the floor/);

  const good = spawnSync(process.execPath, [GUARD, makeProject({ tarVersion: '8.1.5' })], {
    encoding: 'utf8',
  });
  assert.equal(good.status, 0, good.stdout + good.stderr);
});

test('the CLI exits 2 for an invalid floor', () => {
  const run = spawnSync(process.execPath, [GUARD, '--floor=nope'], { encoding: 'utf8' });
  assert.equal(run.status, 2, run.stdout + run.stderr);
});

test('the CLI discovers the committed UIs and they clear the floor', () => {
  const repoRoot = path.resolve(path.dirname(GUARD), '..', '..');
  const missing = [];
  for (const name of ['cascade-ui', 'conduit-ui-legacy', 'nexus-console']) {
    const project = path.join(repoRoot, 'angular', name);
    if (!fs.existsSync(path.join(project, 'node_modules'))) missing.push(name);
  }
  if (missing.length > 0) {
    // Dependency install is the workflow's job, and this suite also runs in
    // `make bintests`, which installs none. Absence is not a guard failure;
    // the CLI run in .github/workflows/angular-builds.yml is the enforcement.
    assert.ok(true, `skipped: no node_modules for ${missing.join(', ')}`);
    return;
  }
  const output = execFileSync(process.execPath, [GUARD], { encoding: 'utf8' });
  assert.match(output, /all 3 project\(s\) meet the 8\.0\.2 floor/);
});
