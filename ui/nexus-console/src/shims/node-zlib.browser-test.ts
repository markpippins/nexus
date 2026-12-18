import './browser-buffer';

import { Bash } from 'just-bash/browser';

import { constants, gunzipSync, gzipSync } from './node-zlib';

/**
 * Browser-side checks for the node:zlib shim.
 *
 * This file is bundled by `scripts/browser-tests.mjs` and run in real Chrome,
 * not in Node. It exercises the shim directly and through just-bash's own
 * `gzip`/`gunzip`/`zcat` commands, so a shim that is byte-compatible with Node
 * but missing from the browser bundle fails here.
 *
 * Results are written to `#browser-test-results` as percent-encoded JSON; the
 * runner parses the dumped DOM and sets the exit code.
 */

interface Check {
  name: string;
  ok: boolean;
  detail?: string;
}

const checks: Check[] = [];

function assert(condition: unknown, message: string): void {
  if (!condition) throw new Error(message);
}

async function check(name: string, body: () => void | Promise<void>): Promise<void> {
  try {
    await body();
    checks.push({ name, ok: true });
  } catch (error) {
    checks.push({ name, ok: false, detail: error instanceof Error ? error.message : String(error) });
  }
}

async function main(): Promise<void> {
  const encoder = new TextEncoder();
  const plaintext = encoder.encode('hello from the browser shell\n'.repeat(64));
  const bash = new Bash({ cwd: '/', env: { TERM: 'xterm-256color' } });

  await check('gzipSync emits a gzip member that gunzipSync restores', () => {
    const compressed = gzipSync(plaintext);
    assert(compressed[0] === 0x1f && compressed[1] === 0x8b, 'missing gzip magic bytes');
    assert(compressed.length < plaintext.length, 'compressed output is not smaller');
    assert(
      gunzipSync(compressed).join(',') === plaintext.join(','),
      'gunzipSync did not restore the input',
    );
  });

  await check('compression levels stay lossless', () => {
    for (const level of [constants.Z_BEST_SPEED, constants.Z_BEST_COMPRESSION]) {
      const restored = gunzipSync(gzipSync(plaintext, { level }));
      assert(restored.length === plaintext.length, `level ${level} changed the length`);
      assert(restored.join(',') === plaintext.join(','), `level ${level} changed the bytes`);
    }
  });

  await check('gunzipSync enforces maxOutputLength', () => {
    let threw = false;
    try {
      gunzipSync(gzipSync(plaintext), { maxOutputLength: 1 });
    } catch (error) {
      threw = error instanceof RangeError;
    }
    assert(threw, 'gunzipSync accepted output above maxOutputLength');
  });

  await check('shell: printf | gzip | gunzip round-trips stdin', async () => {
    const result = await bash.exec("printf 'alpha\\nbeta\\n' | gzip | gunzip");
    assert(result.exitCode === 0, `exit ${result.exitCode}: ${result.stderr}`);
    assert(result.stdout === 'alpha\nbeta\n', `stdout ${JSON.stringify(result.stdout)}`);
  });

  await check('shell: gzip compresses a file and zcat reads it back', async () => {
    const write = await bash.exec("printf 'file payload\\n' > payload.txt");
    assert(write.exitCode === 0, `write exit ${write.exitCode}: ${write.stderr}`);
    const compress = await bash.exec('gzip payload.txt');
    assert(compress.exitCode === 0, `gzip exit ${compress.exitCode}: ${compress.stderr}`);
    const read = await bash.exec('zcat payload.txt.gz');
    assert(read.exitCode === 0, `zcat exit ${read.exitCode}: ${read.stderr}`);
    assert(read.stdout === 'file payload\n', `zcat stdout ${JSON.stringify(read.stdout)}`);
  });

  await check('shell: gunzip -c expands a gzip file', async () => {
    const write = await bash.exec("printf 'decompress me\\n' > plain.txt");
    assert(write.exitCode === 0, `write exit ${write.exitCode}: ${write.stderr}`);
    const compress = await bash.exec('gzip -k plain.txt');
    assert(compress.exitCode === 0, `gzip -k exit ${compress.exitCode}: ${compress.stderr}`);
    const expand = await bash.exec('gunzip -c plain.txt.gz');
    assert(expand.exitCode === 0, `gunzip -c exit ${expand.exitCode}: ${expand.stderr}`);
    assert(expand.stdout === 'decompress me\n', `stdout ${JSON.stringify(expand.stdout)}`);
  });

  await check('shell: gunzip fails on input that is not gzip', async () => {
    const result = await bash.exec("printf 'not a gzip stream' | gunzip");
    assert(result.exitCode !== 0, 'gunzip accepted non-gzip input');
    assert(result.stderr.length > 0, 'gunzip gave no error message');
  });

  let results = document.getElementById('browser-test-results');
  if (!results) {
    results = document.createElement('pre');
    results.id = 'browser-test-results';
    document.body.appendChild(results);
  }
  results.textContent = encodeURIComponent(JSON.stringify(checks));
  document.title = `browser-tests ${checks.filter((item) => item.ok).length}/${checks.length}`;
}

void main();
