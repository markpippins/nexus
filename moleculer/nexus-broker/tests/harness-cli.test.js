/**
 * Unit tests for agy + codex CLI execution support in worker.harness:
 *   - agy-cli.ts: argv construction, AGY_DEFAULT_MODEL, env parsing
 *   - codex-cli.ts: argv/stdin sentinel construction, CODEX_DEFAULT_MODEL, sandbox validation
 *   - harness-model.ts: bare vs opencode-prefixed model resolution & mixed-harness ladders
 *   - harness-stream.ts: agy/codex/opencode refusal & error detection + child execution
 *
 * Pure unit + local node child tests (no Postgres, Redis, Mongo, or network).
 */
const { test, describe } = require('node:test')
const assert = require('node:assert/strict')
const os = require('node:os')
const fs = require('node:fs')
const path = require('node:path')

const {
  AGY_DEFAULT_MODEL,
  AGY_HEADLESS_SSH_CONNECTION,
  agyArgs,
  agyModelFromEnv,
  buildAgySpawnEnv,
} = require('../lib/agy-cli.ts')

const {
  CODEX_DEFAULT_MODEL,
  CODEX_DEFAULT_SANDBOX,
  codexArgs,
  codexModelFromEnv,
  codexSandboxFromEnv,
} = require('../lib/codex-cli.ts')

const {
  usesBareModelIdentifier,
  resolveHarnessModelId,
  buildResolvedModelConfig,
  buildAttemptLadder,
} = require('../lib/harness-model.ts')

const {
  DEFAULT_REFUSAL_GRACE_MS,
  refusalGraceMsFromEnv,
  noteRefusal,
  refusalIsTerminal,
  refusalAbandonMessage,
  errorMessageFromEvent,
  scanOpencodeStream,
  errorMessagesOf,
  codexRefusalMessage,
  codexWarningMessage,
  scanCodexStream,
  codexErrorMessages,
  codexFinalText,
  codexTurnCompleted,
  codexMarksToStreamMarks,
  agyRefusalMessage,
  scanAgyStream,
  agyErrorMessages,
  agyFinalText,
  agyTurnCompleted,
  agyMarksToStreamMarks,
  detectHarness,
  scanHarnessStream,
  streamEndedInError,
  runHarnessChild,
} = require('../lib/harness-stream.ts')

