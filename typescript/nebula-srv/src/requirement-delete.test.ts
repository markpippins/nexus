/**
 * Unit: the P4a requirement-delete guard (src/requirement-delete.ts).
 *
 * The module is the service-side half of V222's delete ruling: probe whether
 * the canonical guard is installed, ask it which requirements in the set are
 * still referenced, then delete leaf-first through the canonical function (or
 * through the transition view before the migration is applied). Every path
 * here is a decision that can destroy rows, so each one is pinned against a
 * recording pool stub rather than a live database.
 *
 * HERMETIC: `Queryable` is a one-method interface, so the tests hand it a
 * pool-like recorder. No pg import, no connection, no transaction.
 */

import { describe, expect, it } from 'vitest';
import {
  BLOCKERS_SQL,
  DELETE_SET_SQL,
  FALLBACK_DELETE_SQL,
  GUARD_PROBE_SQL,
  REQUIREMENT_DELETE_BLOCKED_CODE,
  RequirementDeleteBlocked,
  blockedRequirements,
  deleteRequirementSet,
  deleteRequirements,
  requirementDeleteConflict,
  requirementDeleteGuardInstalled,
  requirementDeleteSuccess,
  requirementIdsInScope,
  type RequirementDeleteRow,
} from './requirement-delete';

/** A Queryable that records calls and answers from a per-SQL queue. */
function recorder(answers: RequirementDeleteRow[] = []) {
  const calls: Array<{ text: string; values?: any[] }> = [];
  return {
    calls,
    async query(text: string, values?: any[]): Promise<RequirementDeleteRow> {
      calls.push({ text, values });
      return answers.shift() ?? { rows: [] };
    },
  };
}

describe('requirementDeleteGuardInstalled', () => {
  it('reports an installed guard when the probe row says so', async () => {
    const db = recorder([{ rows: [{ installed: true }] }]);
    await expect(requirementDeleteGuardInstalled(db)).resolves.toBe(true);
    expect(db.calls[0].text).toBe(GUARD_PROBE_SQL);
  });

  it('treats a missing row (pre-V222) as not installed', async () => {
    const db = recorder([{ rows: [] }]);
    await expect(requirementDeleteGuardInstalled(db)).resolves.toBe(false);
  });

  it('treats a null installed flag as not installed', async () => {
    const db = recorder([{ rows: [{ installed: null }] }]);
    await expect(requirementDeleteGuardInstalled(db)).resolves.toBe(false);
  });
});

describe('requirementIdsInScope', () => {
  it('reads the scope column and normalizes ids to strings', async () => {
    const db = recorder([{ rows: [{ id: 7 }, { id: 'eight' }] }]);
    await expect(requirementIdsInScope(db, 'system_id', 'sys-1')).resolves.toEqual(['7', 'eight']);
    expect(db.calls[0].text).toContain('nebula.requirements WHERE system_id = $1');
    expect(db.calls[0].values).toEqual(['sys-1']);
  });

  it('passes the requested hierarchy column through', async () => {
    const db = recorder([{ rows: [] }]);
    await requirementIdsInScope(db, 'feature_id', 'feat-9');
    expect(db.calls[0].text).toContain('feature_id = $1');
  });
});

describe('blockedRequirements', () => {
  it('does not query when the set is empty', async () => {
    const db = recorder();
    await expect(blockedRequirements(db, [])).resolves.toEqual([]);
    expect(db.calls).toHaveLength(0);
  });

  it('passes the ids as both the set and the also-deleting cascade', async () => {
    const db = recorder([
      { rows: [{ id: 'req-1', blockers: { specs: ['spec-9'] } }] },
    ]);
    await expect(blockedRequirements(db, ['req-1'])).resolves.toEqual([
      { requirementId: 'req-1', blockers: { specs: ['spec-9'] } },
    ]);
    expect(db.calls[0].text).toBe(BLOCKERS_SQL);
    expect(db.calls[0].values).toEqual([['req-1'], ['req-1']]);
  });
});

describe('deleteRequirements', () => {
  it('deletes nothing without ids', async () => {
    const db = recorder();
    await expect(deleteRequirements(db, [], true)).resolves.toBe(0);
    expect(db.calls).toHaveLength(0);
  });

  it('uses the canonical set delete when the guard is installed', async () => {
    const db = recorder([{ rows: [{ deleted: 4 }] }]);
    await expect(deleteRequirements(db, ['a', 'b'], true)).resolves.toBe(4);
    expect(db.calls[0].text).toBe(DELETE_SET_SQL);
    expect(db.calls[0].values).toEqual([['a', 'b']]);
  });

  it('treats a missing deleted count as zero', async () => {
    const db = recorder([{ rows: [{}] }]);
    await expect(deleteRequirements(db, ['a'], true)).resolves.toBe(0);
  });

  it('falls back to the transition view before V222', async () => {
    const db = recorder([{ rows: [{ id: 'a' }, { id: 'b' }] }]);
    await expect(deleteRequirements(db, ['a', 'b'], false)).resolves.toBe(2);
    expect(db.calls[0].text).toBe(FALLBACK_DELETE_SQL);
  });
});

