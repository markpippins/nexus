import test from 'node:test';
import assert from 'node:assert/strict';
import { allowBrowserOrigin } from '../../typescript/secure-file-system-server/browser-origin.ts';
import { seedDatabase } from '../../typescript/conduit-mcp/scripts/seed-database.ts';
import { withFixtureCleanup } from '../../typescript/nebula-srv/tests/fixture-cleanup.ts';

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