describe('agy-cli argv & defaults', () => {
  test('AGY_DEFAULT_MODEL is gemini-4-carbon-medium', () => {
    assert.equal(AGY_DEFAULT_MODEL, 'gemini-4-carbon-medium')
  })

  test('default argv passes stream-json, default model, skip-permissions, and --print <prompt> last', () => {
    const argv = agyArgs({ prompt: 'hello world' })
    assert.deepEqual(argv, [
      '--output-format',
      'stream-json',
      '--model',
      'gemini-4-carbon-medium',
      '--dangerously-skip-permissions',
      '--print',
      'hello world',
    ])
    assert.equal(argv.includes('--agent'), false)
    assert.equal(argv.includes('--sandbox'), false)
    assert.equal(argv[argv.length - 2], '--print')
    assert.equal(argv[argv.length - 1], 'hello world')
  })

  test('prompt starting with dash stays safely after --print', () => {
    const argv = agyArgs({ model: 'gemini-4-argon-high', prompt: '--not-a-flag' })
    assert.equal(argv[argv.length - 2], '--print')
    assert.equal(argv[argv.length - 1], '--not-a-flag')
    assert.deepEqual(argv.slice(2, 4), ['--model', 'gemini-4-argon-high'])
  })

  test('blank/null/undefined models fall back to AGY_DEFAULT_MODEL and values are trimmed', () => {
    assert.equal(agyModelFromEnv(undefined), AGY_DEFAULT_MODEL)
    assert.equal(agyModelFromEnv(null), AGY_DEFAULT_MODEL)
    assert.equal(agyModelFromEnv('   '), AGY_DEFAULT_MODEL)
    assert.equal(agyModelFromEnv(' gemini-4-carbon-high '), 'gemini-4-carbon-high')
    assert.deepEqual(agyArgs({ model: '', prompt: 'x' }).slice(2, 4), ['--model', AGY_DEFAULT_MODEL])
    assert.deepEqual(agyArgs({ model: null, prompt: 'x' }).slice(2, 4), ['--model', AGY_DEFAULT_MODEL])
  })

  test('provider-qualified agy model ids are stripped to bare ids', () => {
    assert.equal(agyModelFromEnv('google/gemini-4-neon-high'), 'gemini-4-neon-high')
    assert.equal(agyModelFromEnv('agy/gemini-4-carbon-medium'), 'gemini-4-carbon-medium')
    assert.equal(agyModelFromEnv('google/agy/gemini-4-neon-high'), 'gemini-4-neon-high')
    assert.equal(agyModelFromEnv('google/'), AGY_DEFAULT_MODEL)
    assert.deepEqual(agyArgs({ model: 'google/gemini-4-neon-high', prompt: 'x' }).slice(2, 4), [
      '--model',
      'gemini-4-neon-high',
    ])
  })

  test('buildAgySpawnEnv sets synthetic SSH_CONNECTION on headless Linux without mutating baseEnv', () => {
    const base = {
      PATH: '/usr/bin',
      HARNESS_ROLE: 'engineer',
      NEXUS_AGENT_MODEL: 'gemini-4-carbon-medium',
    }
    const env = buildAgySpawnEnv(base, 'linux')
    assert.deepEqual(env, {
      PATH: '/usr/bin',
      HARNESS_ROLE: 'engineer',
      NEXUS_AGENT_MODEL: 'gemini-4-carbon-medium',
      SSH_CONNECTION: AGY_HEADLESS_SSH_CONNECTION,
    })
    assert.equal(env.SSH_CONNECTION, '127.0.0.1 0 127.0.0.1 22')
    assert.equal(base.SSH_CONNECTION, undefined)
  })

  test('buildAgySpawnEnv treats blank SSH_CONNECTION/SSH_TTY as unset on Linux', () => {
    const base = { SSH_CONNECTION: '', SSH_TTY: '   ' }
    const env = buildAgySpawnEnv(base, 'linux')
    assert.equal(env.SSH_CONNECTION, '127.0.0.1 0 127.0.0.1 22')
    assert.equal(base.SSH_CONNECTION, '')
  })

  test('buildAgySpawnEnv preserves existing SSH_CONNECTION or SSH_TTY and skips non-Linux', () => {
    const withConn = { SSH_CONNECTION: '10.0.0.1 51234 10.0.0.2 22' }
    const resConn = buildAgySpawnEnv(withConn, 'linux')
    assert.deepEqual(resConn, withConn)
    assert.notEqual(resConn, withConn)

    const withTty = { SSH_TTY: '/dev/pts/2' }
    const resTty = buildAgySpawnEnv(withTty, 'linux')
    assert.deepEqual(resTty, withTty)
    assert.equal(resTty.SSH_CONNECTION, undefined)

    assert.deepEqual(buildAgySpawnEnv({ HOME: '/Users/codex' }, 'darwin'), { HOME: '/Users/codex' })
    assert.deepEqual(buildAgySpawnEnv({ HOME: 'C:\\Users\\codex' }, 'win32'), { HOME: 'C:\\Users\\codex' })
  })
})

