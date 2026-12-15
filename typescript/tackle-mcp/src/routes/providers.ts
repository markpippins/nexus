import { Router } from "express";
import { getAIProvider, getAIProviders } from "../db";

/**
 * Read-only provider surfaces. Both serve rows whose `api_key` `db.ts` has
 * already replaced with `MASKED_API_KEY` — this service listens on all
 * interfaces and has no auth, so the raw credential must never leave it.
 *
 * Extracted from index.ts so the masking can be asserted route-level without
 * booting the server (see src/__tests__/provider-masking.test.ts).
 */
export function createProvidersRouter(): Router {
  const router = Router();

  router.get("/config/ai/providers", async (_req, res) => {
    res.json(await getAIProviders());
  });

  router.get("/config/ai/provider/:id", async (req, res) => {
    try {
      const provider = await getAIProvider(String(req.params.id));
      if (!provider) {
        res.status(404).json({ error: "Provider not found" });
        return;
      }
      res.json(provider);
    } catch (e: any) {
      res.status(500).json({ error: e.message });
    }
  });

  return router;
}
