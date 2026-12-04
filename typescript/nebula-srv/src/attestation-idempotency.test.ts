/**
 * Unit tests: src/attestation-idempotency.ts.
 *
 * The helpers decide which live tester attestation a NEW (pr, head) row
 * supersedes at write time, so the failure that matters is retiring the wrong
 * row: another PR's attestation, a head-less legacy row, an already-withdrawn
 * row, or the successor itself. The suite pins every exclusion, then pins the
 * Decision 24 Amendment 1 retirement patch (status tags replaced, title
 * prefixed once, body untouched).
 */

import { describe, expect, test } from "vitest";
import {
  attestationBinding,
  headTag,
  headsMatch,
  isAttestationShaped,
  isWithdrawn,
  prTag,
  retirementPatch,
  supersedableDuplicates,
  WITHDRAWN_STATUS_TAGS,
  type AttestationBinding,
  type AgentRecordRow,
} from "./attestation-idempotency";

const HEAD = "b128cae1353865ead0085e06be54f9f9c1193adb";

function row(overrides: Partial<AgentRecordRow> = {}): AgentRecordRow {
  return {
    id: "row-predecessor",
    role: "tester",
    recordType: "assessment",
    title: "Tester attestation — PR #1122",
    tags: ["type:attestation", "pr:1122", `head:${HEAD}`, "status:done"],
    metadata: {},
    ...overrides,
  };
}

const BINDING: AttestationBinding = { pr: 1122, head: HEAD };

describe("tag readers", () => {
  test("headTag lowercases a well-formed head and ignores other tags", () => {
    expect(headTag(["pr:1", `head:${HEAD.toUpperCase()}`])).toBe(HEAD);
  });

  test("headTag returns null for absent, empty or non-head tags", () => {
    expect(headTag(null)).toBeNull();
    expect(headTag([])).toBeNull();
    expect(headTag(["pr:1122"])).toBeNull();
    expect(headTag(["head:"])).toBeNull();
    expect(headTag(["head:   "])).toBeNull();
  });

  test("prTag reads pr: and gate: forms case-insensitively", () => {
    expect(prTag(["pr:1122"])).toBe(1122);
    expect(prTag(["GATE:77"])).toBe(77);
    expect(prTag(["pr:1122 ", "gate:3"])).toBe(1122);
  });

  test("prTag rejects non-numeric and differently-prefixed tags", () => {
    expect(prTag(null)).toBeNull();
    expect(prTag([])).toBeNull();
    expect(prTag(["pr:abc"])).toBeNull();
    expect(prTag(["pull:12"])).toBeNull();
    expect(prTag(["fix/pr:12"])).toBeNull();
  });

  test("isWithdrawn recognises retired and superseded, in any case", () => {
    expect(WITHDRAWN_STATUS_TAGS.has("status:retired")).toBe(true);
    expect(isWithdrawn(["status:done", "STATUS:RETIRED"])).toBe(true);
    expect(isWithdrawn(["status:superseded"])).toBe(true);
    expect(isWithdrawn(["status:done", "status:refused"])).toBe(false);
    expect(isWithdrawn(null)).toBe(false);
  });
});

describe("isAttestationShaped", () => {
  test("legacy rows need only type:attestation", () => {
    expect(isAttestationShaped("engineering_log", ["type:attestation"])).toBe(true);
    expect(isAttestationShaped(null, ["Type:Attestation"])).toBe(true);
  });

  test("canonical rows are assessment + type:approval + status:done", () => {
    expect(
      isAttestationShaped("assessment", ["type:approval", "status:done"]),
    ).toBe(true);
  });

  test("a near-miss shape is not an attestation", () => {
    expect(isAttestationShaped("assessment", ["type:approval"])).toBe(false);
    expect(isAttestationShaped("assessment", ["status:done"])).toBe(false);
    expect(isAttestationShaped("report", ["type:approval", "status:done"])).toBe(false);
    expect(isAttestationShaped(null, null)).toBe(false);
  });
});

describe("attestationBinding", () => {
  test("binds a tester attestation that carries pr and a minted head", () => {
    expect(
      attestationBinding("tester", "assessment", [
        "type:attestation",
        "gate:1122",
        `head:${HEAD}`,
      ]),
    ).toEqual({ pr: 1122, head: HEAD });
  });

  test("never binds another role", () => {
    expect(
      attestationBinding("engineer", "assessment", [
        "type:attestation",
        "pr:1122",
        `head:${HEAD}`,
      ]),
    ).toBeNull();
    expect(attestationBinding(null, "assessment", ["type:attestation"])).toBeNull();
  });

  test("never binds a non-attestation shape", () => {
    expect(
      attestationBinding("tester", "intent", ["pr:1122", `head:${HEAD}`]),
    ).toBeNull();
  });

  test("refuses rows without both a PR tag and a well-formed head", () => {
    const shaped = ["type:attestation", "status:done"];
    expect(attestationBinding("tester", "assessment", shaped)).toBeNull();
    expect(
      attestationBinding("tester", "assessment", ["pr:1122", ...shaped]),
    ).toBeNull();
    expect(
      attestationBinding("tester", "assessment", ["pr:1122", "head:abc", ...shaped]),
    ).toBeNull();
    expect(
      attestationBinding("tester", "assessment", ["pr:1122", `head:${HEAD}zz`, ...shaped]),
    ).toBeNull();
  });
});

