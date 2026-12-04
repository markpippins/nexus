import { Router } from "express";
import { getResolvedRoleConfig } from "../tackle-client";
import { requireResolveToken } from "../resolve-auth";

/**
 * `GET /config/ai/resolve/:role` — the resolved role config, including the
 * real provider `api_key` that `python/tackle`'s agent_chat hands to the
 * provider.
 *
 * tackle-srv gates its copy behind `TACKLE_RESOLVE_TOKEN`; this service
 * re-serves the same payload and forwards the token upstream, so it carries
 * the identical gate. Extracted from index.ts purely so the route can be
 * exercised with supertest — importing index.ts would open the PG/Redis
 * connections and bind the port.
 */
export function createResolveRouter(): Router {
  const router = Router();

  router.get("/config/ai/resolve/:role", requireResolveToken, async (req, res) => {
    try {
      const role = String(req.params.role);
      const config = await getResolvedRoleConfig(role);
      if (!config) {
        res.status(404).json({ error: `No config found for role '${role}'` });
        return;
      }
      res.json(config);
    } catch (e: any) {
      res.status(500).json({ error: e.message });
    }
  });

  return router;
}
