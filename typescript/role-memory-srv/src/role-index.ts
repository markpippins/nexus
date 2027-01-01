import type { RequestHandler } from "express";
import { getDb } from "./db";
import { getRedis, IDX_KEY } from "./redis";
import type { ProcedureIndexEntry } from "./sync";

// Lease release evicts the whole role key, even when another scope still
// needs it. Repair that one key without advancing the full-refresh clock.
export const readRoleIndex: RequestHandler<{role: string}> = async (req, res) => {
  try {
    const role = req.params.role;
    const key = IDX_KEY(role);
    const redis = getRedis();
    const cached = await redis.get(key);
    if (cached) {
      res.json(JSON.parse(cached));
      return;
    }
    const { rows } = await getDb().query<ProcedureIndexEntry>(
      `SELECT m.slug, m.summary, m.tags
         FROM tackle.memory m
         JOIN tackle.role_memory r ON r.memory_id = m.id
        WHERE r.role = $1 AND r.expiration_dt IS NULL
        ORDER BY m.slug`, [role]);
    // Do not overwrite a concurrent refresh or create arbitrary negative keys.
    if (rows.length) await redis.set(key, JSON.stringify(rows), "NX");
    res.json(rows);
  } catch (err: any) {
    res.status(500).json({ error: err.message });
  }
};
