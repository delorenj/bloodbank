#!/usr/bin/env bash
# Run one bmad-loop epic in the loop clone and land it: run -> rebase onto origin/main -> verify -> push.
# Usage: ops/bmad-loop-epic.sh <epic-number> [clone-dir]
# The loop squashes each story into "story <key>: implemented and reviewed via bmad-loop" and the
# clone's post-commit hook pushes those fast-forward; this lands whatever is left at the end.
# A rebase conflict keeps the story commit's side (loop bookkeeping files are the usual clash).
set -uo pipefail
EPIC="${1:?epic number}"
DST="${2:-$HOME/code/bloodbank-loop}"
cd "$DST" || exit 2
git pull -q --rebase origin main || { echo "pre-run pull failed"; exit 3; }
# Retire a loop-clone bridge a previous landing missed BEFORE this run edits the clone: while the bridge is
# installed the live artifact-service runs the clone's working tree. (By path, so it is read fresh.)
"$DST/ops/bmad-loop-landed.sh" "$DST"
bmad-loop validate --project . >/dev/null || { bmad-loop validate --project . | grep -E 'FAIL'; exit 4; }
bmad-loop run --project . --epic "$EPIC"; rc=$?
echo "bmad-loop exit $rc"
bmad-loop status --project . 2>&1 | head -20

git fetch -q origin main
if ! git rebase origin/main >/dev/null 2>&1; then
  for _ in $(seq 1 50); do
    [ -d .git/rebase-merge ] || [ -d .git/rebase-apply ] || break
    for f in $(git diff --name-only --diff-filter=U); do
      echo "conflict: keeping story side of $f"; git checkout --theirs -- "$f" && git add -- "$f"
    done
    GIT_EDITOR=true git rebase --continue >/dev/null 2>&1 || true
  done
fi

verify_rc=0
python3 - <<'PY' > /tmp/bmad-loop-verify-cmds.$$ || exit 5
import tomllib; print("\n".join(tomllib.load(open(".bmad-loop/policy.toml","rb"))["verify"]["commands"]))
PY
while IFS= read -r c; do
  (eval "$c") > /tmp/bmad-loop-verify.out 2>&1; r=$?
  echo "verify rc=$r :: ${c:0:80} :: $(tail -1 /tmp/bmad-loop-verify.out)"
  [ $r = 0 ] || verify_rc=1
done < /tmp/bmad-loop-verify-cmds.$$
rm -f /tmp/bmad-loop-verify-cmds.$$

# Always land it (solo shop: a red gate is fixed forward, never left on one disk).
git push -q origin HEAD:main && echo "pushed $(git log --oneline -1)"
# Every bloodbank systemd --user unit should run what just landed. A separate script, started by path:
# this file is replaced by the pull it performs, and bash keeps reading its old copy (epic 2 lesson).
"$DST/ops/bmad-loop-landed.sh" "$DST"
echo "EPIC $EPIC loop_rc=$rc verify_rc=$verify_rc"
