import test from 'node:test';
import assert from 'node:assert/strict';
import { allowBrowserOrigin } from '../../typescript/secure-file-system-server/browser-origin.ts';
import { seedDatabase } from '../../typescript/conduit-mcp/scripts/seed-database.ts';
import { withFixtureCleanup } from '../../typescript/nebula-srv/tests/fixture-cleanup.ts';
import {
  AGY_HEADLESS_SSH_CONNECTION,
  buildCliInvocation,
  buildCliSpawnEnv,
  detectHarnessType,
  openCodeModelArg,
  opencodeProviderKey,
  resolveCliModelId,
} from '../../typescript/tackle-srv/src/cli-invocation.ts';
import {
  RESOLVE_TOKEN_HEADER,
  configuredResolveToken,
  decideResolveAuth,
  requireResolveToken,
} from '../../typescript/tackle-srv/src/resolve-auth.ts';

test('cleanup runs once and preserves both errors in order', async () => {
  const check = new Error('check');
  const cleanup = new Error('cleanup');
  for (const errors of [[], [check], [cleanup], [check, cleanup]]) {
    const called = [];
    const step = error => async () => {
      called.push(error);
      if (errors.includes(error)) throw error;
    };
    const result = withFixtureCleanup(step(check), step(cleanup));
    if (!errors.length) await result;
    else if (errors.length === 1) await assert.rejects(result, err => err === errors[0]);
    else await assert.rejects(result, err => {
      assert.deepEqual(err.errors, errors);
      return err.message.includes('check') && err.message.includes('cleanup');
    });
    assert.deepEqual(called, [check, cleanup]);
  }
});

test('proof database must match the complete granted name', () => {
  const db = name => seedDatabase('postgresql://localhost/' + name);
  const name = 'nexus_wb3_seed_1795055881';
  assert.equal(db(name + '?sslmode=disable'), name);
  for (const other of ['nexus', 'nexus_wb3_seed_', name + '_other', name + '/nested', name + '%20']) {
    assert.throws(() => db(other), /refusing to run/);
  }
});

test('filesystem requests with Origin require an exact configured browser origin', () => {
  const configured = 'http://localhost:4200, https://console.example';
  for (const [origin, allowed] of [
    [undefined, true], ['http://localhost:4200', true], ['https://console.example', true],
    ['https://console.example.test', false], ['http://localhost:4201', false],
    ['null', false], ['*', false],
  ]) {
    const response = {
      headers: {},
      setHeader(k, v) { this.headers[k] = v; },
      writeHead(code) { this.code = code; },
      end() { this.done = true; },
    };
    assert.equal(allowBrowserOrigin({headers: {origin}}, response, configured), allowed);
    assert.equal(response.headers.Vary, 'Origin');
    assert.equal(response.headers['Access-Control-Allow-Origin'], allowed ? origin : undefined);
    assert.equal(response.code, allowed ? undefined : 403);
    assert.equal(!!response.done, !allowed);
  }
});

test('default browser access is limited to the local console', t => {
  const previous = process.env.FS_SERVER_CORS_ORIGINS;
  delete process.env.FS_SERVER_CORS_ORIGINS;
  t.after(() => {
    if (previous !== undefined) process.env.FS_SERVER_CORS_ORIGINS = previous;
  });
  const permitted = origin => allowBrowserOrigin({headers: {origin}}, {
    setHeader() {}, writeHead() {}, end() {},
  });
  assert.equal(permitted('http://localhost:4200'), true);
  assert.equal(permitted('http://127.0.0.1:4200'), true);
  assert.equal(permitted('http://titanium:4200'), false);
  process.env.FS_SERVER_CORS_ORIGINS = 'https://console.example';
  assert.equal(permitted('https://console.example'), true);
  assert.equal(permitted('http://localhost:4200'), false);
});

test('tackle cli-invocation classifies harnesses and qualifies model ids', () => {
  assert.equal(detectHarnessType(JSON.stringify({ binary: '/usr/local/bin/agy' })), 'agy');
  assert.equal(detectHarnessType(JSON.stringify({ binary: 'codex' })), 'codex');
  assert.equal(detectHarnessType(JSON.stringify({ binary: 'ollama' })), 'ollama');
  assert.equal(detectHarnessType(JSON.stringify({ binary: 'opencode' })), 'opencode');
  assert.equal(detectHarnessType(null), 'opencode');
  assert.equal(detectHarnessType('{bad-json'), 'opencode');

  const nvidia = { type: 'openai-compat', config_json: JSON.stringify({ opencodeProvider: 'nvidia' }) };
  assert.equal(opencodeProviderKey(null), null);
  assert.equal(opencodeProviderKey(nvidia), 'nvidia');
  assert.equal(opencodeProviderKey({ type: 'ollama', config_json: '{bad' }), 'ollama');
  assert.equal(opencodeProviderKey({ type: 'custom', config_json: '{}' }), null);

  assert.equal(openCodeModelArg({ model_identifier: 'z-ai/glm-5.2' }, nvidia), 'nvidia/z-ai/glm-5.2');
  assert.equal(openCodeModelArg({ model_identifier: 'bare-model' }, null), 'bare-model');
  assert.equal(resolveCliModelId('agy', { model_identifier: 'gemini-3-pro-high' }, nvidia), 'gemini-3-pro-high');
  assert.equal(resolveCliModelId('codex', { model_identifier: 'gpt-5.3-codex' }, nvidia), 'gpt-5.3-codex');
  assert.equal(resolveCliModelId('opencode', { model_identifier: 'z-ai/glm-5.2' }, nvidia), 'nvidia/z-ai/glm-5.2');
});

