import type { Express, Request, Response } from "express";

// finalhandler is Express's own terminal handler: a top-level Express app
// (app.listen) supplies it as the `done` callback of the router, which is
// where the incumbent's default `Cannot GET <url>` HTML 404 comes from.
// Embedded (dispatch-through-Express) the caller passes its own next(), so
// Express defers the 404 to US — this module — and must reproduce the
// incumbent's terminal default for any request the stack never answered.
// (Same express dependency tree → same finalhandler → same bytes.)
// eslint-disable-next-line @typescript-eslint/no-var-requires
const finalhandler = require("finalhandler") as (
  req: Request,
  res: Response,
) => (err?: any) => void;

/**
 * Canonical dispatch-through-Express helper for moleculer twins.
 *
 * Source of truth: moleculer/shared/dispatch.ts. Each twin carries a byte-
 * identical copy at services/dispatch.ts (per-package builds keep their own
 * tsconfig rootDir). Sync with:
 *
 *   python3 moleculer/tools/sync_dispatch_express.py --check
 *   python3 moleculer/tools/sync_dispatch_express.py --write
 */
/** Route a real gateway request through the Express app and wait for completion. */
export function dispatch(app: Express, req: Request, res: Response): Promise<void> {
  return new Promise<void>((resolve, reject) => {
    const cleanup = () => {
      res.off("finish", onFinish);
      res.off("close", onClose);
    };
    const onFinish = () => {
      cleanup();
      resolve();
    };
    const onClose = () => {
      cleanup();
      resolve();
    };
    res.once("finish", onFinish);
    res.once("close", onClose);

    // moleculer-web 0.11 bundles body-parser 2.x, which consumes the stream
    // but does not set `_body`; mark parsed bodies so Express's parser 1.x
    // skips re-reading the stream. Unparsed/empty bodies still parse in Express.
    if (req.body !== undefined) (req as any)._body = true;

    app(req, res, (err?: any) => {
      cleanup();
      if (err) {
        reject(err);
        return;
      }
      if (!res.headersSent) {
        // Stack exhausted without an answer: the incumbent's http-server
        // embedding would now run finalhandler (default 404). Do the same.
        // Do NOT resolve here — finalhandler owns the response now (it may
        // write synchronously, or defer until the request stream finishes);
        // resolving early lets the gateway's sendResponse res.end() race the
        // deferred write and crash the process (ERR_HTTP_HEADERS_SENT inside
        // finalhandler's removeHeader — observed LIVE). onFinish/onClose
        // below resolve once the response actually ends.
        finalhandler(req, res)();
        return;
      }
      setImmediate(resolve);
    });
  });
}

export default dispatch;
