// Browser stand-in for the subset of node:zlib that just-bash's bundled
// gzip/gunzip commands import. Used only by the in-browser shell emulator.
import { gzipSync as fflateGzip, gunzipSync as fflateGunzip } from 'fflate';

export const constants = {
  Z_NO_COMPRESSION: 0,
  Z_BEST_SPEED: 1,
  Z_BEST_COMPRESSION: 9,
  Z_DEFAULT_COMPRESSION: -1,
} as const;

interface GzipOptions {
  level?: number;
  maxOutputLength?: number;
}

export function gzipSync(data: Uint8Array, options: GzipOptions = {}): Uint8Array {
  const level = options.level ?? constants.Z_DEFAULT_COMPRESSION;
  const mapped = level === constants.Z_BEST_SPEED ? 1 : level === constants.Z_BEST_COMPRESSION ? 9 : 6;
  return fflateGzip(data, { level: mapped as 1 | 6 | 9 });
}

export function gunzipSync(data: Uint8Array, options: { maxOutputLength?: number } = {}): Uint8Array {
  const out = fflateGunzip(data);
  const limit = options.maxOutputLength ?? 0;
  if (limit > 0 && out.length > limit) {
    throw new RangeError(`decompressed data exceeds limit (${limit} bytes)`);
  }
  return out;
}
