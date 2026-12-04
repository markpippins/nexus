"""The paste-ready copy of the vanadium diagnostic workflow must not drift.

Why a copy exists at all: the workstation fine-grained PAT carries no
`Workflows: Read and write`, so a commit touching `.github/workflows/` is refused
(that is the scope that blocked the first attempt). The half of the route that
still works from the shell is *dispatching* an existing workflow; the half that
does not is *editing* one, and that edit happens in the browser by pasting
`docs/vanadium-diagnostic.workflow.yml` into the GitHub web editor.

A paste is only safe while that file is the live workflow, byte for byte — the
whole point is that an operator never pastes a stale revision. These tests are
what keeps the copy honest.
"""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
LIVE = REPO_ROOT / ".github" / "workflows" / "vanadium-diagnostic.yml"
PASTE = REPO_ROOT / "docs" / "vanadium-diagnostic.workflow.yml"


def test_paste_copy_exists_and_is_byte_identical_to_the_live_workflow():
    assert PASTE.is_file(), f"missing paste-ready copy: {PASTE}"
    assert PASTE.read_bytes() == LIVE.read_bytes(), (
        "docs/vanadium-diagnostic.workflow.yml has drifted from "
        ".github/workflows/vanadium-diagnostic.yml — refresh the copy, otherwise the "
        "browser paste route silently ships an older workflow"
    )


def test_paste_copy_keeps_the_dispatch_only_contract():
    text = PASTE.read_text(encoding="utf-8")
    # Dispatch-only: the diagnostic runs on demand, never on a schedule or a PR.
    assert "workflow_dispatch:" in text
    assert "\nschedule:" not in text
    assert "\n  pull_request:" not in text
    # It rides the single vanadium slot and only reads the host.
    assert "runs-on: [self-hosted, vanadium]" in text
    assert "permissions:\n  contents: read" in text
