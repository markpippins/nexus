import type { Request, Response } from 'express';
import type { Pool } from 'pg';

// Both Nebula builds ship independently. Keep this read contract identical.
// Read the base relation so completed children and resumed parents remain visible.
// A completed child may still lack an answer that satisfies V243.
const PAGE = `
  WITH page AS MATERIALIZED (
    SELECT w.id, w.title, w.request_kind AS "requestKind",
           w.business_status AS "businessStatus", w.created_at AS "createdAt"
      FROM resolution.work_request w
     WHERE w.legacy_id IS NULL AND ($1::uuid IS NULL OR w.id = $1)
     ORDER BY w.created_at DESC, w.id DESC
     LIMIT $2 OFFSET $3
  )
  SELECT p.*, COALESCE(l.root_request_id, p.id) AS "rootId",
         l.parent_request_id AS "parentId",
         resolution.work_request_waiting_for_help(p.id) AS "waitingForHelp",
         EXISTS (
           SELECT FROM resolution.work_request_edge e
             JOIN resolution.work_request child ON child.id = e.child_work_request_id
            WHERE e.parent_work_request_id = p.id AND e.edge_type = 'blocked_by'
              AND e.valid_until = 'infinity'
              AND child.business_status NOT IN ('COMPLETED','CANCELLED')
         ) AS "hasOpenBlocker",
         ARRAY(SELECT role FROM resolution.request_role_eligibility
                WHERE request_id = p.id ORDER BY role) AS "eligibleRoles",
         c.id AS "claimId", c.state AS "claimState", c.role AS "claimRole",
         c.harness_job_id AS "jobId", j.state AS "jobState",
         o.outcome_type AS "outcomeType", o.evidence->>'disposition' AS disposition
    FROM page p
    LEFT JOIN resolution.work_request_lineage l ON l.request_id = p.id
    LEFT JOIN LATERAL (
      SELECT id, state, role, harness_job_id FROM resolution.work_request_claim
       WHERE request_id = p.id ORDER BY claimed_at DESC, id DESC LIMIT 1
    ) c ON true
    LEFT JOIN nebula.harness_jobs j ON j.job_id = c.harness_job_id
    LEFT JOIN resolution.work_request_outcome o ON o.claim_id = c.id
    ORDER BY p."createdAt" DESC, p.id DESC`;

// One statement gives the request, current links and attempt history the same
// snapshot. Only expose typed fields, never prompts, job output or raw evidence.
const DETAIL = `
  SELECT r.*,
    ARRAY(SELECT json_build_object(
            'type', e.edge_type, 'parentId', e.parent_work_request_id,
            'childId', e.child_work_request_id, 'resolved', a.resolved)
          FROM resolution.work_request_edge e
          LEFT JOIN resolution.work_request_assistance_answer a
            ON e.edge_type = 'blocked_by' AND a.parent_id = e.parent_work_request_id
           AND a.child_id = e.child_work_request_id
          WHERE (e.parent_work_request_id = r.id OR e.child_work_request_id = r.id)
            AND e.valid_until = 'infinity'
          ORDER BY e.created_at DESC, e.id DESC LIMIT 101) AS links,
    ARRAY(SELECT json_build_object(
            'claimId', c.id, 'role', c.role, 'state', c.state,
            'claimedAt', c.claimed_at, 'releasedAt', c.released_at,
            'jobId', c.harness_job_id, 'jobState', j.state, 'finishedAt', j.finished_at,
            'outcomeId', o.id, 'outcomeType', o.outcome_type, 'recordedAt', o.created_at,
            'disposition', o.evidence->>'disposition', 'decision', o.evidence->>'decision')
          FROM resolution.work_request_claim c
          LEFT JOIN nebula.harness_jobs j ON j.job_id = c.harness_job_id
          LEFT JOIN resolution.work_request_outcome o ON o.claim_id = c.id
          WHERE c.request_id = r.id
          ORDER BY c.claimed_at DESC, c.id DESC LIMIT 101) AS attempts
  FROM (${PAGE}) r`;

const KIND = 'relic-wr-reducer-board';
const MAX = 100;

interface BoardRow {
  id: string;
  title: string;
  businessStatus: string;
  waitingForHelp: boolean;
  hasOpenBlocker: boolean;
  claimRole: string | null;
  eligibleRoles: string[];
}

function boardState(row: BoardRow) {
  switch (row.businessStatus) {
    case 'COMPLETED': return { status: 'completed', progress: 1 };
    // Throttler has no separate cancellation column. Retain the reason.
    case 'CANCELLED': return { status: 'failed', currentStep: 'cancelled', errorState: 'CANCELLED' };
    case 'DISPATCHED': return { status: 'in_progress', currentStep: row.claimRole };
    default:
      if (row.waitingForHelp) return { status: 'blocked', currentStep: 'awaiting assistance' };
      if (row.hasOpenBlocker) return { status: 'blocked', currentStep: 'awaiting dependency' };
      return { status: 'pending', currentStep: row.eligibleRoles.join(', ') || null };
  }
}

function pageNumber(value: unknown, fallback: number) {
  if (value === undefined) return fallback;
  if (typeof value !== 'string' || !/^\d{1,10}$/.test(value)) return -1;
  return Number(value);
}

export function nativeReads(pool: Pool) {
  const list = (feed: boolean) => async (req: Request, res: Response) => {
    if (feed && req.query.kind !== KIND) {
      return res.status(400).json({ code: 'UNKNOWN_FEED_KIND', message: 'Unsupported Nebula feed kind' });
    }
    const limit = pageNumber(req.query.limit, MAX);
    const offset = pageNumber(req.query.offset, 0);
    if (limit < 1 || limit > MAX || offset < 0 || offset > 2147483647) {
      return res.status(400).json({ error: 'Expected limit 1–100 and a nonnegative 32-bit offset' });
    }
    try {
      const { rows } = await pool.query(PAGE, [null, limit + 1, offset]);
      const items = rows.slice(0, limit);
      const page = { limit, offset, hasMore: rows.length > limit };
      res.set('Cache-Control', 'no-store');
      if (!feed) return res.json({ ...page, items });
      const requests = items.map((row: BoardRow) => ({
        id: row.id, title: row.title, steps: [], ...boardState(row),
      }));
      const title = page.hasMore || offset ? `WorkRequests (offset ${offset}, limit ${limit})` : 'WorkRequests';
      return res.json({
        ...page, kind: KIND, fetchedAt: new Date().toISOString(), envelope: 'live',
        items: [{ requests, selection: null, title, envelope: 'live' }],
      });
    } catch {
      return res.status(503).json({ error: 'WorkRequest read unavailable' });
    }
  };

  const detail = async (req: Request, res: Response) => {
    const id = req.params.id;
    if (typeof id !== 'string' || !/^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/i.test(id)) {
      return res.status(400).json({ error: 'Expected a WorkRequest UUID' });
    }
    try {
      const { rows: [row] } = await pool.query(DETAIL, [id, 1, 0]);
      if (!row) return res.status(404).json({ error: 'Native WorkRequest not found' });
      res.set('Cache-Control', 'no-store');
      return res.json({
        ...row, links: row.links.slice(0, MAX), attempts: row.attempts.slice(0, MAX),
        moreLinks: row.links.length > MAX, moreAttempts: row.attempts.length > MAX,
      });
    } catch {
      return res.status(503).json({ error: 'WorkRequest read unavailable' });
    }
  };
  return { list: list(false), feed: list(true), detail };
}
