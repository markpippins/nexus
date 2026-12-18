export const environment = {
  production: false,
  // Dev: proxy.conf.js routes to conduit-mcp:3100 and tackle-srv:3410 (env-overridable).
  // Leave apiBaseUrl empty so same-origin calls hit the proxy.
  apiBaseUrl: '',
};