describe('codex-cli argv & defaults', () => {
  test('CODEX_DEFAULT_MODEL is gpt-5.6-luna and CODEX_DEFAULT_SANDBOX is danger-full-access', () => {
    assert.equal(CODEX_DEFAULT_MODEL, 'gpt-5.6-luna')
    assert.equal(CODEX_DEFAULT_SANDBOX, 'danger-full-access')
  })

  test('default argv emits exec --json --skip-git-repo-check --cd --model --sandbox --ephemeral -', () => {
    const argv = codexArgs({ workDir: '/tmp/wd' })
    assert.deepEqual(argv, [
      'exec',
      '--json',
      '--skip-git-repo-check',
      '--cd',
      '/tmp/wd',
      '--model',
      'gpt-5.6-luna',
      '--sandbox',
      'danger-full-access',
      '--ephemeral',
      '-',
    ])
    assert.equal(argv.includes('--agent'), false)
    assert.equal(argv.includes('--format'), false)
    assert.equal(argv[argv.length - 1], '-')
  })

  test('explicit model, sandbox, and persistSession=true are honored', () => {
    const argv = codexArgs({
      workDir: '/work/repo',
      model: ' gpt-5.6-pro ',
      sandbox: 'workspace-write',
      persistSession: true,
    })
    assert.deepEqual(argv, [
      'exec',
      '--json',
      '--skip-git-repo-check',
      '--cd',
      '/work/repo',
      '--model',
      'gpt-5.6-pro',
      '--sandbox',
      'workspace-write',
      '-',
    ])
    assert.equal(argv.includes('--ephemeral'), false)
  })

  test('codexModelFromEnv and codexSandboxFromEnv validate and fall back safely', () => {
    assert.equal(codexModelFromEnv(undefined), CODEX_DEFAULT_MODEL)
    assert.equal(codexModelFromEnv(''), CODEX_DEFAULT_MODEL)
    assert.equal(codexModelFromEnv('  gpt-5.4  '), 'gpt-5.4')
    assert.equal(codexModelFromEnv('codex/gpt-5.6-luna'), 'gpt-5.6-luna')
    assert.equal(codexModelFromEnv('openai/gpt-5.6-luna'), 'gpt-5.6-luna')
    assert.equal(codexModelFromEnv('codex/'), CODEX_DEFAULT_MODEL)
    assert.deepEqual(codexArgs({ workDir: '/workspace/wd', model: 'codex/gpt-5.6-luna' }).slice(5, 7), [
      '--model',
      'gpt-5.6-luna',
    ])
    assert.deepEqual(codexArgs({ workDir: '/workspace/wd', model: 'openai/gpt-5.6-luna' }).slice(5, 7), [
      '--model',
      'gpt-5.6-luna',
    ])

    assert.equal(codexSandboxFromEnv('read-only'), 'read-only')
    assert.equal(codexSandboxFromEnv('workspace-write'), 'workspace-write')
    assert.equal(codexSandboxFromEnv('danger-full-access'), 'danger-full-access')
    assert.equal(codexSandboxFromEnv('invalid-mode'), CODEX_DEFAULT_SANDBOX)
    assert.equal(codexSandboxFromEnv(undefined), CODEX_DEFAULT_SANDBOX)
    assert.equal(codexSandboxFromEnv(''), CODEX_DEFAULT_SANDBOX)
  })
})

