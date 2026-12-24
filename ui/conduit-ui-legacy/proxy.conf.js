'use strict';

// Angular dev-server proxy config for conduit-ui-legacy.
// Targets come from CONDUIT_MCP_TARGET, CONDUIT_SRV_TARGET and
// TACKLE_SRV_TARGET so a host-local drop-in can point at another deployment.
const { resolveTargets } = require('./proxy-targets');

const targets = resolveTargets(process.env);
const entry = (target) => ({
  target: target.url,
  secure: false,
  changeOrigin: true,
});

module.exports = {
  // tackle-srv routes (specific /config/ai before the /config → conduit-srv rule)
  '/config/ai': entry(targets.tackle),
  '/roles': entry(targets.tackle),
  '/memory': entry(targets.tackle),
  '/prompts': entry(targets.tackle),
  // conduit-srv routes (specific /tickets paths before the /tickets → conduit-mcp rule)
  '/tickets/detect': entry(targets.srv),
  '/tickets/lineage': entry(targets.srv),
  '/config': entry(targets.srv),
  '/log': entry(targets.srv),
  '/tokens': entry(targets.srv),
  '/workflows': entry(targets.srv),
  '/governance': entry(targets.srv),
  '/vision': entry(targets.srv),
  // conduit-mcp routes
  '/tools': entry(targets.mcp),
  '/state': entry(targets.mcp),
  '/events': entry(targets.mcp),
  '/sessions': entry(targets.mcp),
  '/health': entry(targets.mcp),
  '/plans': entry(targets.mcp),
  '/circuit-breaker': entry(targets.mcp),
  '/conduit': entry(targets.mcp),
  '/agents': entry(targets.mcp),
  '/tickets': entry(targets.mcp),
};
