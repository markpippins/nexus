#!/usr/bin/env python3
"""Gate the no-op `String.replace(/x/, 'x')` pattern in tracked JS/TS sources.

CodeQL's `js/identity-replacement` query flags a replacement whose pattern and
replacement are the same text: `.replace(/\\./g, '.')` rewrites a dot to a dot
and does nothing. It is not a style opinion — it is a query the repo's own
code-scanning gate reads, and on 2026-11-29 one instance in the wind events
route (`moleculer/wind/services/routes/events.js:60`, byte-identical in the
`typescript/wind-srv` incumbent and the adonisjs control edge) began failing
`codeql-twin-classification` on every `main` push while PR-head runs stayed
green, because a twin alert with no ledger entry is `copied_unledgered`.

The fix is the code, not the gate: the replacement was provably identity, so
it was deleted in all three copies and the alert has nothing left to raise.
This guard keeps it deleted — a re-introduced no-op fails here in seconds
instead of in CodeQL minutes later.

What it does NOT try to do: prove regex equivalence. It normalises a pattern by
removing backslashes, which covers the escaped-literal case that actually
occurs (`/\\./` vs `'.'`) and deliberately leaves anything cleverer alone
rather than guessing. A missed exotic spelling is still caught by CodeQL
itself; this is the fast local floor.
"""
from __future__ import annotations

import pathlib
import re
import subprocess
import unittest

REPO = pathlib.Path(__file__).resolve().parents[2]

SUFFIXES = (".js", ".ts", ".mjs", ".cjs", ".jsx", ".tsx")

# Never hand-written application code: build output, dependencies, caches.
SKIP = re.compile(
    r"/(node_modules|dist|build|\.next|\.angular|coverage|__pycache__)/"
)

# `.replace(/<pattern>/<flags>, '<replacement>')` with a quoted replacement.
REPLACE_CALL = re.compile(
    r"\.replace\(\s*/(?P<pattern>.+?)/(?P<flags>[a-z]*)\s*,\s*"
    r"(?P<quote>['\"])(?P<replacement>.*?)(?P=quote)\s*\)"
)


def identity_replacements(text: str) -> list[tuple[int, str]]:
    """Return (1-based line, matched call) for each no-op replace in `text`."""
    found: list[tuple[int, str]] = []
    for match in REPLACE_CALL.finditer(text):
        pattern = match.group("pattern").replace("\\", "")
        if pattern == match.group("replacement"):
            found.append((text[: match.start()].count("\n") + 1, match.group(0)))
    return found


def tracked_sources() -> list[str]:
    """Repo-relative JS/TS paths this repository commits."""
    proc = subprocess.run(
        ["git", "-C", str(REPO), "ls-files", "-z", "--", *[f"*{s}" for s in SUFFIXES]],
        capture_output=True, text=True, timeout=120,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git ls-files failed: {proc.stderr.strip()}")
    return [p for p in proc.stdout.split("\0") if p and not SKIP.search("/" + p)]


class IdentityReplacementTests(unittest.TestCase):
    def test_detector_catches_the_pattern_that_reached_main(self):
        # The exact shape that failed codeql-twin-classification on 2026-11-29.
        hits = identity_replacements(
            "const s = subject || `nexus.wind.v1.events.${event_type.replace(/\\./g, '.')}`;"
        )
        self.assertEqual(len(hits), 1, hits)
        self.assertEqual(hits[0][0], 1)

    def test_detector_ignores_real_replacements(self):
        for text in (
            "x.replace(/\\./g, '-')",          # different replacement
            "x.replace(/\\./g, '')",           # deletion
            "x.replace(/a/g, 'b')",            # ordinary substitution
            "x.replace(/\\./g, '.') + y",      # still identity; sanity below
        ):
            hits = identity_replacements(text)
            if text.endswith("+ y"):
                # Trailing context must not make the identity call invisible.
                self.assertEqual(len(hits), 1, text)
            else:
                self.assertEqual(hits, [], text)

    def test_no_tracked_source_contains_an_identity_replacement(self):
        sources = tracked_sources()
        self.assertGreater(len(sources), 100, "git ls-files returned implausibly few sources")
        offenders: list[str] = []
        for rel in sources:
            path = REPO / rel
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for line, snippet in identity_replacements(text):
                offenders.append(f"{rel}:{line} {snippet}")
        self.assertEqual(
            offenders,
            [],
            "identity replacement (CodeQL js/identity-replacement) re-introduced:\n  "
            + "\n  ".join(offenders),
        )


if __name__ == "__main__":
    unittest.main()