describe('deleteRequirementSet', () => {
  it('refuses with the blocking references instead of deleting', async () => {
    const db = recorder([
      { rows: [{ installed: true }] },
      { rows: [{ id: 'req-1', blockers: { work_requests: ['wr-3'] } }] },
    ]);
    const error = await deleteRequirementSet(db, ['req-1'], 'System sys-1').catch((e) => e);
    expect(error).toBeInstanceOf(RequirementDeleteBlocked);
    expect(error.message).toBe(
      'System sys-1 has requirements that are still referenced and cannot be deleted',
    );
    expect(error.blockers).toEqual([
      { requirementId: 'req-1', blockers: { work_requests: ['wr-3'] } },
    ]);
    // Probe + blocker read only: the delete must never run on a refusal.
    expect(db.calls).toHaveLength(2);
    expect(db.calls.some((c) => c.text === DELETE_SET_SQL)).toBe(false);
  });

  it('deletes the set once the guard reports no blockers', async () => {
    const db = recorder([
      { rows: [{ installed: true }] },
      { rows: [] },
      { rows: [{ deleted: 2 }] },
    ]);
    await expect(deleteRequirementSet(db, ['a', 'b'], 'Feature feat-1')).resolves.toBe(2);
    expect(db.calls.map((c) => c.text)).toEqual([GUARD_PROBE_SQL, BLOCKERS_SQL, DELETE_SET_SQL]);
  });

  it('skips the blocker query entirely before V222 and deletes via the view', async () => {
    const db = recorder([
      { rows: [{ installed: false }] },
      { rows: [{ id: 'a' }] },
    ]);
    await expect(deleteRequirementSet(db, ['a'], 'Subsystem sub-1')).resolves.toBe(1);
    expect(db.calls.map((c) => c.text)).toEqual([GUARD_PROBE_SQL, FALLBACK_DELETE_SQL]);
  });
});

describe('requirementDeleteConflict', () => {
  it('maps the service-side refusal to its 409 payload', () => {
    const err = new RequirementDeleteBlocked('still referenced', [
      { requirementId: 'req-1', blockers: { specs: ['spec-1'] } },
    ]);
    expect(requirementDeleteConflict(err)).toEqual({
      error: 'still referenced',
      blockers: [{ requirementId: 'req-1', blockers: { specs: ['spec-1'] } }],
    });
  });

  it('parses the trigger refusal detail into blockers', () => {
    const err = {
      code: 'P4A01',
      message: 'requirement delete blocked',
      detail: JSON.stringify({ requirementId: 'req-2', blockers: { plans: ['p-1'] } }),
    };
    expect(requirementDeleteConflict(err)).toEqual({
      error: 'requirement delete blocked',
      blockers: [{ requirementId: 'req-2', blockers: { plans: ['p-1'] } }],
    });
  });

  it('answers a trigger refusal with unparseable detail without blockers', () => {
    expect(
      requirementDeleteConflict({ code: 'P4A01', message: 'blocked', detail: '{not json' }),
    ).toEqual({ error: 'blocked', blockers: [] });
  });

  it('answers a trigger refusal with no detail without blockers', () => {
    expect(requirementDeleteConflict({ code: 'P4A01', message: 'blocked' })).toEqual({
      error: 'blocked',
      blockers: [],
    });
  });

  it('answers a trigger refusal whose detail names no requirement without blockers', () => {
    expect(
      requirementDeleteConflict({
        code: 'P4A01',
        message: 'blocked',
        detail: JSON.stringify({ blockers: { specs: ['s'] } }),
      }),
    ).toEqual({ error: 'blocked', blockers: [] });
  });

  it('fills an absent blockers map when the detail names only the requirement', () => {
    expect(
      requirementDeleteConflict({
        code: 'P4A01',
        message: 'blocked',
        detail: JSON.stringify({ requirementId: 'req-3' }),
      }),
    ).toEqual({ error: 'blocked', blockers: [{ requirementId: 'req-3', blockers: {} }] });
  });

  it('maps a residual FK violation to a conflict with no blockers', () => {
    expect(requirementDeleteConflict({ code: '23503' })).toEqual({
      error: 'A requirement in this delete is still referenced',
      blockers: [],
    });
  });

  it('leaves unrelated failures as server faults', () => {
    expect(requirementDeleteConflict({ code: '42P01' })).toBeNull();
    expect(requirementDeleteConflict(null)).toBeNull();
  });
});

describe('requirementDeleteSuccess', () => {
  it('reports what was removed', () => {
    expect(requirementDeleteSuccess(3)).toEqual({ ok: true, deletedRequirements: 3 });
  });
});

describe('contract constants', () => {
  it('expose the conflict discriminator the surfaces share', () => {
    expect(REQUIREMENT_DELETE_BLOCKED_CODE).toBe('requirement_delete_blocked');
  });
});
