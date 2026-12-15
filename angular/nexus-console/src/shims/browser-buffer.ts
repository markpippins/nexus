/**
 * just-bash's browser bundle still reaches for Node's `Buffer` in a few
 * unguarded places. The `gzip` command writes its compressed bytes through
 * `Buffer.from(bytes).toString('latin1')`, so without a `Buffer` global the
 * in-browser shell fails with `gzip: Buffer is not defined` even though the
 * `node:zlib` import resolves to the browser shim.
 *
 * Provide the small Node-compatible surface just-bash uses. It is installed
 * only when no `Buffer` exists, so a host page can still supply a complete
 * polyfill.
 */

const CHUNK_SIZE = 0x8000;

function latin1FromBytes(bytes: Uint8Array): string {
  let text = '';
  for (let offset = 0; offset < bytes.length; offset += CHUNK_SIZE) {
    text += String.fromCharCode(...bytes.subarray(offset, offset + CHUNK_SIZE));
  }
  return text;
}

function bytesFromLatin1(text: string): Uint8Array {
  const bytes = new Uint8Array(text.length);
  for (let index = 0; index < text.length; index += 1) {
    bytes[index] = text.charCodeAt(index) & 0xff;
  }
  return bytes;
}

class BrowserBuffer extends Uint8Array {
  toString(encoding: string = 'utf8'): string {
    switch (encoding.toLowerCase()) {
      case 'latin1':
      case 'binary':
        return latin1FromBytes(this);
      case 'ascii':
        return latin1FromBytes(this.map((byte) => byte & 0x7f));
      case 'base64':
        return btoa(latin1FromBytes(this));
      case 'hex':
        return Array.from(this, (byte) => byte.toString(16).padStart(2, '0')).join('');
      default:
        return new TextDecoder().decode(this);
    }
  }
}

function from(
  input: string | ArrayLike<number> | ArrayBuffer,
  encoding: string = 'utf8',
): BrowserBuffer {
  if (typeof input === 'string') {
    switch (encoding.toLowerCase()) {
      case 'base64':
        return new BrowserBuffer(bytesFromLatin1(atob(input)));
      case 'latin1':
      case 'binary':
        return new BrowserBuffer(bytesFromLatin1(input));
      case 'hex': {
        const bytes = new Uint8Array(Math.floor(input.length / 2));
        for (let index = 0; index < bytes.length; index += 1) {
          bytes[index] = Number.parseInt(input.slice(index * 2, index * 2 + 2), 16);
        }
        return new BrowserBuffer(bytes);
      }
      default:
        return new BrowserBuffer(new TextEncoder().encode(input));
    }
  }
  if (input instanceof ArrayBuffer) {
    return new BrowserBuffer(new Uint8Array(input));
  }
  return new BrowserBuffer(input);
}

export const BufferShim = {
  from,
  isBuffer: (value: unknown): value is BrowserBuffer => value instanceof BrowserBuffer,
};

const scope = globalThis as { Buffer?: unknown };
if (typeof scope.Buffer === 'undefined') {
  scope.Buffer = BufferShim;
}
