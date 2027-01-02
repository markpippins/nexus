#!/usr/bin/env node
/**
 * Offline Specification Package CLI (Plan #8261701, NC-06 Phase 1).
 *
 * Strictly offline (zero network push; respects Titanium air-gap / isolation).
 * Subcommands:
 *   export  --peers-config <path> --peer <id> --spec-ids <a,b> --as-of <iso> --out <file>
 *           --source-instance <id> --source-file <fixture.json> [--signed-at <iso>]
 *           --algorithm <ed25519|hmac-sha256> --key-id <kid>
 *           [--private-key-file <pem> | --secret-env <VAR>]
 *   verify  --peers-config <path> --bundle <file> [--now <iso>]
 *   import  --peers-config <path> --bundle <file> --store-path <file> [--now <iso>]
 */

import * as fs from 'fs';
import {
  FileSpecPackageStore,
  loadCorrespondencePeersConfig,
  PeerDiscoveryRegistry,
  SpecPackageExchange,
} from './protocol-service';
import {
  verifySignedPackageBundle,
  type EnvSecretResolver,
  type PeerAuthScheme,
  type SigningCredentials,
} from './peer-auth';
import {
  InMemorySpecExportSource,
  SpecPackageExporter,
  type DecisionExportRecord,
  type SpecExportRecord,
} from './spec-package-exporter';

export interface OfflineCliResult {
  exitCode: number;
  output: Record<string, unknown>;
}

interface ParsedArgs {
  command: string;
  flags: Record<string, string>;
}

function parseArgv(argv: string[]): ParsedArgs {
  const command = argv[0] ?? '';
  const flags: Record<string, string> = {};
  for (let i = 1; i < argv.length; i++) {
    const arg = argv[i];
    if (arg.startsWith('--')) {
      const key = arg.slice(2);
      const val = argv[i + 1];
      if (val !== undefined && !val.startsWith('--')) {
        flags[key] = val;
        i++;
      } else {
        flags[key] = 'true';
      }
    }
  }
  return { command, flags };
}

