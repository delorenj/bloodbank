#!/usr/bin/env bash
# Provision (idempotent) the dedicated bmad-loop clone. `bmad-loop run|validate` refuse a
# dirty tree and the shared bloodbank checkout never is clean, so loops run in a clone.
# Usage: ops/bmad-loop-clone.sh [clone-dir]   (default ~/code/bloodbank-loop)
set -euo pipefail
SRC="$(cd "$(dirname "$0")/.." && pwd)"
DST="${1:-$HOME/code/bloodbank-loop}"
if [ ! -d "$DST/.git" ]; then git clone "$(git -C "$SRC" remote get-url origin)" "$DST"; fi
git -C "$DST" pull -q --rebase origin main
# An untrusted .mise.toml makes the mise `claude` shim exit 1, so every spawned session dies at start.
(cd "$DST" && mise trust -q .)
# BMAD install + project skills are gitignored, so they never come with the clone.
rsync -a "$SRC/_bmad/" "$DST/_bmad/"
rsync -a "$SRC/.agents/" "$DST/.agents/"
# The skill links are relative to the shared checkout's depth: re-point them absolutely.
for l in $(find "$DST/.agents/skills" -maxdepth 1 -type l); do
  ln -sfn "$(readlink -f "$SRC/.agents/skills/$(basename "$l")")" "$l"
done
[ -L "$DST/.claude/skills" ] || { rm -rf "$DST/.claude/skills"; mkdir -p "$DST/.claude"; ln -s ../.agents/skills "$DST/.claude/skills"; }
# Hooks (.claude/settings.json, .codex/hooks.json). init re-adds policy.toml to .gitignore: undo it.
(cd "$DST" && bmad-loop init --project . --cli claude --cli codex --no-skills >/dev/null && git checkout -- .gitignore)
echo "loop clone ready: $DST"
