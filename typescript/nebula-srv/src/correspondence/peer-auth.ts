/**
 * Cryptographic Peer Authentication & Signed Offline Bundle Verification (Plan #8261701, NC-06 Phase 1).
 *
 * Supports:
 * - Ed25519 (primary) and HMAC-SHA256 (fallback) over deterministic c14n-v1 canonical payloads.
 * - Signed offline `.nexus-pkg.json` bundle creation & verification (matching JVM PeerSignatureVerifier byte-for-byte).
 * - Optional HTTP request signature verification (`x-correspondence-origin`, `x-correspondence-key-id`,
 *   `x-correspondence-timestamp`, `x-correspondence-signature`) with bounded replay skew.
 * - Backwards-compatible pass-through when a peer's PeerBinding does not configure `authScheme`.
 */

import * as crypto from 'crypto';
import { canonicalJson, sha256Hex } from './correspondence-service';
import type { PeerBinding, PeerDiscoveryRegistry, SpecExchangePackage } from './protocol-service';

export type PeerAuthScheme = 'ed25519' | 'hmac-sha256';

export interface PackageSignature {
  algorithm: PeerAuthScheme;
  keyId: string;
  originId: string;
  signedAt: string;
  signatureB64: string;
}

export interface SignedPackageBundle {
  bundleVersion: '1.0';
  package: SpecExchangePackage;
  signature: PackageSignature;
  bundleSha256: string;
}

export interface SigningCredentials {
  algorithm: PeerAuthScheme;
  keyId: string;
  originId: string;
  /** PKCS#8 PEM private key (required when algorithm === 'ed25519'). */
  privateKeyPem?: string;
  /** Raw HMAC key material (required when algorithm === 'hmac-sha256'). */
  hmacKey?: string;
}

export type EnvSecretResolver = (envRef: string) => string | undefined;

export interface BundleVerificationResult {
  ok: boolean;
  status: number;
  code?: string;
  error?: string;
  bundle?: SignedPackageBundle;
}

export interface HttpSignatureHeaders {
  originId?: string;
  keyId?: string;
  timestamp?: string;
  signature?: string;
}

export interface HttpAuthResult {
  ok: boolean;
  status: number;
  code?: string;
  error?: string;
  verified: boolean;
}

export const DEFAULT_HTTP_MAX_SKEW_MS = 300_000;

/**
 * Build the deterministic c14n-v1 signing payload for an offline package bundle.
 * Matches JVM PeerSignatureVerifier.canonicalBundleSigningText byte-for-byte.
 */
export function buildBundleSigningText(params: {
  bundleVersion: string;
  pkg: SpecExchangePackage;
  algorithm: PeerAuthScheme;
  keyId: string;
  originId: string;
  signedAt: string;
}): string {
  return canonicalJson({
    algorithm: params.algorithm,
    bundleVersion: params.bundleVersion,
    keyId: params.keyId,
    originId: params.originId,
    package: params.pkg,
    signedAt: params.signedAt,
  });
}

/**
 * Compute deterministic SHA-256 digest over `{ bundleVersion, package, signature }`.
 */
export function computeBundleSha256(
  bundleVersion: string,
  pkg: SpecExchangePackage,
  signature: PackageSignature,
): string {
  return sha256Hex(
    canonicalJson({
      bundleVersion,
      package: pkg,
      signature,
    }),
  );
}

/**
 * Sign a canonical UTF-8 payload using Ed25519 or HMAC-SHA256.
 */
export function signCanonicalText(canonicalText: string, credentials: SigningCredentials): string {
  const payload = Buffer.from(canonicalText, 'utf8');
  if (credentials.algorithm === 'ed25519') {
    if (!credentials.privateKeyPem) {
      throw new Error('Ed25519 signing requires privateKeyPem');
    }
    return crypto.sign(null, payload, credentials.privateKeyPem).toString('base64');
  }
  if (!credentials.hmacKey) {
    throw new Error('HMAC-SHA256 signing requires hmacKey');
  }
  return crypto.createHmac('sha256', credentials.hmacKey).update(payload).digest('base64');
}

/**
 * Verify a base64 signature over a canonical UTF-8 payload against a PeerBinding.
 */
export function verifyCanonicalText(params: {
  canonicalText: string;
  algorithm: PeerAuthScheme;
  signatureB64: string;
  binding: PeerBinding;
  resolveEnv?: EnvSecretResolver;
}): boolean {
  const { canonicalText, algorithm, signatureB64, binding } = params;
  if (!signatureB64 || typeof signatureB64 !== 'string') {
    return false;
  }
  let sigBytes: Buffer;
  try {
    sigBytes = Buffer.from(signatureB64, 'base64');
    if (sigBytes.length === 0) return false;
  } catch {
    return false;
  }

  const payload = Buffer.from(canonicalText, 'utf8');
  if (algorithm === 'ed25519') {
    if (!binding.publicKeyPem) return false;
    try {
      return crypto.verify(null, payload, binding.publicKeyPem, sigBytes);
    } catch {
      return false;
    }
  }

  if (algorithm === 'hmac-sha256') {
    if (!binding.secretEnvRef) return false;
    const resolver = params.resolveEnv ?? ((ref: string) => process.env[ref]);
    const keyMaterial = resolver(binding.secretEnvRef);
    if (!keyMaterial) return false;
    const expected = crypto.createHmac('sha256', keyMaterial).update(payload).digest();
    if (expected.length !== sigBytes.length) return false;
    return crypto.timingSafeEqual(expected, sigBytes);
  }

  return false;
}

