/**
 * tackle_ai_masking.ts — providers.api_key is a cleartext TEXT column.
 *
 * The control edge re-homes tackle-srv's AI config domain (Wave 3.5), so it
 * inherited the same exposure fixed in tackle-srv by PR #1130: `snapshot`,
 * `listProviders` and `getProvider` returned the raw key. These helpers are
 * the same policy, applied at the read boundary:
 *
 *   - reads hand back MASKED_API_KEY instead of the stored value;
 *   - a masked value coming back on save means "unchanged", never "store the
 *     mask" (the UI round-trips what it was given);
 *   - a delete-and-reinsert import fed a masked snapshot reinstates the key
 *     that was stored before the import rather than wiping every credential.
 *
 * Kept dependency-free so it is unit-testable without an HTTP context or a
 * live database.
 */

export const MASKED_API_KEY = '***REDACTED***'

/** Mask a provider row for a read surface. Rows with no key are left as-is. */
export function maskProvider<T extends { api_key?: string | null }>(row: T): T {
  if (!row || !row.api_key) return row
  return { ...row, api_key: MASKED_API_KEY }
}

export function isMaskedApiKey(value: unknown): boolean {
  return value === MASKED_API_KEY
}

export interface ApiKeyWrite {
  /** Value to insert; null for masked (the conflict clause keeps the stored key). */
  apiKey: string | null
  /** True when the caller sent the mask back — keep whatever is stored. */
  keepExisting: boolean
}

/** Resolve an api_key arriving on upsert. */
export function apiKeyForUpsert(incoming: unknown): ApiKeyWrite {
  if (isMaskedApiKey(incoming)) return { apiKey: null, keepExisting: true }
  return {
    apiKey: typeof incoming === 'string' && incoming !== '' ? incoming : null,
    keepExisting: false,
  }
}

/**
 * Resolve an api_key arriving on import. The import deletes and re-inserts
 * every provider, so masked entries must come from the pre-import snapshot.
 */
export function apiKeyForImport(
  incoming: unknown,
  storedKeys: ReadonlyMap<string, string | null>,
  providerId: string
): string | null {
  if (isMaskedApiKey(incoming)) return storedKeys.get(providerId) ?? null
  return typeof incoming === 'string' && incoming !== '' ? incoming : null
}
