#!/usr/bin/env bash
# Bring every bloodbank systemd --user unit onto what has landed: pull the shared checkout, then
# redeploy-landed.py --apply (restart stale active units, retire the loop-clone bridge once the clone
# code is in the shared checkout; never starts a stopped unit). Never fails the caller.
# Usage: ops/bmad-loop-landed.sh [clone-dir]
#
# ops/bmad-loop-epic.sh runs this by PATH, before `bmad-loop run` and after its push. Both matter:
#   * a long-lived bash keeps reading the copy of a script it opened, so a line added to
#     bmad-loop-epic.sh by the very landing it runs never executes (epic 2: the bridge stayed on the
#     clone for the next epic). A script started by path is read fresh, so this one is always current;
#   * the run-start call retires a bridge a previous landing missed BEFORE a dev session edits the clone,
#     which the live unit would otherwise be running (isolation = "none").
set -uo pipefail
DST="${1:-$HOME/code/bloodbank-loop}"
SHARED="$HOME/code/33GOD/bloodbank"
git -C "$SHARED" pull -q --rebase --autostash || true
python3 "$SHARED/ops/systemd/redeploy-landed.py" --apply --clone "$DST" || true
# The loop clone is not an enrolled project, so every spec/context file a story writes there is held by the
# artifact sidecar for good and keeps the parity `sidecar` leg (and so the live-gate soak) from ever clearing.
# Dismiss them (records stay; dry-run is the default, --apply closes them).
python3 "$SHARED/services/artifact-sidecar/main.py" --hold-dismiss-workdir "$DST" --apply >/dev/null 2>&1 || true