describe('harness-model bare vs opencode-prefixed & ladder resolution', () => {
  test('usesBareModelIdentifier identifies agy, codex, and ollama harnesses/binaries', () => {
    assert.equal(usesBareModelIdentifier('harn-agy-cli'), true)
    assert.equal(usesBareModelIdentifier('harn-codex-cli'), true)
    assert.equal(usesBareModelIdentifier('harn-ollama'), true)
    assert.equal(usesBareModelIdentifier('', 'agy'), true)
    assert.equal(usesBareModelIdentifier('', 'codex'), true)
    assert.equal(usesBareModelIdentifier('', 'ollama'), true)
    assert.equal(usesBareModelIdentifier('harn-opencode'), false)
    assert.equal(usesBareModelIdentifier('harn-opencode', 'opencode'), false)
  })

  test('resolveHarnessModelId keeps bare model_identifier for harn-agy-cli and harn-codex-cli', () => {
    assert.equal(
      resolveHarnessModelId({
        harnessId: 'harn-agy-cli',
        providerId: 'prov-google',
        modelIdentifier: 'gemini-4-carbon-medium',
        opencodeProviderOverride: 'google',
      }),
      'gemini-4-carbon-medium',
    )
    assert.equal(
      resolveHarnessModelId({
        harnessId: 'harn-codex-cli',
        providerId: 'prov-openai',
        modelIdentifier: 'gpt-5.6-luna',
        opencodeProviderOverride: 'openai',
      }),
      'gpt-5.6-luna',
    )
    assert.equal(
      resolveHarnessModelId({
        harnessId: 'harn-agy-cli',
        providerId: 'prov-google',
        modelIdentifier: 'google/gemini-4-neon-high',
        opencodeProviderOverride: 'google',
      }),
      'gemini-4-neon-high',
    )
    assert.equal(
      resolveHarnessModelId({
        harnessId: 'harn-codex-cli',
        providerId: 'prov-codex',
        modelIdentifier: 'codex/gpt-5.6-luna',
        opencodeProviderOverride: 'codex',
      }),
      'gpt-5.6-luna',
    )
    assert.equal(
      resolveHarnessModelId({
        harnessId: 'harn-codex-cli',
        providerId: 'prov-openai',
        modelIdentifier: 'openai/gpt-5.6-luna',
        opencodeProviderOverride: 'openai',
      }),
      'gpt-5.6-luna',
    )
    assert.equal(
      resolveHarnessModelId({
        harnessId: 'harn-ollama',
        providerId: 'prov-ollama',
        modelIdentifier: 'qwen2.5-coder',
      }),
      'qwen2.5-coder',
    )
  })

  test('resolveHarnessModelId prefixes provider/model for harn-opencode', () => {
    assert.equal(
      resolveHarnessModelId({
        harnessId: 'harn-opencode',
        providerId: 'prov-1783906359513',
        modelIdentifier: 'z-ai/glm-5.3-flash',
      }),
      'nvidia/z-ai/glm-5.3-flash',
    )
    assert.equal(
      resolveHarnessModelId({
        harnessId: 'harn-opencode',
        providerId: 'prov-opencode',
        modelIdentifier: 'big-pickle',
      }),
      'opencode/big-pickle',
    )
    assert.equal(
      resolveHarnessModelId({
        harnessId: 'harn-opencode',
        providerId: 'prov-custom',
        modelIdentifier: 'my-model',
        opencodeProviderOverride: 'custom-prov',
      }),
      'custom-prov/my-model',
    )
  })

  test('buildResolvedModelConfig & buildAttemptLadder preserve per-rung harness_id and bare vs prefixed model ids', () => {
    const resolved = buildResolvedModelConfig([
      {
        priority: 20,
        model_identifier: 'gpt-5.6-luna',
        provider_id: 'prov-openai',
        provider_config_json: JSON.stringify({ opencodeProvider: 'openai' }),
        harness_id: 'harn-codex-cli',
        invocation_semantics: JSON.stringify({ binary: 'codex' }),
      },
      {
        priority: 10,
        model_identifier: 'gemini-4-carbon-medium',
        provider_id: 'prov-google',
        provider_config_json: JSON.stringify({ opencodeProvider: 'google' }),
        harness_id: 'harn-agy-cli',
        invocation_semantics: JSON.stringify({ binary: 'agy' }),
      },
      {
        priority: 30,
        model_identifier: 'z-ai/glm-5.3-flash',
        provider_id: 'prov-1783906359513',
        harness_id: 'harn-opencode',
        invocation_semantics: JSON.stringify({ binary: 'opencode' }),
      },
    ])

    assert.ok(resolved)
    assert.equal(resolved.harness_id, 'harn-agy-cli')
    assert.equal(resolved.opencode_model_id, 'gemini-4-carbon-medium')
    assert.equal(resolved.fallback_models.length, 2)
    assert.equal(resolved.fallback_models[0].harness_id, 'harn-codex-cli')
    assert.equal(resolved.fallback_models[0].opencode_model_id, 'gpt-5.6-luna')
    assert.equal(resolved.fallback_models[1].harness_id, 'harn-opencode')
    assert.equal(resolved.fallback_models[1].opencode_model_id, 'nvidia/z-ai/glm-5.3-flash')

    const ladder = buildAttemptLadder({
      resolvedModel: resolved,
      defaultHarnessId: 'harn-agy-cli',
    })
    assert.deepEqual(ladder, [
      {
        source: 'primary',
        harness_id: 'harn-agy-cli',
        model: 'gemini-4-carbon-medium',
        model_identifier: 'gemini-4-carbon-medium',
      },
      {
        source: 'fallback',
        harness_id: 'harn-codex-cli',
        model: 'gpt-5.6-luna',
        model_identifier: 'gpt-5.6-luna',
      },
      {
        source: 'fallback',
        harness_id: 'harn-opencode',
        model: 'nvidia/z-ai/glm-5.3-flash',
        model_identifier: 'z-ai/glm-5.3-flash',
      },
    ])
  })

  test('buildResolvedModelConfig & buildAttemptLadder preserve Codex-first priority order (0=codex -> 1=opencode -> 2=agy)', () => {
    const resolved = buildResolvedModelConfig([
      {
        priority: 2,
        model_identifier: 'gemini-4-carbon-medium',
        provider_id: 'prov-google',
        provider_config_json: JSON.stringify({ opencodeProvider: 'google' }),
        harness_id: 'harn-agy-cli',
        invocation_semantics: JSON.stringify({ binary: 'agy' }),
      },
      {
        priority: 0,
        model_identifier: 'gpt-5.6-luna',
        provider_id: 'prov-codex',
        provider_config_json: JSON.stringify({ opencodeProvider: 'codex' }),
        harness_id: 'harn-codex-cli',
        invocation_semantics: JSON.stringify({ binary: 'codex' }),
      },
      {
        priority: 1,
        model_identifier: 'big-pickle',
        provider_id: 'prov-opencode',
        provider_config_json: JSON.stringify({ opencodeProvider: 'opencode' }),
        harness_id: 'harn-opencode',
        invocation_semantics: JSON.stringify({ binary: 'opencode' }),
      },
    ])

    assert.ok(resolved)
    const ladder = buildAttemptLadder({
      resolvedModel: resolved,
      defaultHarnessId: 'harn-opencode',
    })
    assert.deepEqual(
      ladder.map((r) => `${r.source}:${r.harness_id}:${r.model}`),
      [
        'primary:harn-codex-cli:gpt-5.6-luna',
        'fallback:harn-opencode:opencode/big-pickle',
        'fallback:harn-agy-cli:gemini-4-carbon-medium',
      ],
    )
  })

  test('buildAttemptLadder respects harnessIdOverride for bare model resolution without clobbering fallback harnesses', () => {
    const resolved = buildResolvedModelConfig([
      {
        priority: 10,
        model_identifier: 'gpt-5.6-luna',
        provider_id: 'prov-openai',
        provider_config_json: { opencodeProvider: 'openai' },
        harness_id: 'harn-opencode',
        invocation_semantics: { binary: 'opencode' },
      },
      {
        priority: 20,
        model_identifier: 'gemini-4-carbon-medium',
        provider_id: 'prov-google',
        provider_config_json: { opencodeProvider: 'google' },
        harness_id: 'harn-agy-cli',
        invocation_semantics: { binary: 'agy' },
      },
    ])

    // Overriding primary to harn-codex-cli must strip the opencode prefix and pass bare model_identifier
    const ladder = buildAttemptLadder({
      resolvedModel: resolved,
      defaultHarnessId: 'harn-opencode',
      harnessIdOverride: 'harn-codex-cli',
    })
    assert.equal(ladder[0].harness_id, 'harn-codex-cli')
    assert.equal(ladder[0].model, 'gpt-5.6-luna')
    assert.equal(ladder[1].harness_id, 'harn-agy-cli')
    assert.equal(ladder[1].model, 'gemini-4-carbon-medium')
  })

  test('fallback with empty harness_id inherits defaultHarnessId rather than hardcoding harn-opencode', () => {
    const resolved = buildResolvedModelConfig([
      {
        priority: 10,
        model_identifier: 'gemini-4-carbon-medium',
        provider_id: 'prov-google',
        provider_config_json: { opencodeProvider: 'google' },
        harness_id: 'harn-agy-cli',
      },
      {
        priority: 20,
        model_identifier: 'gemini-4-argon-high',
        provider_id: 'prov-google',
        provider_config_json: { opencodeProvider: 'google' },
        harness_id: '',
      },
    ])
    const ladder = buildAttemptLadder({
      resolvedModel: resolved,
      defaultHarnessId: 'harn-agy-cli',
    })
    assert.equal(ladder[1].harness_id, 'harn-agy-cli')
    assert.equal(ladder[1].model, 'gemini-4-argon-high')
  })
})