test('tackle cli-invocation builds per-harness argv and headless Linux agy env', () => {
  const root = '/home/codex/dev';
  const prompt = 'Reply OK';
  assert.deepEqual(buildCliInvocation('agy', 'gemini-3-pro-high', root, prompt), {
    binary: 'agy',
    args: ['--output-format', 'stream-json', '--model', 'gemini-3-pro-high', '--dangerously-skip-permissions', '--print', prompt],
    cwd: root,
    stdinText: null,
  });
  assert.deepEqual(buildCliInvocation('codex', 'gpt-5.3-codex', root, prompt), {
    binary: 'codex',
    args: ['exec', '--json', '--skip-git-repo-check', '--cd', root, '--model', 'gpt-5.3-codex', '--sandbox', 'read-only', '--ephemeral', '-'],
    cwd: root,
    stdinText: prompt,
  });
  assert.deepEqual(buildCliInvocation('opencode', 'nvidia/m', root, prompt), {
    binary: 'opencode',
    args: ['run', '--model', 'nvidia/m', '--dir', root, '--print-logs', '--log-level', 'ERROR', prompt],
    cwd: root,
    stdinText: null,
  });

  const base = { PATH: '/usr/bin' };
  assert.equal(buildCliSpawnEnv('agy', base, 'linux').SSH_CONNECTION, AGY_HEADLESS_SSH_CONNECTION);
  assert.equal(base.SSH_CONNECTION, undefined);
  assert.equal(buildCliSpawnEnv('agy', { SSH_CONNECTION: '10.0.0.1 1 10.0.0.2 22' }, 'linux').SSH_CONNECTION, '10.0.0.1 1 10.0.0.2 22');
  assert.equal(buildCliSpawnEnv('agy', { SSH_TTY: '/dev/pts/1' }, 'linux').SSH_CONNECTION, undefined);
  assert.equal(buildCliSpawnEnv('agy', base, 'darwin').SSH_CONNECTION, undefined);
  assert.equal(buildCliSpawnEnv('codex', base, 'linux').SSH_CONNECTION, undefined);
});

test('tackle resolve-auth fails closed and enforces constant-time token match', t => {
  const previous = process.env.TACKLE_RESOLVE_TOKEN;
  t.after(() => {
    if (previous === undefined) delete process.env.TACKLE_RESOLVE_TOKEN;
    else process.env.TACKLE_RESOLVE_TOKEN = previous;
  });

  delete process.env.TACKLE_RESOLVE_TOKEN;
  assert.equal(configuredResolveToken(), '');
  assert.equal(decideResolveAuth('tok', '').status, 503);
  assert.equal(decideResolveAuth(undefined, 'secret').status, 401);
  assert.equal(decideResolveAuth('short', 'secret').status, 403);
  assert.equal(decideResolveAuth('wrong!', 'secret').status, 403);
  assert.deepEqual(decideResolveAuth('secret', 'secret'), { ok: true });

  process.env.TACKLE_RESOLVE_TOKEN = '  secret  ';
  assert.equal(configuredResolveToken(), 'secret');

  const mkRes = () => {
    const out = { statusCode: 200, body: null, headers: {} };
    return {
      out,
      status(code) { out.statusCode = code; return this; },
      json(payload) { out.body = payload; },
      setHeader(k, v) { out.headers[k] = v; },
    };
  };

  const denied = mkRes();
  let nextCalled = false;
  requireResolveToken({ get: () => '' }, denied, () => { nextCalled = true; });
  assert.equal(nextCalled, false);
  assert.equal(denied.out.statusCode, 401);

  const allowed = mkRes();
  requireResolveToken({ get: (h) => (h === RESOLVE_TOKEN_HEADER ? 'secret' : '') }, allowed, () => { nextCalled = true; });
  assert.equal(nextCalled, true);
  assert.equal(allowed.out.headers['Cache-Control'], 'no-store');
});
