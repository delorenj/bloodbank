#!/usr/bin/env bash
# Run every [verify] command of .bmad-loop/policy.toml in a checkout and prove the whole gate ran.
# Usage: ops/bmad-loop-verify.sh [checkout-dir]
# Exit 0 when every command ran and passed; 1 when one failed; 2 when fewer ran than the policy lists;
# 3 when the policy is unreadable or lists no command.
#
# Each command runs in its own subshell from the checkout root, with stdin from /dev/null, bounded by the
# policy's command_timeout_min. The list is read into an array before the first command starts, so no
# command can consume it. (Epic 5 landing: the commands ran inside `while read c; ...; done < list` and
# inherited the list as stdin; the sidecar suite, through mise, read it, the loop ended after 8 of 12 and
# verify_rc=0 was reported for a partial gate.)
set -uo pipefail
DIR="${1:-.}"
cd "$DIR" || exit 3
LIST="$(mktemp)"
OUT="$(mktemp)"
trap 'rm -f "$LIST" "$OUT"' EXIT
# NUL-separated: the policy's command count, its per-command timeout in minutes, then each command.
python3 - "$LIST" <<'PY'
import sys, tomllib
try:
    verify = tomllib.load(open(".bmad-loop/policy.toml", "rb")).get("verify", {})
except Exception as exc:
    print(f"verify: cannot read .bmad-loop/policy.toml ({exc})")
    sys.exit(3)
raw = verify.get("commands", [])
if not isinstance(raw, list):
    print(f"verify: malformed [verify] commands: expected a list, got {type(raw).__name__}")
    sys.exit(3)
# M is the policy's own count, taken BEFORE any filtering: a non-string or blank entry is a malformed policy
# (it would otherwise be dropped or run as `bash -c ""` and pass), never a smaller gate.
bad = [i for i, c in enumerate(raw, 1) if not isinstance(c, str) or not c.strip()]
if bad:
    for i in bad:
        print(f"verify: malformed [verify] command #{i}: {raw[i - 1]!r} (must be a non-blank string)")
    sys.exit(3)
with open(sys.argv[1], "w") as fh:
    fh.write("\0".join([str(len(raw)), str(verify.get("command_timeout_min", 30))] + raw) + "\0")
PY
rc=$?
[ "$rc" = 0 ] || exit "$rc"
mapfile -d '' -t ROWS < "$LIST"
WANT="${ROWS[0]:-0}"
TIMEOUT_MIN="${ROWS[1]:-30}"
CMDS=("${ROWS[@]:2}")
if [ "$WANT" = 0 ] || [ "${#CMDS[@]}" = 0 ]; then
  echo "verify: no [verify] commands in .bmad-loop/policy.toml"
  exit 3
fi

ran=0
failed=0
for c in "${CMDS[@]}"; do
  # No --kill-after: this host's timeout (uutils) then exits 125 instead of 124 on expiry.
  timeout "${TIMEOUT_MIN}m" bash -c "$c" </dev/null >"$OUT" 2>&1
  r=$?
  ran=$((ran + 1))
  echo "verify rc=$r :: ${c:0:80} :: $(tail -1 "$OUT")"
  [ "$r" = 0 ] || failed=$((failed + 1))
done

echo "verify ran $ran of $WANT commands, $failed failed"
[ "$ran" = "$WANT" ] || { echo "verify: PARTIAL GATE ($ran of $WANT ran)"; exit 2; }
[ "$failed" = 0 ] || exit 1
exit 0