/**
 * Create a deterministic signed `.nexus-pkg.json` bundle from a SpecExchangePackage.
 */
export function signPackageBundle(
  pkg: SpecExchangePackage,
  credentials: SigningCredentials,
  signedAt: string,
): SignedPackageBundle {
  const bundleVersion = '1.0' as const;
  const signingText = buildBundleSigningText({
    bundleVersion,
    pkg,
    algorithm: credentials.algorithm,
    keyId: credentials.keyId,
    originId: credentials.originId,
    signedAt,
  });
  const signatureB64 = signCanonicalText(signingText, credentials);
  const signature: PackageSignature = {
    algorithm: credentials.algorithm,
    keyId: credentials.keyId,
    originId: credentials.originId,
    signedAt,
    signatureB64,
  };
  const bundleSha256 = computeBundleSha256(bundleVersion, pkg, signature);
  return {
    bundleVersion,
    package: pkg,
    signature,
    bundleSha256,
  };
}

/**
 * Verify a `.nexus-pkg.json` signed offline bundle against enrolled PeerBinding policy and keys.
 */
export function verifySignedPackageBundle(params: {
  bundle: unknown;
  peerRegistry: PeerDiscoveryRegistry;
  nowIso?: string;
  resolveEnv?: EnvSecretResolver;
}): BundleVerificationResult {
  const raw = params.bundle;
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    return { ok: false, status: 400, code: 'MALFORMED_BUNDLE', error: 'Bundle must be a JSON object' };
  }
  const b = raw as Partial<SignedPackageBundle>;
  if (b.bundleVersion !== '1.0') {
    return { ok: false, status: 400, code: 'UNSUPPORTED_BUNDLE_VERSION', error: 'Unsupported bundleVersion' };
  }
  if (!b.package || !b.signature || typeof b.bundleSha256 !== 'string' || !b.bundleSha256) {
    return { ok: false, status: 400, code: 'MALFORMED_BUNDLE', error: 'package, signature, and bundleSha256 are required' };
  }

  // 1. Verify outer bundleSha256 integrity
  const expectedSha256 = computeBundleSha256(b.bundleVersion, b.package, b.signature);
  if (expectedSha256 !== b.bundleSha256) {
    return { ok: false, status: 409, code: 'BUNDLE_SHA256_MISMATCH', error: 'Bundle SHA-256 digest mismatch' };
  }

  // 2. Verify provenance match between signature.originId and package.sourceInstance
  if (!b.signature.originId || b.signature.originId !== b.package.sourceInstance) {
    return { ok: false, status: 403, code: 'UNTRUSTED_PROVENANCE', error: 'Bundle signer origin does not match package sourceInstance' };
  }

  // 3. Verify peer binding enrollment, validity window, and offline export policy
  const binding = params.peerRegistry.getBinding(b.signature.originId);
  const nowMs = Date.parse(params.nowIso ?? new Date().toISOString());
  if (
    !binding ||
    binding.revoked ||
    Number.isNaN(nowMs) ||
    nowMs < Date.parse(binding.validFrom) ||
    nowMs >= Date.parse(binding.validUntil) ||
    binding.exportPolicy !== 'allow_offline_package'
  ) {
    return { ok: false, status: 403, code: 'EXPORT_POLICY_DENIED', error: 'Peer not authorized for offline package exchange' };
  }

  // 4. Verify algorithm, keyId, and cryptographic signature
  if (binding.authScheme && binding.authScheme !== b.signature.algorithm) {
    return { ok: false, status: 403, code: 'INVALID_SIGNATURE', error: 'Signature algorithm does not match peer binding' };
  }
  if (binding.keyId && binding.keyId !== b.signature.keyId) {
    return { ok: false, status: 403, code: 'INVALID_SIGNATURE', error: 'Signature keyId does not match peer binding' };
  }

  const signingText = buildBundleSigningText({
    bundleVersion: b.bundleVersion,
    pkg: b.package,
    algorithm: b.signature.algorithm,
    keyId: b.signature.keyId,
    originId: b.signature.originId,
    signedAt: b.signature.signedAt,
  });

  const valid = verifyCanonicalText({
    canonicalText: signingText,
    algorithm: b.signature.algorithm,
    signatureB64: b.signature.signatureB64,
    binding,
    resolveEnv: params.resolveEnv,
  });
  if (!valid) {
    return { ok: false, status: 403, code: 'INVALID_SIGNATURE', error: 'Cryptographic bundle signature verification failed' };
  }

  return { ok: true, status: 200, bundle: b as SignedPackageBundle };
}

