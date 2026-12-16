import type { Express, Request, Response } from "express";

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
      setImmediate(resolve);
    });
  });
}

export default dispatch;
