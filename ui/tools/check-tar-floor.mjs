#!/usr/bin/env node
/**
 * check-tar-floor.mjs — fail when an Angular UI resolves `tar` below the floor.
 *
 * Why this exists: the three Angular UIs pin `tar` through a package.json
 * `overrides` entry because @angular/cli -> pacote -> tar shipped a vulnerable
 * 7.x line (finding 9720e9bb, fixed in #1179). The pin is invisible: nothing
 * imports tar, so a resolved regression to 7.x builds green and no test sees
 * it. This guard reads the version that npm actually installed and compares it
 * with the floor, so the fix cannot silently rot.
 *
 * It is deliberately separate from the build: the build proves the pinned
 * version still works with the CLI and devkit, this proves the pin is in
 * effect. Both run in .github/workflows/angular-builds.yml.
 *
 * A project that declares `overrides.tar` but where tar cannot be resolved is
 * a FAILURE, not a skip: the pin is then not in effect, which is the exact
 * regression this guard exists to catch. A project with no tar and no
 * declared pin is skipped with a notice (there is no vulnerable tar to find).
 *
 * Usage:
 *   node check-tar-floor.mjs [--floor=8.0.2] [PROJECT_DIR ...]
 *
 * With no PROJECT_DIR, every committed Angular CLI project under angular/* is
 * checked. Run it after `npm install`, because it reads node_modules.
 *
 * Exit codes:
 *   0  every resolved tar is at or above the floor (or absent with no pin)
 *   1  a resolved tar is below the floor, or a declared pin is not in effect
 *   2  the check could not run (bad argument, no Angular CLI project found)
 */

import fs from 'node:fs';
import path from 'node:path';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

export const DEFAULT_FLOOR = '8.0.2';

/** Parse a version string into `{ major, minor, patch, prerelease }`. */
export function parseVersion(raw) {
  const match = /^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?$/.exec(String(raw).trim());
  if (!match) return null;
  return {
    major: Number(match[1]),
    minor: Number(match[2]),
    patch: Number(match[3]),
    prerelease: match[4] ?? '',
  };
}

/**
 * Compare two versions: negative when `a < b`, zero when equal, positive when
 * `a > b`. A prerelease sorts before the release with the same numbers, which
 * is what semver requires and what keeps `8.0.2-rc.1` from counting as the fix.
 */
export function compareVersions(a, b) {
  const left = typeof a === 'string' ? parseVersion(a) : a;
  const right = typeof b === 'string' ? parseVersion(b) : b;
  for (const key of ['major', 'minor', 'patch']) {
    if (left[key] !== right[key]) return left[key] - right[key];
  }
  if (left.prerelease === right.prerelease) return 0;
  if (!left.prerelease) return 1;
  if (!right.prerelease) return -1;
  return left.prerelease.localeCompare(right.prerelease);
}

/**
 * Resolve the installed tar for one project directory.
 * Returns `{ version, path }`, or `null` when tar is not in that tree.
 */
export function resolveTar(projectDir) {
  const manifest = path.join(projectDir, 'package.json');
  if (!fs.existsSync(manifest)) {
    throw new Error(`no package.json in ${projectDir}`);
  }
  const require = createRequire(manifest);
  try {
    const manifestPath = require.resolve('tar/package.json');
    const version = JSON.parse(fs.readFileSync(manifestPath, 'utf8')).version;
    return { version, path: manifestPath };
  } catch (error) {
    if (error && error.code === 'MODULE_NOT_FOUND') return null;
    throw error;
  }
}

/**
 * Check one project. Returns a plain result so tests can assert on it without
 * spawning a process:
 *   { name, status: 'ok' | 'low' | 'unpinned' | 'skip', version?, message }
 */
export function checkProject(projectDir, floor = DEFAULT_FLOOR) {
  const name = path.basename(path.resolve(projectDir));
  const manifest = JSON.parse(fs.readFileSync(path.join(projectDir, 'package.json'), 'utf8'));
  const declaredPin = Boolean(manifest.overrides && manifest.overrides.tar);
  const resolved = resolveTar(projectDir);

  if (!resolved) {
    if (declaredPin) {
      return {
        name,
        status: 'unpinned',
        message:
          `declares overrides.tar (${manifest.overrides.tar}) but tar is not resolvable — ` +
          'the pin is not in effect; run npm install in this project',
      };
    }
    return { name, status: 'skip', message: 'no tar in the dependency tree and no pin declared' };
  }

  const floorVersion = parseVersion(floor);
  if (!floorVersion) throw new Error(`invalid floor version: ${floor}`);

  if (compareVersions(resolved.version, floorVersion) < 0) {
    return {
      name,
      status: 'low',
      version: resolved.version,
      message: `resolved tar ${resolved.version} is below the floor ${floor} (${resolved.path})`,
    };
  }

  return {
    name,
    status: 'ok',
    version: resolved.version,
    message: `resolved tar ${resolved.version} >= ${floor}`,
  };
}

/** Every `angular/<name>` directory that is an Angular CLI project. */
export function discoverProjects(repoRoot) {
  const angularDir = path.join(repoRoot, 'angular');
  if (!fs.existsSync(angularDir)) return [];
  return fs
    .readdirSync(angularDir, { withFileTypes: true })
    .filter((entry) => entry.isDirectory())
    .map((entry) => path.join(angularDir, entry.name))
    .filter(
      (dir) =>
        fs.existsSync(path.join(dir, 'angular.json')) &&
        fs.existsSync(path.join(dir, 'package.json')),
    )
    .sort();
}

function main(argv) {
  const args = argv.slice(2);
  let floor = DEFAULT_FLOOR;
  const dirs = [];
  for (const arg of args) {
    if (arg === '--help' || arg === '-h') {
      console.log('usage: node check-tar-floor.mjs [--floor=8.0.2] [PROJECT_DIR ...]');
      return 0;
    }
    if (arg.startsWith('--floor=')) {
      floor = arg.slice('--floor='.length);
      continue;
    }
    if (arg.startsWith('-')) {
      console.error(`check-tar-floor: unknown option ${arg}`);
      return 2;
    }
    dirs.push(arg);
  }

  if (!parseVersion(floor)) {
    console.error(`check-tar-floor: invalid floor version ${JSON.stringify(floor)}`);
    return 2;
  }

  const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..');
  const projects = dirs.length > 0 ? dirs.map((dir) => path.resolve(dir)) : discoverProjects(repoRoot);
  if (projects.length === 0) {
    console.error('check-tar-floor: no Angular CLI project found under angular/*');
    return 2;
  }

  let failed = 0;
  for (const project of projects) {
    let result;
    try {
      result = checkProject(project, floor);
    } catch (error) {
      console.error(`::error::check-tar-floor: ${project}: ${error.message}`);
      failed += 1;
      continue;
    }
    const level = result.status === 'ok' || result.status === 'skip' ? 'ok' : 'error';
    const line = `check-tar-floor: ${result.name}: ${result.message}`;
    if (level === 'ok') {
      console.log(line);
    } else {
      console.error(`::error::${line}`);
      failed += 1;
    }
  }

  if (failed > 0) {
    console.error(
      `check-tar-floor: ${failed} of ${projects.length} project(s) failed the ${floor} floor`,
    );
    return 1;
  }
  console.log(`check-tar-floor: all ${projects.length} project(s) meet the ${floor} floor`);
  return 0;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  try {
    process.exitCode = main(process.argv);
  } catch (error) {
    console.error(`::error::check-tar-floor: ${error.message}`);
    process.exitCode = 2;
  }
}
