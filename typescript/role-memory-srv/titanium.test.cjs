const {test} = require('node:test');
const assert = require('node:assert/strict');
const {spawnSync} = require('node:child_process');

function run(overrides, code = '') {
  return spawnSync(process.execPath, ['--require', require.resolve('./titanium.cjs'), '-e', code], {
    env: {
      NEXUS_NO_FLEET_ENV: '1',
      NEXUS_PG_DSN: 'postgresql://127.0.0.1:55432/nexus_titanium',
      REDIS_URL: 'redis://127.0.0.1:16379', ...overrides,
    },
  }).status;
}

test('passes local DSNs and refuses other listeners', () => {
  assert.equal(run({}, `
    const assert = require('node:assert/strict');
    assert.equal(process.env.MEMORY_PG_DSN, process.env.NEXUS_PG_DSN);
    assert.equal(process.env.MEMORY_REDIS_URL, process.env.REDIS_URL);
    assert.throws(() => require('node:net').createServer().listen(0, () => {}));
  `), 0);
});

test('rejects missing containment and off-instance targets', () => {
  for (const override of [
    {NEXUS_NO_FLEET_ENV: '0'}, {REDIS_URL: 'redis://example.invalid:16379'},
    {NEXUS_PG_DSN: 'postgresql://127.0.0.1:55432/other'},
    {NEXUS_PG_DSN: 'postgresql://127.0.0.1:55432/nexus_titanium?host=example.invalid'},
  ]) assert.equal(run(override), 1);
});
