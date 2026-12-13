#!/usr/bin/env bash
#
# nightshift-sync-checkout.sh — keep the night-shift DEPLOYED checkout on
# origin/main before every scheduled tick.
#
# Why this exists
# ---------------
# nexus-nightshift-scheduler.service used to run with
#   WorkingDirectory=/home/codex/dev/nexus/python
# i.e. the developer's working copy. On 2026-12-11 that copy was 42 commits
# behind main and on another branch, so the merged scheduler fixes (model-id
# resolution, the PTY wrapper) were NOT the code the night shift ran. A unit
# must not depend on the state of somebody's checkout.
#
# The unit therefore runs from a dedicated, machine-owned checkout
# (NIGHT_SHIFT_CHECKOUT, default ~/dev/nexus-nightshift) and calls this
# script as ExecStartPre. Each tick:
#   * fetches origin/<branch>,
#   * moves the checkout to origin/<branch> (detached HEAD — no local work),
#   * records the revision in NIGHT_SHIFT_SYNC_STATE for the log.
#
# A checkout with local changes is REFUSED (exit 1), which skips the tick with
# a logged reason. Running stale code silently is the defect; a skipped tick
# is visible and harmless.
#
# The unit creates the checkout on first run:
#   ExecStartPre=-/usr/bin/git clone --quiet --branch main \
#       https://github.com/markpippins/nexus.git /home/codex/dev/nexus-nightshift
#
# Usage:
#   bin/nightshift-sync-checkout.sh          # sync; exit 0 = up to date
#   NIGHT_SHIFT_CHECKOUT=/tmp/x ./...sh      # sync another checkout
#
# Env:
#   NIGHT_SHIFT_CHECKOUT     checkout to sync      (~/dev/nexus-nightshift)
#   NIGHT_SHIFT_BRANCH       branch to follow      (main)
#   NIGHT_SHIFT_REPO_URL     origin URL to fetch   (github.com/markpippins/nexus)
#   NIGHT_SHIFT_SYNC_STATE   revision state file   (~/.cache/nexus)

set -euo pipefail

CHECKOUT="${NIGHT_SHIFT_CHECKOUT:-$HOME/dev/nexus-nightshift}"
BRANCH="${NIGHT_SHIFT_BRANCH:-main}"
REPO_URL="${NIGHT_SHIFT_REPO_URL:-https://github.com/markpippins/nexus.git}"
STATE_FILE="${NIGHT_SHIFT_SYNC_STATE:-$HOME/.cache/nexus}/nightshift-checkout.rev"

log() { printf '[nightshift-sync] %s\n' "$*"; }
die() { log "ERROR: $*" >&2; exit 1; }

[ -d "$CHECKOUT/.git" ] || die "no git checkout at $CHECKOUT (the unit's first ExecStartPre clones it)"

# The deployed checkout is machine-owned: it must never carry local work, and
# it must never be a developer's working copy. Refuse rather than clobber.
dirty="$(git -C "$CHECKOUT" status --porcelain --untracked-files=no)"
if [ -n "$dirty" ]; then
  die "checkout $CHECKOUT has local changes; refusing to reset ($(printf '%s' "$dirty" | head -1))"
fi

# Make sure origin points where the unit says it does; a re-pointed remote is
# how a "sync" quietly starts following the wrong repository.
git -C "$CHECKOUT" remote set-url origin "$REPO_URL"

git -C "$CHECKOUT" fetch --quiet --prune origin "$BRANCH" \
  || die "git fetch origin/$BRANCH failed in $CHECKOUT"

git -C "$CHECKOUT" checkout --quiet --detach "origin/$BRANCH" \
  || die "cannot check out origin/$BRANCH in $CHECKOUT"

rev="$(git -C "$CHECKOUT" rev-parse --short HEAD)" || die "cannot resolve HEAD"
subject="$(git -C "$CHECKOUT" log -1 --pretty=%s)" || subject=""

mkdir -p "$(dirname "$STATE_FILE")"
printf '%s %s\n' "$rev" "$subject" > "$STATE_FILE"
log "checkout $CHECKOUT at $rev ($subject)"