/**
 * Build deterministic c14n-v1 signing text for HTTP correspondence requests.
 * Matches JVM PeerSignatureVerifier.canonicalHttpSigningText byte-for-byte.
 */
export function buildHttpSigningText(params: {
  method: string;
  path: string;
  originId: string;
  keyId: string;
  timestamp: string;
  body?: unknown;
}): string {
  const bodySha256 =
    params.body === undefined || params.body === null || params.body === ''
      ? sha256Hex('')
      : typeof params.body === 'string'
        ? sha256Hex(params.body)
        : sha256Hex(canonicalJson(params.body));
  return canonicalJson({
    bodySha256,
    keyId: params.keyId,
    method: params.method.toUpperCase(),
    originId: params.originId,
    path: params.path,
    timestamp: params.timestamp,
  });
}

/**
 * Sign an outgoing HTTP correspondence request and return the four authentication headers.
 */
export function signHttpRequest(params: {
  method: string;
  path: string;
  body?: unknown;
  timestamp: string;
  credentials: SigningCredentials;
}): Record<string, string> {
  const text = buildHttpSigningText({
    method: params.method,
    path: params.path,
    originId: params.credentials.originId,
    keyId: params.credentials.keyId,
    timestamp: params.timestamp,
    body: params.body,
  });
  const signature = signCanonicalText(text, params.credentials);
  return {
    'x-correspondence-origin': params.credentials.originId,
    'x-correspondence-key-id': params.credentials.keyId,
    'x-correspondence-timestamp': params.timestamp,
    'x-correspondence-signature': signature,
  };
}

/**
 * Verify incoming HTTP correspondence request headers against PeerDiscoveryRegistry.
 *
 * - If the peer's PeerBinding configures `authScheme`, bare unsigned `x-correspondence-origin`
 *   requests are rejected with 401 `SIGNATURE_REQUIRED`, and invalid/expired signatures are
 *   rejected with 403 `INVALID_SIGNATURE`.
 * - If the peer has no `authScheme` configured (or is not yet enrolled), passes through
 *   (`verified: false`) so existing NC-01..NC-08 callers and tests remain backwards-compatible.
 */
export function verifyHttpPeerRequest(params: {
  headers: HttpSignatureHeaders;
  method: string;
  path: string;
  body?: unknown;
  peerRegistry: PeerDiscoveryRegistry;
  nowIso?: string;
  maxSkewMs?: number;
  resolveEnv?: EnvSecretResolver;
}): HttpAuthResult {
  const originId = params.headers.originId?.trim();
  if (!originId) {
    return { ok: true, status: 200, verified: false };
  }

  const binding = params.peerRegistry.getBinding(originId);
  if (!binding || !binding.authScheme) {
    return { ok: true, status: 200, verified: false };
  }

  const keyId = params.headers.keyId?.trim();
  const timestamp = params.headers.timestamp?.trim();
  const signature = params.headers.signature?.trim();

  if (!keyId || !timestamp || !signature) {
    return {
      ok: false,
      status: 401,
      code: 'SIGNATURE_REQUIRED',
      error: 'Cryptographic peer signature headers are required for this peer',
      verified: false,
    };
  }

  if (binding.keyId && binding.keyId !== keyId) {
    return {
      ok: false,
      status: 403,
      code: 'INVALID_SIGNATURE',
      error: 'Signature keyId does not match enrolled peer key',
      verified: false,
    };
  }

  const nowMs = Date.parse(params.nowIso ?? new Date().toISOString());
  const tsMs = Date.parse(timestamp);
  const maxSkewMs = params.maxSkewMs ?? DEFAULT_HTTP_MAX_SKEW_MS;
  if (Number.isNaN(nowMs) || Number.isNaN(tsMs) || Math.abs(nowMs - tsMs) > maxSkewMs) {
    return {
      ok: false,
      status: 403,
      code: 'INVALID_SIGNATURE',
      error: 'Request signature timestamp is invalid or outside allowed replay skew',
      verified: false,
    };
  }

  const text = buildHttpSigningText({
    method: params.method,
    path: params.path,
    originId,
    keyId,
    timestamp,
    body: params.body,
  });

  const valid = verifyCanonicalText({
    canonicalText: text,
    algorithm: binding.authScheme,
    signatureB64: signature,
    binding,
    resolveEnv: params.resolveEnv,
  });
  if (!valid) {
    return {
      ok: false,
      status: 403,
      code: 'INVALID_SIGNATURE',
      error: 'Cryptographic HTTP request signature verification failed',
      verified: false,
    };
  }

  return { ok: true, status: 200, verified: true };
}