describe('codex & agy refusal and stream error detection', () => {
  test('codexRefusalMessage matches error/turn.failed and ignores item.completed config warnings', () => {
    assert.equal(
      codexRefusalMessage({ type: 'error', message: '  insufficient_quota  ' }),
      'insufficient_quota',
    )
    assert.equal(
      codexRefusalMessage({ type: 'turn.failed', error: { message: 'rate limited' } }),
      'rate limited',
    )
    assert.equal(codexRefusalMessage({ type: 'turn.failed', error: {} }), null)
    // Advisory item.completed error must NOT trigger refusal
    const warningEv = {
      type: 'item.completed',
      item: { type: 'error', message: 'Codex is ignoring 2 unrecognized configuration settings.' },
    }
    assert.equal(codexRefusalMessage(warningEv), null)
    assert.equal(
      codexWarningMessage(warningEv),
      'Codex is ignoring 2 unrecognized configuration settings.',
    )
  })

  test('scanCodexStream parses success stream and collapses duplicate errors', () => {
    const okStream = [
      '{"type":"thread.started","thread_id":"t-1"}',
      '{"type":"item.completed","item":{"id":"item_0","type":"error","message":"Codex is ignoring 1 setting"}}',
      '{"type":"turn.started"}',
      '{"type":"item.completed","item":{"id":"item_1","type":"agent_message","text":""}}',
      '{"type":"item.completed","item":{"id":"item_2","type":"agent_message","text":"done"}}',
      '{"type":"turn.completed"}',
    ].join('\n')
    const okMarks = scanCodexStream(okStream)
    assert.deepEqual(codexErrorMessages(okMarks), [])
    assert.equal(codexFinalText(okMarks), 'done')
    assert.equal(codexTurnCompleted(okMarks), true)
    assert.equal(streamEndedInError(codexMarksToStreamMarks(okMarks)), null)

    const failedStream = [
      '{"type":"turn.started"}',
      '{"type":"error","message":"model unsupported"}',
      '{"type":"turn.failed","error":{"message":"model unsupported"}}',
    ].join('\n')
    const failMarks = scanCodexStream(failedStream)
    assert.deepEqual(codexErrorMessages(failMarks), ['codex error: model unsupported'])
    assert.equal(codexTurnCompleted(failMarks), false)
    assert.deepEqual(streamEndedInError(codexMarksToStreamMarks(failMarks)), {
      kind: 'error',
      message: 'codex error: model unsupported',
    })
  })

  test('scanAgyStream & agyErrorMessages parse success and dedupe ERROR results', () => {
    const okStream = [
      '{"event":"init","init":{"model":"gemini-4-carbon-medium","cwd":"/tmp"}}',
      '{"event":"step_update","step_update":{"step_index":1,"state":"ACTIVE","step_type":"agent_response","text_delta":"AGY"}}',
      '{"event":"step_update","step_update":{"step_index":1,"state":"DONE","step_type":"agent_response","text_delta":"_OK\\n"}}',
      '{"event":"result","result":{"status":"SUCCESS","response":"AGY_OK\\n"}}',
    ].join('\n')
    const okMarks = scanAgyStream(okStream)
    assert.deepEqual(agyErrorMessages(okMarks), [])
    assert.equal(agyFinalText(okMarks), 'AGY_OK\n')
    assert.equal(agyTurnCompleted(okMarks), true)
    assert.equal(streamEndedInError(agyMarksToStreamMarks(okMarks)), null)
    assert.equal(detectHarness(okStream), 'agy')

    const errEv = { event: 'result', result: { status: 'ERROR', error: 'invalid model selection' } }
    assert.equal(agyRefusalMessage(errEv), 'invalid model selection')
    assert.equal(agyRefusalMessage({ event: 'result', result: { status: 'SUCCESS', response: 'ok' } }), null)

    const failStream = [
      JSON.stringify(errEv),
      JSON.stringify(errEv),
    ].join('\n')
    const failMarks = scanAgyStream(failStream)
    assert.deepEqual(agyErrorMessages(failMarks), ['agy error: invalid model selection'])
    assert.equal(agyTurnCompleted(failMarks), false)
    assert.deepEqual(streamEndedInError(agyMarksToStreamMarks(failMarks)), {
      kind: 'error',
      message: 'agy error: invalid model selection',
    })
    assert.deepEqual(agyErrorMessages(scanAgyStream('{"event":"result","result":{"status":"ERROR"}}')), [
      'agy error: run failed',
    ])
  })

  test('shared stream readers detect opencode, codex, and agy envelopes', () => {
    const ocErr = '{"type":"error","error":{"data":{"statusCode":429,"message":"quota exceeded"}}}'
    assert.equal(errorMessageFromEvent(JSON.parse(ocErr)), 'opencode error (429): quota exceeded')
    assert.deepEqual(errorMessagesOf(scanOpencodeStream(ocErr)), ['opencode error (429): quota exceeded'])
    assert.deepEqual(scanHarnessStream(ocErr), [{ kind: 'error', message: 'opencode error (429): quota exceeded' }])

    assert.equal(detectHarness('{"type":"turn.started"}\n'), 'codex')
    assert.equal(detectHarness('{"event":"result","result":{"status":"ERROR","error":"nope"}}'), 'agy')
    assert.equal(detectHarness('{"type":"step_finish","part":{"reason":"stop"}}'), 'opencode')
  })

  test('refusal grace window helpers keep first timestamp and format abandon message', () => {
    assert.equal(refusalGraceMsFromEnv(undefined), DEFAULT_REFUSAL_GRACE_MS)
    assert.equal(refusalGraceMsFromEnv('0'), 0)
    assert.equal(refusalGraceMsFromEnv('bad'), DEFAULT_REFUSAL_GRACE_MS)

    const w1 = noteRefusal(null, 'rate limited', 1000)
    const w2 = noteRefusal(w1, 'second error', 4000)
    assert.equal(w2.firstSeenAt, 1000)
    assert.equal(w2.message, 'rate limited')
    assert.equal(refusalIsTerminal(w2, 5999, 5000), false)
    assert.equal(refusalIsTerminal(w2, 6000, 5000), true)
    assert.match(refusalAbandonMessage(w2, 6000, 'codex'), /codex was refused by the provider after 5000ms.*rate limited/)
  })
})

