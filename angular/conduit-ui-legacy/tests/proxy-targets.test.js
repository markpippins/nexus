'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const http = require('node:http');
const path = require('node:path');

const UI_DIR = path.resolve(__dirname, '..');
const { DEFAULTS, parseTarget, resolveTargets } = require('../proxy-targets');
const { createProxyServer } = require('../server');

function listen(server) {
  return new Promise((resolve) => {
    server.listen(0, '127.0.0.1', () => resolve(server.address().port));
  });
}

function close(server) {
  return new Promise((resolve) => server.close(resolve));
}

function request(port, pathAndQuery, method = 'GET') {
  return new Promise((resolve, reject) => {
    const req = http.request(
      { hostname: '127.0.0.1', port, path: pathAndQuery, method },
      (res) => {
        const chunks = [];
        res.on('data', (chunk) => chunks.push(chunk));
        res.on('end', () => resolve({
          status: res.statusCode,
          headers: res.headers,
          body: Buffer.concat(chunks).toString('utf8'),
        }));
      },
    );
    req.on('error', reject);
    req.end();
  });
}

test('resolveTargets keeps the original localhost defaults when env is empty', () => {
  const targets = resolveTargets({});
  assert.equal(targets.mcp.url, DEFAULTS.CONDUIT_MCP_TARGET);
  assert.equal(targets.srv.url, DEFAULTS.CONDUIT_SRV_TARGET);
  assert.equal(targets.tackle.url, DEFAULTS.TACKLE_SRV_TARGET);
});

test('resolveTargets honors env overrides and trims trailing slashes', () => {
  const targets = resolveTargets({
    CONDUIT_MCP_TARGET: 'http://127.0.0.1:3100/',
    CONDUIT_SRV_TARGET: 'http://192.168.1.208:4104',
    TACKLE_SRV_TARGET: ' http://192.168.1.208:4410/ ',
  });
  assert.equal(targets.mcp.url, 'http://127.0.0.1:3100');
  assert.equal(targets.srv.url, 'http://192.168.1.208:4104');
  assert.equal(targets.tackle.url, 'http://192.168.1.208:4410');
  assert.equal(targets.srv.hostname, '192.168.1.208');
  assert.equal(targets.srv.port, 4104);
  assert.equal(targets.tackle.port, 4410);
});

test('parseTarget rejects invalid URLs and non-http protocols', () => {
  assert.throws(() => parseTarget('CONDUIT_SRV_TARGET', 'not a url'), /Invalid CONDUIT_SRV_TARGET URL/);
  assert.throws(() => parseTarget('CONDUIT_SRV_TARGET', 'ftp://example.test:21'), /Invalid CONDUIT_SRV_TARGET URL protocol/);
});

test('proxy.conf.js maps routes to the configured targets', () => {
  const oldEnv = {
    CONDUIT_MCP_TARGET: process.env.CONDUIT_MCP_TARGET,
    CONDUIT_SRV_TARGET: process.env.CONDUIT_SRV_TARGET,
    TACKLE_SRV_TARGET: process.env.TACKLE_SRV_TARGET,
  };
  const proxyPath = require.resolve('../proxy.conf.js');
  try {
    process.env.CONDUIT_MCP_TARGET = 'http://localhost:3100';
    process.env.CONDUIT_SRV_TARGET = 'http://192.168.1.208:4104';
    process.env.TACKLE_SRV_TARGET = 'http://192.168.1.208:4410';
    delete require.cache[proxyPath];
    const proxy = require(proxyPath);
    assert.equal(proxy['/plans'].target, 'http://localhost:3100');
    assert.equal(proxy['/workflows'].target, 'http://192.168.1.208:4104');
    assert.equal(proxy['/tickets/detect'].target, 'http://192.168.1.208:4104');
    assert.equal(proxy['/config/ai'].target, 'http://192.168.1.208:4410');
    assert.equal(proxy['/roles'].target, 'http://192.168.1.208:4410');
  } finally {
    for (const [key, value] of Object.entries(oldEnv)) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
    delete require.cache[proxyPath];
  }
});

test('server.js proxies each route class to its configured upstream', async () => {
  const hits = [];
  const upstream = (name) => http.createServer((req, res) => {
    hits.push({ name, url: req.url, method: req.method });
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ upstream: name, url: req.url }));
  });

  const mcpServer = upstream('mcp');
  const srvServer = upstream('srv');
  const tackleServer = upstream('tackle');
  const mcpPort = await listen(mcpServer);
  const srvPort = await listen(srvServer);
  const tacklePort = await listen(tackleServer);

  const targets = resolveTargets({
    CONDUIT_MCP_TARGET: `http://127.0.0.1:${mcpPort}`,
    CONDUIT_SRV_TARGET: `http://127.0.0.1:${srvPort}`,
    TACKLE_SRV_TARGET: `http://127.0.0.1:${tacklePort}`,
  });
  const proxyServer = createProxyServer(targets);
  const proxyPort = await listen(proxyServer);

  try {
    const plans = await request(proxyPort, '/plans?limit=1');
    assert.equal(plans.status, 200);
    assert.equal(JSON.parse(plans.body).upstream, 'mcp');
    assert.equal(plans.headers['access-control-allow-origin'], '*');

    const workflows = await request(proxyPort, '/workflows');
    assert.equal(JSON.parse(workflows.body).upstream, 'srv');

    const detect = await request(proxyPort, '/tickets/detect');
    assert.equal(JSON.parse(detect.body).upstream, 'srv');

    const roles = await request(proxyPort, '/roles');
    assert.equal(JSON.parse(roles.body).upstream, 'tackle');

    const aiConfig = await request(proxyPort, '/config/ai/providers');
    assert.equal(JSON.parse(aiConfig.body).upstream, 'tackle');

    const preflight = await request(proxyPort, '/plans', 'OPTIONS');
    assert.equal(preflight.status, 204);
    assert.equal(preflight.headers['access-control-allow-origin'], '*');

    const traversal = await request(proxyPort, '/%2e%2e/server.js');
    assert.equal(traversal.status, 400);
    assert.ok(!traversal.body.includes('conduit-ui-legacy'));

    assert.equal(hits.find((h) => h.url === '/plans?limit=1').name, 'mcp');
    assert.equal(hits.find((h) => h.url === '/workflows').name, 'srv');
    assert.equal(hits.find((h) => h.url === '/roles').name, 'tackle');
  } finally {
    await Promise.all([
      close(proxyServer),
      close(mcpServer),
      close(srvServer),
      close(tackleServer),
    ]);
  }
});