describe("headsMatch", () => {
  test("matches equal heads and either direction of the gate's prefix rule", () => {
    expect(headsMatch(HEAD, HEAD)).toBe(true);
    expect(headsMatch(HEAD.slice(0, 8), HEAD)).toBe(true);
    expect(headsMatch(HEAD, HEAD.slice(0, 8))).toBe(true);
  });

  test("malformed or absent values never match — this path mutates rows", () => {
    expect(headsMatch(null, HEAD)).toBe(false);
    expect(headsMatch(HEAD, undefined)).toBe(false);
    expect(headsMatch("", HEAD)).toBe(false);
    expect(headsMatch("abc", "abcdef1")).toBe(false);
    expect(headsMatch("zzzzzzz", "zzzzzzzz")).toBe(false);
  });
});

describe("supersedableDuplicates", () => {
  test("returns the live same-(pr, head) attestations", () => {
    const older = row({ id: "older" });
    const refused = row({ id: "refused", tags: [...(older.tags ?? []), "status:refused"] });
    expect(supersedableDuplicates([older, refused], BINDING, "successor")).toEqual([
      older,
      refused,
    ]);
  });

  test("never returns the successor itself", () => {
    expect(supersedableDuplicates([row({ id: "successor" })], BINDING, "successor")).toEqual([]);
  });

  test("excludes withdrawn rows (retirement is not re-applied)", () => {
    const retired = row({ id: "retired", tags: [...(row().tags ?? []), "status:retired"] });
    expect(supersedableDuplicates([retired], BINDING, "s")).toEqual([]);
  });

  test("excludes other PRs, other heads and head-less rows", () => {
    const otherPr = row({ id: "p", tags: ["type:attestation", "pr:999", `head:${HEAD}`] });
    const otherHead = row({
      id: "h",
      tags: ["type:attestation", "pr:1122", "head:deadbeef"],
    });
    const headless = row({ id: "l", tags: ["type:attestation", "pr:1122", "status:done"] });
    expect(supersedableDuplicates([otherPr, otherHead, headless], BINDING, "s")).toEqual([]);
  });

  test("excludes non-testers, non-attestations and rows without an id", () => {
    const engineer = row({ id: "e", role: "engineer" });
    const intent = row({ id: "i", recordType: "intent", tags: [`head:${HEAD}`, "pr:1122"] });
    const anonymous = row({ id: "" });
    expect(supersedableDuplicates([engineer, intent, anonymous], BINDING, "s")).toEqual([]);
  });

  test("accepts a null row list", () => {
    expect(supersedableDuplicates(null, BINDING, "s")).toEqual([]);
    expect(supersedableDuplicates(undefined, BINDING, "s")).toEqual([]);
  });
});

describe("retirementPatch", () => {
  test("drops every status:* tag and adds status:retired", () => {
    const patch = retirementPatch(
      row({ tags: ["type:attestation", "pr:1122", "status:done", "status:refused"] }),
      BINDING,
      "699b6405-f907-42bb-93e4-9945cadd41a7",
      "2026-12-03T13:45:33Z",
    );
    expect(patch).not.toBeNull();
    expect(patch!.tags).toEqual(["type:attestation", "pr:1122", "status:retired"]);
  });

  test("prefixes the title once and names the successor by short id", () => {
    const patch = retirementPatch(
      row({ title: "Tester attestation — PR #1122" }),
      BINDING,
      "699b6405-f907-42bb-93e4-9945cadd41a7",
      "2026-12-03T13:45:33Z",
    )!;
    expect(patch.title).toBe("[RETIRED 2026-12-03] Tester attestation — PR #1122");
    expect(patch.metadata["record.retired"]).toMatchObject({
      at: "2026-12-03T13:45:33Z",
      by: "tester",
      performed_by: "nebula-srv",
      convention: "Decision 24 (cfcc9d65) Amendment 1",
    });
    expect(patch.metadata["record.retired"].note).toContain("PR #1122");
    expect(patch.metadata["record.retired"].note).toContain(HEAD.slice(0, 8));
    expect(patch.metadata["record.retired"].note).toContain("by 699b6405");
  });

  test("a second retirement patch does not double the title prefix", () => {
    const patch = retirementPatch(
      row({ title: "[RETIRED 2026-12-03] Tester attestation — PR #1122" }),
      BINDING,
      null,
      "2026-12-03T13:45:33Z",
    )!;
    expect(patch.title).toBe("[RETIRED 2026-12-03] Tester attestation — PR #1122");
    expect(patch.metadata["record.retired"].note).not.toContain(" by ");
  });

  test("preserves unrelated metadata and returns null for an already-withdrawn row", () => {
    const patch = retirementPatch(
      row({ metadata: { keep: { nested: true } } }),
      BINDING,
      "s",
      "2026-12-03T13:45:33Z",
    )!;
    expect(patch.metadata.keep).toEqual({ nested: true });
    expect(
      retirementPatch(
        row({ tags: [...(row().tags ?? []), "status:superseded"] }),
        BINDING,
        "s",
        "2026-12-03T13:45:33Z",
      ),
    ).toBeNull();
  });
});
