'use strict';

// Resolve upstream targets for conduit-ui-legacy from the environment.
// Defaults keep the original localhost ports. Host-local systemd drop-ins
// can point conduit-srv and tackle-srv at the iridium moleculer twins
// without editing tracked files.

const DEFAULTS = {
  CONDUIT_MCP_TARGET: 'http://localhost:3100',
  CONDUIT_SRV_TARGET: 'http://localhost:3104',
  TACKLE_SRV_TARGET: 'http://localhost:3410',
};

function parseTarget(name, raw) {
  const value = (typeof raw === 'string' ? raw.trim() : '') || DEFAULTS[name];
  let url;
  try {
    url = new URL(value);
  } catch {
    throw new Error(`Invalid ${name} URL: ${value}`);
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') {
    throw new Error(`Invalid ${name} URL protocol: ${url.protocol}`);
  }
  const port = Number(url.port) || (url.protocol === 'https:' ? 443 : 80);
  const basePath = url.pathname.replace(/\/+$/, '');
  return {
    url: `${url.protocol}//${url.host}${basePath}`,
    protocol: url.protocol,
    hostname: url.hostname,
    port,
    host: url.host,
    basePath,
  };
}

function resolveTargets(env = process.env) {
  return {
    mcp: parseTarget('CONDUIT_MCP_TARGET', env.CONDUIT_MCP_TARGET),
    srv: parseTarget('CONDUIT_SRV_TARGET', env.CONDUIT_SRV_TARGET),
    tackle: parseTarget('TACKLE_SRV_TARGET', env.TACKLE_SRV_TARGET),
  };
}

module.exports = { DEFAULTS, parseTarget, resolveTargets };
