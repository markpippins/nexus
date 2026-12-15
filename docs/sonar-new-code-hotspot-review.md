# Sonar: Clearing a New-Code Security Hotspot

**Snapshot:** 2026-12-05, project `nexus`, gate condition
`new_security_hotspots_reviewed >= 100`.

`sonar` is a required context on `main`. It goes red for three different
reasons, and only one of them is a test failure:

1. a real issue the quality gate counts (reliability / maintainability /
   duplication),
2. an *unreviewed* security hotspot in the new-code period — the common case,
   and not a code defect,
3. the scanner or the runner dying mid-run (e.g. "The self-hosted runner lost
   communication with the server"). That is transport, not a verdict: re-run it
   (`gh run rerun <id>`), do not treat it as a gate failure.

## 1. Read the gate first

The workflow's `Report quality gate conditions (diagnostic on failure)` step
prints the conditions and the hotspots when the scan fails. To read the same
data directly:

```bash
set -a; . typescript/sonar-mcp/.env; set +a      # SONAR_TOKEN
H=http://192.168.1.129:9000                      # sonar runs on vanadium, not locally

curl -sS -u "$SONAR_TOKEN": "$H/api/qualitygates/project_status?projectKey=nexus" \
  | python3 -c 'import json,sys; d=json.load(sys.stdin)["projectStatus"]; print(d["status"]); [print(c["status"], c["metricKey"], "=", c["actualValue"], "threshold", c["errorThreshold"]) for c in d["conditions"]]'

curl -sS -u "$SONAR_TOKEN": "$H/api/hotspots/search?projectKey=nexus&status=TO_REVIEW&inNewCodePeriod=true&ps=100" \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print("to_review", d["paging"]["total"]); [print(h["key"], h["component"].split(":")[-1]+":"+str(h.get("line")), h["ruleKey"], "|", h.get("message","")[:90]) for h in d["hotspots"]]'
```

A red `new_security_hotspots_reviewed=75.0` with exactly one `TO_REVIEW`
hotspot means one hotspot is 25% of the new-code denominator — the count is
small and a single review clears it.

## 2. Decide: fix the code, or review it

Hotspots are a *review* obligation, not a defect list. Review the line before
choosing either answer.

**Fix the code** when request-derived data can reach the flagged statement —
i.e. a String concatenation/template of an identifier, table name, `ORDER BY`
column, or any value not passed as a bound parameter.

**Review REVIEWED/SAFE, with a written justification**, when the flagged
statement is fully parameterized and the only interpolated token is a module
constant. Post the review through the Sonar API (or the `sonar_mark_fp` tool in
`typescript/sonar-mcp`, which does the same call with `kind=hotspot`):

```bash
curl -sS -u "$SONAR_TOKEN": -X POST "$H/api/hotspots/change_status" \
  --data-urlencode "hotspot=<KEY>" \
  --data-urlencode "status=REVIEWED" \
  --data-urlencode "resolution=SAFE" \
  --data-urlencode "comment=Safe: <why the statement cannot be injected into>"
```

Say in the comment what binds what: which values are parameters, which token is
interpolated, and where that token is defined. Do not rewrite working SQL to
dodge a scanner, and do not disable the rule — both hide the review the gate is
asking for.

Precedent for the "safe" answer: `typescript/tackle-srv/src/db.ts` carries 229
S2077 (`Make sure that executing SQL queries is safe here`) hotspots reviewed
SAFE for exactly this reason — parameterized statements whose only template
substitution is `TACKLE_SCHEMA`, a literal `const` in the same file.

## 3. Mind the line number: the new-code window is not "your diff"

A hotspot reported on a line you did not write is normal. Two mechanisms move
pre-existing code into the new-code period:

- the analysis period is date/version based, not diff based;
- line numbers shift. On 2026-12-05 run `47527801909` reported
  `db.ts:1708` — a statement inside `saveFailureRecoveryConfig` that PR #1102
  had not touched; that PR added 37 lines earlier in the same file, moving the
  statement to a line number Sonar had not seen before. The hotspot key
  `AaJGjSIJoPWd7MYmy11i` was reviewed SAFE with the reasoning above, the gate
  returned to `OK` at 100%, and a re-run of `47527801909` completed success.

Check `git log -L <line>,<line>:<file>` or the PR's own diff before assuming the
author of the latest change introduced it.

## 4. Re-run so main carries the verdict

Reviewing the hotspot flips the gate immediately, but the failed check-run on
the commit does not heal. Re-run the scan that failed so the commit has a green
`sonar` check-run rather than a stale red one:

```bash
gh run rerun <run-id>       # same commit, new attempt; scan takes ~10-15 min
```

For a PR, the push that follows the fix triggers a fresh scan on its own.

## Related

- `.github/workflows/vanadium-sonar.yml` — scan + the diagnostic step
- `docs/merge-gate-required-contexts.md` — where `sonar` sits in the merge gate
- `docs/night-shift-doctrine.md` — how hotspot batches are planned
