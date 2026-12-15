/**
 * Unit: the agent-record metadata namespace ruling (src/metadata-namespace.ts).
 *
 * The ruling makes component-owned metadata keys canonical (`<owner>.<key>`)
 * and refuses the legacy bare spellings at write time. The guard must be
 * narrow: only the keys a component owns are refused — a record's own
 * free-form prose (`pr`, `branch`, `verdict`) is not a contract this service
 * can rename, and refusing it would break every existing writer.
 */

import { describe, expect, it } from 'vitest';
import {
  LEGACY_OWNED_KEYS,
  METADATA_OWNERS,
  isCanonicalMetadataKey,
  metadataNamespaceError,
} from './metadata-namespace';

describe('metadataNamespaceError', () => {
  it('accepts metadata that is not a plain object', () => {
    expect(metadataNamespaceError(null)).toBeNull();
    expect(metadataNamespaceError(undefined)).toBeNull();
    expect(metadataNamespaceError('record.retired')).toBeNull();
    expect(metadataNamespaceError(['retired'])).toBeNull();
  });

  it('accepts an object with no component-owned keys', () => {
    expect(metadataNamespaceError({ pr: 1123, branch: 'coverage-nebula-small' })).toBeNull();
    expect(metadataNamespaceError({})).toBeNull();
  });

  it('accepts canonical owner-prefixed keys', () => {
    expect(
      metadataNamespaceError({ 'record.retired': true, 'harness.job_id': 'job-1' }),
    ).toBeNull();
  });

  it('refuses a legacy key and names its canonical replacement', () => {
    const error = metadataNamespaceError({ retired: true });
    expect(error).toContain('retired -> record.retired');
    expect(error).toContain('metadata namespace ruling, item 6');
  });

  it('reports every offending key, not only the first', () => {
    const error = metadataNamespaceError({
      corrections: 2,
      snapshot_purpose: 'backfill',
      _migrated_from: '/old',
      pr: 1123,
    });
    expect(error).toContain('corrections -> correction.claims');
    expect(error).toContain('snapshot_purpose -> snapshot.purpose');
    expect(error).toContain('_migrated_from -> migration.origin_path');
    expect(error).not.toContain('pr ->');
  });

  it('pins the legacy -> canonical map for every owner', () => {
    for (const [legacy, canonical] of Object.entries(LEGACY_OWNED_KEYS)) {
      expect(metadataNamespaceError({ [legacy]: 1 })).toContain(`${legacy} -> ${canonical}`);
    }
  });

  it('keeps the legacy map immutable', () => {
    expect(Object.isFrozen(LEGACY_OWNED_KEYS)).toBe(true);
  });
});

describe('isCanonicalMetadataKey', () => {
  it('accepts a key whose prefix is one of the declared owners', () => {
    for (const owner of METADATA_OWNERS) {
      expect(isCanonicalMetadataKey(`${owner}.anything`)).toBe(true);
    }
  });

  it('rejects an unprefixed key', () => {
    expect(isCanonicalMetadataKey('retired')).toBe(false);
    expect(isCanonicalMetadataKey('')).toBe(false);
  });

  it('rejects a leading dot and an unknown owner', () => {
    expect(isCanonicalMetadataKey('.retired')).toBe(false);
    expect(isCanonicalMetadataKey('someone.retired')).toBe(false);
  });

  it('only reads the first dot-separated segment as the owner', () => {
    expect(isCanonicalMetadataKey('record.retired.again')).toBe(true);
  });

  it('pins the closed owner set', () => {
    expect(METADATA_OWNERS).toEqual([
      'record',
      'correction',
      'snapshot',
      'migration',
      'repair',
      'harness',
    ]);
    expect(Object.isFrozen(METADATA_OWNERS)).toBe(true);
  });
});
