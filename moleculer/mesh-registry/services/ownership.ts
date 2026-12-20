export const SELF_IDENTITY = "moleculer-mesh-registry";

/** Parse the explicit cutover ownership list. Empty by default: no canary heartbeats. */
export function parseOwnedIdentities(raw: string | undefined): string[] {
  if (!raw) {
    return [];
  }
  const seen = new Set<string>();
  const out: string[] = [];
  for (const part of raw.split(",")) {
    const value = part.trim();
    if (value && !seen.has(value)) {
      seen.add(value);
      out.push(value);
    }
  }
  return out;
}

/** New twin identity: never the incumbent name or service ID. */
export function twinRegistryName(twinName: string): string {
  const name = twinName.trim();
  if (name.startsWith("moleculer-")) {
    return name;
  }
  return `moleculer-${name}`;
}

export function isOwnedIdentity(identity: string, owned: string[]): boolean {
  return identity === SELF_IDENTITY || owned.includes(identity);
}
