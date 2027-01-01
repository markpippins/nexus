// Preload only for the isolated Titanium deployment. Refuse service defaults.
const net = require('node:net');

function localUrl(value, schemes, port, db) {
  const url = new URL(value);
  if (!schemes.includes(url.protocol) || url.hostname !== '127.0.0.1' ||
      url.port !== port || (db && url.pathname !== db) || url.search || url.hash) {
    throw new Error('Expected a Titanium loopback service');
  }
  return value;
}

if (process.env.NEXUS_NO_FLEET_ENV !== '1') throw new Error('Missing Titanium containment');
process.env.MEMORY_PG_DSN = localUrl(process.env.NEXUS_PG_DSN,
  ['postgresql:', 'postgres:'], '55432', '/nexus_titanium');
process.env.MEMORY_REDIS_URL = localUrl(process.env.REDIS_URL, ['redis:'], '16379');

// Express calls listen(port, callback). Keep this process loopback-only.
const listen = net.Server.prototype.listen;
net.Server.prototype.listen = function (port, callback) {
  if (port !== 3500 || typeof callback !== 'function') throw new Error('Unexpected listener');
  return listen.call(this, port, '127.0.0.1', callback);
};
