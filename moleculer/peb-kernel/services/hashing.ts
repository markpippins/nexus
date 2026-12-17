/**
 * Deterministic PEB state and decision-chain hashing — port of
 * python/peb-kernel/src/peb_kernel/hashing.py (sorted-leaf Merkle root
 * matching the Java kernel's peb-hash).
 */
import { PebDecision, PebState, PebStateHash } from "./domain.js";

export class PebHashService {
  static readonly EMPTY_ROOT_INPUT = "empty";

  computeSystemHash(
    states: Iterable<PebState> | null | undefined,
    latestDecision: PebDecision | null | undefined,
  ): PebStateHash {
    const stateList = Array.from(states ?? []);
    let merkleRoot: string;
    if (stateList.length === 0) {
      merkleRoot = PebStateHash.compute(PebHashService.EMPTY_ROOT_INPUT).value;
    } else {
      const ordered = [...stateList].sort((a, b) => {
        const aHas = a.key !== null && a.key !== undefined ? 1 : 0;
        const bHas = b.key !== null && b.key !== undefined ? 1 : 0;
        if (aHas !== bHas) return aHas - bHas;
        const ak = a.key || "";
        const bk = b.key || "";
        return ak < bk ? -1 : ak > bk ? 1 : 0;
      });
      let level = ordered.map(
        (state) => PebStateHash.compute(`${state.key || ""}:${state.checksum || ""}`).value,
      );
      while (level.length > 1) {
        const nextLevel: string[] = [];
        for (let index = 0; index < level.length; index += 2) {
          if (index + 1 < level.length) {
            nextLevel.push(PebStateHash.compute(level[index] + level[index + 1]).value);
          } else {
            nextLevel.push(level[index]);
          }
        }
        level = nextLevel;
      }
      merkleRoot = level[0];
    }

    if (latestDecision && latestDecision.afterHash !== null && latestDecision.afterHash !== undefined) {
      merkleRoot = PebStateHash.compute(`${merkleRoot}:${latestDecision.afterHash}`).value;
    }
    return new PebStateHash(merkleRoot);
  }
}