describe('runHarnessChild process execution (stdin vs argv, cwd, refusal failover)', () => {
  test('codex path pipes prompt on stdin and closes EOF', async () => {
    const script = [
      'let data = "";',
      'process.stdin.setEncoding("utf8");',
      'process.stdin.on("data", (c) => { data += c; });',
      'process.stdin.on("end", () => {',
      '  console.log(JSON.stringify({ type: "item.completed", item: { type: "agent_message", text: "STDIN:" + data } }));',
      '  console.log(JSON.stringify({ type: "turn.completed" }));',
      '});',
    ].join('\n')

    const res = await runHarnessChild({
      bin: process.execPath,
      args: ['-e', script],
      workDir: os.tmpdir(),
      env: process.env,
      stdinContent: 'prompt via stdin',
      timeoutMs: 5000,
      label: 'codex',
      streamErrors: (out) => codexErrorMessages(scanCodexStream(out)),
      streamTerminalMarks: (out) => codexMarksToStreamMarks(scanCodexStream(out)),
    })

    assert.equal(res.exitCode, 0)
    assert.equal(codexFinalText(scanCodexStream(res.stdout)), 'STDIN:prompt via stdin')
  })

  test('agy path delivers prompt via --print argv and runs in workDir cwd', async () => {
    const tmpDir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'agy-cwd-')))
    try {
      const script = [
        'const printIdx = process.argv.indexOf("--print");',
        'const prompt = printIdx >= 0 ? process.argv[printIdx + 1] : "";',
        'console.log(JSON.stringify({ event: "result", result: { status: "SUCCESS", response: JSON.stringify({ cwd: process.cwd(), prompt }) } }));',
      ].join('\n')
      const args = ['-e', script, '--', ...agyArgs({ model: 'gemini-4-carbon-medium', prompt: 'hello agy' })]

      const res = await runHarnessChild({
        bin: process.execPath,
        args,
        workDir: tmpDir,
        env: process.env,
        timeoutMs: 5000,
        label: 'agy',
        streamErrors: (out) => agyErrorMessages(scanAgyStream(out)),
        streamTerminalMarks: (out) => agyMarksToStreamMarks(scanAgyStream(out)),
      })

      assert.equal(res.exitCode, 0)
      const parsed = JSON.parse(agyFinalText(scanAgyStream(res.stdout)))
      assert.equal(parsed.cwd, tmpDir)
      assert.equal(parsed.prompt, 'hello agy')
    } finally {
      fs.rmSync(tmpDir, { recursive: true, force: true })
    }
  })

  test('codex refusal abandons hung child quickly with exitCode=1 while config warning succeeds', async () => {
    // 1. Hung refusal -> killed after short grace window
    const hangOnRefusal = [
      'console.log(JSON.stringify({ type: "error", message: "insufficient_quota" }));',
      'setTimeout(() => {}, 30000);',
    ].join('\n')
    const refused = await runHarnessChild({
      bin: process.execPath,
      args: ['-e', hangOnRefusal],
      workDir: os.tmpdir(),
      env: process.env,
      stdinContent: 'hi',
      timeoutMs: 10000,
      refusalGraceMs: 50,
      refusalPollMs: 25,
      label: 'codex',
      onJsonLine: (ev, { markOutput, markRefusal }) => {
        const msg = codexRefusalMessage(ev)
        if (msg) markRefusal(msg)
        if (ev?.type === 'item.completed' && ev?.item?.type === 'agent_message' && ev?.item?.text?.trim()) {
          markOutput()
        }
      },
      streamErrors: (out) => codexErrorMessages(scanCodexStream(out)),
      streamTerminalMarks: (out) => codexMarksToStreamMarks(scanCodexStream(out)),
    })
    assert.equal(refused.exitCode, 1)
    assert.equal(refused.refused, true)
    assert.match(refused.stderr, /insufficient_quota/)

    // 2. Config warning (item.completed type=error) followed by healthy output -> exit 0
    const warnThenOk = [
      'console.log(JSON.stringify({ type: "item.completed", item: { type: "error", message: "Codex is ignoring 2 unrecognized configuration settings." } }));',
      'setTimeout(() => {',
      '  console.log(JSON.stringify({ type: "item.completed", item: { type: "agent_message", text: "ok" } }));',
      '  console.log(JSON.stringify({ type: "turn.completed" }));',
      '}, 120);',
    ].join('\n')
    const healthy = await runHarnessChild({
      bin: process.execPath,
      args: ['-e', warnThenOk],
      workDir: os.tmpdir(),
      env: process.env,
      stdinContent: 'hi',
      timeoutMs: 5000,
      refusalGraceMs: 50,
      refusalPollMs: 25,
      label: 'codex',
      onJsonLine: (ev, { markOutput, markRefusal }) => {
        const msg = codexRefusalMessage(ev)
        if (msg) markRefusal(msg)
        if (ev?.type === 'item.completed' && ev?.item?.type === 'agent_message' && ev?.item?.text?.trim()) {
          markOutput()
        }
      },
      streamErrors: (out) => codexErrorMessages(scanCodexStream(out)),
      streamTerminalMarks: (out) => codexMarksToStreamMarks(scanCodexStream(out)),
    })
    assert.equal(healthy.exitCode, 0)
    assert.equal(healthy.refused, false)
  })

  test('exit-0 agy ERROR result and codex turn.failed promote to exitCode=1 so failover triggers', async () => {
    const agyRes = await runHarnessChild({
      bin: process.execPath,
      args: ['-e', 'console.log(JSON.stringify({ event: "result", result: { status: "ERROR", error: "model unavailable" } }));'],
      workDir: os.tmpdir(),
      env: process.env,
      timeoutMs: 5000,
      label: 'agy',
      streamErrors: (out) => agyErrorMessages(scanAgyStream(out)),
      streamTerminalMarks: (out) => agyMarksToStreamMarks(scanAgyStream(out)),
    })
    assert.equal(agyRes.exitCode, 1)
    assert.match(agyRes.stderr, /agy error: model unavailable/)

    const codexRes = await runHarnessChild({
      bin: process.execPath,
      args: ['-e', 'console.log(JSON.stringify({ type: "turn.failed", error: { message: "upstream 503" } }));'],
      workDir: os.tmpdir(),
      env: process.env,
      stdinContent: 'hi',
      timeoutMs: 5000,
      label: 'codex',
      streamErrors: (out) => codexErrorMessages(scanCodexStream(out)),
      streamTerminalMarks: (out) => codexMarksToStreamMarks(scanCodexStream(out)),
    })
    assert.equal(codexRes.exitCode, 1)
    assert.match(codexRes.stderr, /codex error: upstream 503/)
  })
})