export async function runOfflinePackageCli(
  argv: string[],
  opts?: { resolveEnv?: EnvSecretResolver },
): Promise<OfflineCliResult> {
  const { command, flags } = parseArgv(argv);
  const resolveEnv = opts?.resolveEnv ?? ((ref: string) => process.env[ref]);

  if (!command || !['export', 'verify', 'import'].includes(command)) {
    return {
      exitCode: 2,
      output: { ok: false, code: 'INVALID_SUBCOMMAND', error: 'Usage: offline-package-cli <export|verify|import> [flags]' },
    };
  }

  const registry = new PeerDiscoveryRegistry();
  if (flags['peers-config']) {
    loadCorrespondencePeersConfig(flags['peers-config'], registry);
  }

  if (command === 'export') {
    const peerId = flags['peer'] ?? '';
    const sourceInstance = flags['source-instance'] ?? 'iridium';
    const asOfCutoff = flags['as-of'] ?? new Date().toISOString();
    const signedAt = flags['signed-at'] ?? asOfCutoff;
    const specIds = (flags['spec-ids'] ?? '').split(',').map((s) => s.trim()).filter(Boolean);
    const decisionIds = (flags['decision-ids'] ?? '').split(',').map((s) => s.trim()).filter(Boolean);
    const outPath = flags['out'];
    const sourceFile = flags['source-file'];
    const algorithm = (flags['algorithm'] ?? 'ed25519') as PeerAuthScheme;
    const keyId = flags['key-id'] ?? 'key-1';

    if (!peerId || specIds.length === 0 || !outPath || !sourceFile) {
      return {
        exitCode: 2,
        output: {
          ok: false,
          code: 'MISSING_ARGUMENTS',
          error: 'export requires --peer, --spec-ids, --source-file, and --out',
        },
      };
    }

    const rawSource = JSON.parse(fs.readFileSync(sourceFile, 'utf8')) as {
      specs?: SpecExportRecord[];
      decisions?: DecisionExportRecord[];
    };
    const source = new InMemorySpecExportSource(rawSource.specs ?? [], rawSource.decisions ?? []);
    const exporter = new SpecPackageExporter({ sourceInstance, source, peerRegistry: registry });

    const credentials: SigningCredentials = {
      algorithm,
      keyId,
      originId: sourceInstance,
      privateKeyPem: flags['private-key-file'] ? fs.readFileSync(flags['private-key-file'], 'utf8') : undefined,
      hmacKey: flags['secret-env'] ? resolveEnv(flags['secret-env']) : undefined,
    };

    const res = await exporter.exportSignedBundle({
      specIds,
      ...(decisionIds.length > 0 ? { decisionIds } : {}),
      asOfCutoff,
      peerId,
      packageId: flags['package-id'],
      signedAt,
      credentials,
      outputPath: outPath,
    });

    if (!res.ok || !res.bundle) {
      return {
        exitCode: 1,
        output: { ok: false, status: res.status, code: res.code, error: res.error, bytesWritten: res.bytesWritten },
      };
    }

    return {
      exitCode: 0,
      output: {
        ok: true,
        packageId: res.bundle.package.packageId,
        sourceDigest: res.bundle.package.sourceDigest,
        bundleSha256: res.bundle.bundleSha256,
        bytesWritten: res.bytesWritten,
        outputPath: outPath,
      },
    };
  }

  if (command === 'verify') {
    const bundlePath = flags['bundle'];
    if (!bundlePath || !fs.existsSync(bundlePath)) {
      return { exitCode: 2, output: { ok: false, code: 'BUNDLE_NOT_FOUND', error: 'Bundle file not found' } };
    }
    const rawBundle = JSON.parse(fs.readFileSync(bundlePath, 'utf8')) as unknown;
    const verdict = verifySignedPackageBundle({
      bundle: rawBundle,
      peerRegistry: registry,
      nowIso: flags['now'],
      resolveEnv,
    });
    return {
      exitCode: verdict.ok ? 0 : 1,
      output: verdict.ok && verdict.bundle
        ? {
            ok: true,
            packageId: verdict.bundle.package.packageId,
            originId: verdict.bundle.signature.originId,
            algorithm: verdict.bundle.signature.algorithm,
            keyId: verdict.bundle.signature.keyId,
            bundleSha256: verdict.bundle.bundleSha256,
          }
        : { ok: false, status: verdict.status, code: verdict.code, error: verdict.error },
    };
  }

  // command === 'import'
  const bundlePath = flags['bundle'];
  const storePath = flags['store-path'];
  if (!bundlePath || !fs.existsSync(bundlePath)) {
    return { exitCode: 2, output: { ok: false, code: 'BUNDLE_NOT_FOUND', error: 'Bundle file not found' } };
  }
  const rawBundle = JSON.parse(fs.readFileSync(bundlePath, 'utf8')) as unknown;
  const verdict = verifySignedPackageBundle({
    bundle: rawBundle,
    peerRegistry: registry,
    nowIso: flags['now'],
    resolveEnv,
  });
  if (!verdict.ok || !verdict.bundle) {
    return {
      exitCode: 1,
      output: { ok: false, status: verdict.status, code: verdict.code, error: verdict.error },
    };
  }

  const exchange = new SpecPackageExchange(
    [verdict.bundle.signature.originId],
    storePath ? { store: new FileSpecPackageStore(storePath) } : undefined,
  );
  const ingested = exchange.ingest(verdict.bundle.package, verdict.bundle.signature.originId);
  return {
    exitCode: ingested.ok ? 0 : 1,
    output: ingested.ok && ingested.receipt
      ? { ok: true, status: ingested.status, receipt: ingested.receipt }
      : { ok: false, status: ingested.status, code: ingested.code, error: ingested.error },
  };
}

if (require.main === module) {
  runOfflinePackageCli(process.argv.slice(2))
    .then((res) => {
      process.stdout.write(`${JSON.stringify(res.output, null, 2)}\n`);
      process.exit(res.exitCode);
    })
    .catch((err: unknown) => {
      process.stderr.write(`${err instanceof Error ? err.message : String(err)}\n`);
      process.exit(1);
    });
}
