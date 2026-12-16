// Express-free production server for the built Angular conduit-ui-legacy dist folder.
// API routes are proxied to conduit-mcp (port 3100) — see proxy.conf.js.
// Uses Node.js built-in http + https modules to avoid Express 5 / path-to-regexp
// compatibility issues with catch-all routes and http-proxy-middleware.
//
// Upstream targets can be overridden with CONDUIT_MCP_TARGET,
// CONDUIT_SRV_TARGET and TACKLE_SRV_TARGET (defaults are the localhost ports).

const http = require('http');
const https = require('https');
const path = require('path');
const fs = require('fs');
const { resolveTargets } = require('./proxy-targets');

const PORT = parseInt(process.env.PORT, 10) || 4015;
const DIST_DIR = path.join(__dirname, 'dist', 'conduit-ui', 'browser');

// Routes proxied to conduit-mcp (3100) — MCP-native, SSE, runtime-kernel, validation-dependent
// Note: /tickets is split — detect & lineage go to conduit-srv (specific paths in SRV_PREFIXES),
// while supersede & cancel stay on conduit-mcp (matched by the /tickets prefix here).
const API_PREFIXES = [
  '/tools', '/state', '/events',
  '/sessions', '/health',
  '/plans', '/circuit-breaker', '/conduit', '/agents',
  '/tickets',
];

// Routes proxied to tackle-srv (3410) — AI config registry (providers/harnesses/
// models/roles/prompts/tool-access) + role provisioning. Checked BEFORE
// SRV_PREFIXES so /config/ai wins over the /config → conduit-srv rule.
const TACKLE_PREFIXES = [
  '/config/ai', '/roles', '/memory', '/prompts',
];

// Routes proxied to conduit-srv (3104) — pure-DB REST (extracted from conduit-mcp)
// Checked BEFORE API_PREFIXES so specific paths like /tickets/detect win over /tickets.
const SRV_PREFIXES = [
  '/config', '/log', '/tokens',
  '/workflows', '/governance', '/vision',
  '/tickets/detect', '/tickets/lineage',
];

const MIME_TYPES = {
  '.html': 'text/html',
  '.js': 'application/javascript',
  '.css': 'text/css',
  '.json': 'application/json',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.gif': 'image/gif',
  '.svg': 'image/svg+xml',
  '.ico': 'image/x-icon',
  '.woff': 'font/woff',
  '.woff2': 'font/woff2',
  '.ttf': 'font/ttf',
  '.eot': 'application/vnd.ms-fontobject',
  '.map': 'application/octet-stream',
};

function isApiPath(urlPath) {
  return API_PREFIXES.some(prefix => urlPath === prefix || urlPath.startsWith(prefix + '/'));
}

function isSrvPath(urlPath) {
  return SRV_PREFIXES.some(prefix => urlPath === prefix || urlPath.startsWith(prefix + '/'));
}

function isTacklePath(urlPath) {
  return TACKLE_PREFIXES.some(prefix => urlPath === prefix || urlPath.startsWith(prefix + '/'));
}

function serveStatic(res, urlPath) {
  let decoded;
  try {
    decoded = decodeURIComponent(urlPath);
  } catch {
    res.writeHead(400, { 'Content-Type': 'text/plain' });
    res.end('Bad request');
    return;
  }

  const relativePath = decoded === '/' || decoded === ''
    ? 'index.html'
    : decoded.replace(/^\/+/, '');
  const resolvedPath = path.resolve(DIST_DIR, relativePath);
  const rel = path.relative(DIST_DIR, resolvedPath);
  if (rel.startsWith('..') || path.isAbsolute(rel)) {
    res.writeHead(400, { 'Content-Type': 'text/plain' });
    res.end('Bad request');
    return;
  }

  const ext = path.extname(resolvedPath).toLowerCase();
  const contentType = MIME_TYPES[ext] || 'application/octet-stream';

  fs.readFile(resolvedPath, (err, data) => {
    if (err) {
      // File not found — serve index.html as SPA fallback
      const indexPath = path.join(DIST_DIR, 'index.html');
      fs.readFile(indexPath, (err2, data2) => {
        if (err2) {
          res.writeHead(500);
          res.end('Internal server error');
          return;
        }
        res.writeHead(200, { 'Content-Type': 'text/html' });
        res.end(data2);
      });
      return;
    }
    res.writeHead(200, { 'Content-Type': contentType });
    res.end(data);
  });
}

function proxyTo(req, res, target) {
  const options = {
    hostname: target.hostname,
    port: target.port,
    path: `${target.basePath}${req.url}`,
    method: req.method,
    headers: {
      ...req.headers,
      host: target.host,
    },
  };

  const transport = target.protocol === 'https:' ? https : http;
  const proxyReq = transport.request(options, (proxyRes) => {
    // Forward the response status and headers as-is (browser handles decompression)
    res.writeHead(proxyRes.statusCode, proxyRes.headers);
    proxyRes.pipe(res);
  });

  proxyReq.on('error', (err) => {
    console.error('[conduit-ui-legacy] Proxy error for %s: %s', req.url, err.message);
    res.writeHead(502, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ error: 'Bad gateway', message: err.message }));
  });

  // Pipe the request body to the proxy target
  req.pipe(proxyReq);
}

function createProxyServer(targets = resolveTargets()) {
  return http.createServer((req, res) => {
    // Parse pathname from the raw URL (avoids dependency on req.headers.host)
    const qIndex = req.url.indexOf('?');
    const urlPath = qIndex >= 0 ? req.url.slice(0, qIndex) : req.url;

    // CORS headers
    res.setHeader('Access-Control-Allow-Origin', '*');
    res.setHeader('Access-Control-Allow-Methods', 'GET, POST, PUT, DELETE, OPTIONS');
    res.setHeader('Access-Control-Allow-Headers', 'Content-Type, Authorization');

    if (req.method === 'OPTIONS') {
      res.writeHead(204);
      res.end();
      return;
    }

    if (isTacklePath(urlPath)) {
      return proxyTo(req, res, targets.tackle);
    }

    if (isSrvPath(urlPath)) {
      return proxyTo(req, res, targets.srv);
    }

    if (isApiPath(urlPath)) {
      return proxyTo(req, res, targets.mcp);
    }

    // Serve static files from dist (serveStatic rejects path traversal)
    serveStatic(res, urlPath);
  });
}

if (require.main === module) {
  const targets = resolveTargets();
  const server = createProxyServer(targets);
  server.listen(PORT, '0.0.0.0', () => {
    console.log(`[conduit-ui-legacy] Server running on http://0.0.0.0:${PORT}`);
    console.log(`[conduit-ui-legacy] Proxying MCP routes to ${targets.mcp.url}`);
    console.log(`[conduit-ui-legacy] Proxying REST routes to ${targets.srv.url}`);
    console.log(`[conduit-ui-legacy] Proxying tackle routes to ${targets.tackle.url}`);
  });
}

module.exports = { createProxyServer };
