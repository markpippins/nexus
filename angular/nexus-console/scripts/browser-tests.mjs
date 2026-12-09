#!/usr/bin/env node
/**
 * Run the browser-only specs in real Chrome.
 *
 * Why not `ng test`: the Angular Karma builder uses Karma 6, which reads
 * `new Glob(...).found` — an API removed in glob 9. This workspace pins glob 14
 * through package.json `overrides` for security, so Karma cannot list its own
 * files and `ng test` dies in file-list.js before a browser starts. Lowering
 * glob for Karma would reintroduce the advisories this repo retired; patching a
 * dead test runner would be a trap.
 *
 * This runner instead bundles the specs with the esbuild that Angular already
 * installs, loads the bundle in the Chrome on the machine, and reads the
 * results from the dumped DOM. The bundle resolves `node:zlib` through the
 * package.json `browser` map, exactly like the production build, so a missing
 * or mis-wired shim fails here.
 *
 * Env:
 *   CHROME_BIN  Chrome/Chromium binary (defaults to the usual system paths)
 */

import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { build } from 'esbuild';

const projectRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const entry = path.join(projectRoot, 'src', 'shims', 'node-zlib.browser-test.ts');
const CHROME_CANDIDATES = [
  '/usr/bin/google-chrome',
  '/usr/bin/google-chrome-stable',
  '/usr/bin/chromium',
  '/usr/bin/chromium-browser',
];

function findChrome() {
  const fromEnv = process.env.CHROME_BIN;
  if (fromEnv) return fromEnv;
  for (const candidate of CHROME_CANDIDATES) {
    if (fs.existsSync(candidate)) return candidate;
  }
  const which = spawnSync('which', ['google-chrome'], { encoding: 'utf8' });
  if (which.status === 0 && which.stdout.trim()) return which.stdout.trim();
  throw new Error(
    'No Chrome found. Set CHROME_BIN or install Chrome (looked at: ' +
      CHROME_CANDIDATES.join(', ') +
      ').',
  );
}

function fail(message, extra = '') {
  console.error(`browser-tests: ${message}`);
  if (extra) console.error(extra.trim());
  process.exit(1);
}

const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'nexus-console-browser-tests-'));
try {
  const bundlePath = path.join(tmpDir, 'bundle.js');
  await build({
    entryPoints: [entry],
    bundle: true,
    format: 'iife',
    platform: 'browser',
    target: ['chrome120'],
    outfile: bundlePath,
    logLevel: 'silent',
  });

  const htmlPath = path.join(tmpDir, 'index.html');
  fs.writeFileSync(
    htmlPath,
    '<!doctype html><meta charset="utf-8"><title>browser-tests</title>' +
      '<body><pre id="browser-test-results">pending</pre>' +
      '<script>window.addEventListener("error", (e) => {' +
      ' document.getElementById("browser-test-results").textContent =' +
      ' encodeURIComponent("ERROR " + (e.message || e.error)); });' +
      'window.addEventListener("unhandledrejection", (e) => {' +
      ' document.getElementById("browser-test-results").textContent =' +
      ' encodeURIComponent("ERROR " + (e.reason && e.reason.message || e.reason)); });</script>' +
      '<script src="./bundle.js"></script></body>',
  );

  const chrome = findChrome();
  const run = spawnSync(
    chrome,
    [
      '--headless=new',
      '--no-sandbox',
      '--disable-gpu',
      '--disable-dev-shm-usage',
      '--virtual-time-budget=30000',
      '--dump-dom',
      `file://${htmlPath}`,
    ],
    { encoding: 'utf8', timeout: 120_000, maxBuffer: 64 * 1024 * 1024 },
  );

  if (run.error) fail(`could not run ${chrome}: ${run.error.message}`);
  if (run.status !== 0) fail(`${chrome} exited ${run.status}`, run.stderr);

  const match = /<pre id="browser-test-results">([\s\S]*?)<\/pre>/.exec(run.stdout);
  if (!match) fail('no results block in the dumped DOM', run.stdout.slice(0, 2000));

  const payload = decodeURIComponent(match[1]);
  if (payload.startsWith('ERROR ')) fail(payload);

  const checks = JSON.parse(payload);
  if (!Array.isArray(checks) || checks.length === 0) fail('results block is empty');

  let failed = 0;
  for (const item of checks) {
    if (item.ok) {
      console.log(`  PASS  ${item.name}`);
    } else {
      failed += 1;
      console.error(`  FAIL  ${item.name}\n        ${item.detail}`);
    }
  }
  console.log(`browser-tests: ${checks.length - failed}/${checks.length} checks passed`);

  if (failed > 0) process.exit(1);
} finally {
  fs.rmSync(tmpDir, { recursive: true, force: true });
}
