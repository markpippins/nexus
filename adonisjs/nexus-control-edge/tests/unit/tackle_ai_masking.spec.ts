import { test } from '@japa/runner'
import {
  MASKED_API_KEY,
  apiKeyForImport,
  apiKeyForUpsert,
  isMaskedApiKey,
  maskProvider,
} from '#services/tackle_ai_masking'

/**
 * The control edge re-homes tackle-srv's AI config domain; PR #1130 masked
 * providers.api_key on tackle-srv's read surfaces and this is the same policy
 * for the edge. These are the behaviours that keep the key safe without
 * destroying it: mask on read, "masked" means unchanged on save, and a masked
 * snapshot fed to the delete-and-reinsert import reinstates the stored key.
 */
test.group('tackle ai provider masking — control edge', () => {
  test('maskProvider replaces a stored key', ({ assert }) => {
    const stored = { id: 'deepseek', name: 'DeepSeek', api_key: 'sk-live-123' }

    const masked = maskProvider(stored)

    assert.equal(masked.api_key, MASKED_API_KEY)
    assert.equal(masked.name, 'DeepSeek')
    // The input row is not mutated — the caller may still hold the raw row.
    assert.equal(stored.api_key, 'sk-live-123')
  })

  test('maskProvider leaves a provider with no key alone', ({ assert }) => {
    for (const apiKey of [null, '', undefined]) {
      const row = { id: 'ollama', api_key: apiKey }
      assert.deepEqual(maskProvider(row), row)
    }
  })

  test('a masked key coming back on upsert keeps the stored one', ({ assert }) => {
    assert.deepEqual(apiKeyForUpsert(MASKED_API_KEY), { apiKey: null, keepExisting: true })
    assert.isTrue(isMaskedApiKey(MASKED_API_KEY))
  })

  test('a real or absent key on upsert is written as given', ({ assert }) => {
    assert.deepEqual(apiKeyForUpsert('sk-new'), { apiKey: 'sk-new', keepExisting: false })
    assert.deepEqual(apiKeyForUpsert(null), { apiKey: null, keepExisting: false })
    assert.deepEqual(apiKeyForUpsert(undefined), { apiKey: null, keepExisting: false })
    assert.deepEqual(apiKeyForUpsert(''), { apiKey: null, keepExisting: false })
  })

  test('an import of a masked snapshot reinstates the pre-import keys', ({ assert }) => {
    const stored = new Map<string, string | null>([
      ['deepseek', 'sk-stored'],
      ['nvidia', null],
    ])

    assert.equal(apiKeyForImport(MASKED_API_KEY, stored, 'deepseek'), 'sk-stored')
    assert.isNull(apiKeyForImport(MASKED_API_KEY, stored, 'nvidia'))
    // A masked entry for a provider that did not exist before stores nothing.
    assert.isNull(apiKeyForImport(MASKED_API_KEY, stored, 'brand-new'))
  })

  test('an import carrying a real key stores that key', ({ assert }) => {
    const stored = new Map<string, string | null>([['deepseek', 'sk-stored']])

    assert.equal(apiKeyForImport('sk-imported', stored, 'deepseek'), 'sk-imported')
    assert.isNull(apiKeyForImport(undefined, stored, 'deepseek'))
  })
})
