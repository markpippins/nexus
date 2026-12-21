import type { IncomingMessage, ServerResponse } from 'node:http';

// Configure additional consoles with a comma-separated list of exact origins.
// Non-browser clients do not need an Origin header.
export function allowBrowserOrigin(
  req: Pick<IncomingMessage, 'headers'>,
  res: Pick<ServerResponse, 'setHeader' | 'writeHead' | 'end'>,
  configured = process.env.FS_SERVER_CORS_ORIGINS ?? 'http://localhost:4200,http://127.0.0.1:4200,http://titanium:4200',
): boolean {
  res.setHeader('Vary', 'Origin');
  const origin = req.headers.origin;
  if (origin === undefined) return true;
  const allowed = configured.split(',').map(value => value.trim());
  if (!/^https?:\/\//.test(origin) || !allowed.includes(origin)) {
    res.writeHead(403);
    res.end();
    return false;
  }
  res.setHeader('Access-Control-Allow-Origin', origin);
  return true;
}
