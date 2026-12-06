#!/usr/bin/env bash
# Rehearse spec-5-5-before/ROLLBACK.md against a THROWAWAY MinIO container (DW-53). Never touches live MinIO, R2,
# ~/.mc, ~/docker or the real Cloudflare API.
#
#   ops/live/artifact-rollback-rehearsal.sh [--evidence PATH]    # exit 0 only when every assertion passed
#
# What it does:
#   1. starts `minio/minio` on 127.0.0.1:<random port> with a throwaway root (user `delorenj`, random password in memory)
#   2. seeds the PRE-LOCK state from spec-5-5-before/: every policy file, every user of mc-admin-user-list.json, the
#      five `delorenj` service accounts of delorenj-svcaccts.jsonl (key prefix padded to a full key, M1PBXV among them),
#      the buckets projects/share/artifact-private/artifact-staging, and the two machines' alias stores
#      (big-chungus `delo` = root, Mac `delo` = M1PBXV)
#   3. applies the LOCK as story 5.5 did (disable M1PBXV, add agent-general with the committed policy, rebind `delo`)
#      and asserts that a put into `projects/` is refused
#   4. runs ROLLBACK.md steps 1-5 VERBATIM (the fenced bash blocks are extracted from the file, not retyped) with
#      these stubs first on PATH: `mc` (rewrites s3.delo.sh and 127.0.0.1:9012 to the container, refuses any other URL,
#      refuses a config dir outside this run's temp dir), `op` (returns the throwaway secrets), `docker` (logs),
#      `ssh mac CMD` (runs CMD locally against the Mac's own alias store), `curl` (validates the Cloudflare PUT body,
#      sends nothing); HOME is a temp dir holding a copy of the saved agent-pad compose directory
#   5. step 6: the client revert (`git revert --no-commit -X theirs`) in a scratch worktree of skillex all-skills,
#      checked to apply, compile and bring the legacy ARTIFACTS_VIA_SERVICE switch back
#   6. asserts the restore (root puts, M1PBXV is enabled and puts, the compose file equals the saved one, the
#      Cloudflare bodies are valid and name both tokens), then RE-LOCKS and asserts the refusal again
#   7. removes the container, the scratch worktree and every temp dir (also on failure)
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
BEFORE="$REPO/_bmad-output/implementation-artifacts/spec-5-5-before"
AGENT_GENERAL_POLICY="${AGENT_GENERAL_POLICY:-$HOME/docker/stacks/persistence/minio/policies/agent-general-no-artifact-write.json}"
EVIDENCE=""
while [ $# -gt 0 ]; do
  case "$1" in
    --evidence) EVIDENCE="$2"; shift 2 ;;
    *) echo "usage: $0 [--evidence PATH]" >&2; exit 2 ;;
  esac
done
[ -n "$EVIDENCE" ] || EVIDENCE="$HERE/evidence/artifact-service-5-5/rollback-rehearsal-$(date -u +%Y%m%dT%H%M%SZ).txt"

REAL_MC="$(command -v mc)"; REAL_DOCKER="$(command -v docker)"; REAL_CURL="$(command -v curl)"
[ -n "$REAL_MC" ] && [ -n "$REAL_DOCKER" ] && [ -n "$REAL_CURL" ] || { echo "needs mc, docker and curl" >&2; exit 2; }
[ -f "$AGENT_GENERAL_POLICY" ] || { echo "missing $AGENT_GENERAL_POLICY (set AGENT_GENERAL_POLICY)" >&2; exit 2; }

TMP="$(mktemp -d /tmp/rollback-rehearsal.XXXXXX)"; chmod 700 "$TMP"
NAME=minio-rollback-rehearsal
mkdir -p "$(dirname "$EVIDENCE")"
exec > >(tee "$TMP/transcript.txt") 2>&1

FAILS=0; CHECKS=0
pass() { CHECKS=$((CHECKS + 1)); echo "PASS  $1"; }
fail() { CHECKS=$((CHECKS + 1)); FAILS=$((FAILS + 1)); echo "FAIL  $1"; }
ok() { local d="$1"; shift; if "$@" >"$TMP/last.out" 2>&1; then pass "$d"; else fail "$d (rc=$?: $(tr '\n' ' ' <"$TMP/last.out" | cut -c1-200))"; fi; }
refused() { local d="$1"; shift; if "$@" >"$TMP/last.out" 2>&1; then fail "$d (the command succeeded; it should be refused)"; else pass "$d"; fi; }

cleanup() {
  local rc=$?
  echo "-- cleanup"
  "$REAL_DOCKER" rm -f "$NAME" >/dev/null 2>&1 && echo "removed container $NAME"
  git -C "${SKILLEX_ALL_SKILLS_REPO:-/nonexistent}" worktree remove --force "$TMP/revert" >/dev/null 2>&1; git -C "${SKILLEX_ALL_SKILLS_REPO:-/nonexistent}" worktree prune 2>/dev/null
  sleep 0.3
  mkdir -p "$(dirname "$EVIDENCE")"; cp "$TMP/transcript.txt" "$EVIDENCE" 2>/dev/null && echo "transcript: $EVIDENCE"
  rm -rf "$TMP"
  exit "$rc"
}
trap cleanup EXIT

rand() { python3 -c "import secrets,sys; print(secrets.token_hex(int(sys.argv[1])))" "$1"; }
upper() { python3 -c "import secrets,string; print(''.join(secrets.choice(string.ascii_uppercase+string.digits) for _ in range(14)))"; }

echo "== DW-53 rollback rehearsal $(date -u +%FT%TZ), throwaway MinIO only"
echo "repo: $REPO  before-state: $BEFORE"

# ---- 1. the throwaway MinIO
export REHEARSAL_ROOT_USER=delorenj REHEARSAL_ROOT_PASS="$(rand 16)"
"$REAL_DOCKER" rm -f "$NAME" >/dev/null 2>&1
MINIO_ROOT_USER="$REHEARSAL_ROOT_USER" MINIO_ROOT_PASSWORD="$REHEARSAL_ROOT_PASS" \
  "$REAL_DOCKER" run -d --rm --pull never --name "$NAME" -p 127.0.0.1:0:9000 \
  -e MINIO_ROOT_USER -e MINIO_ROOT_PASSWORD minio/minio server /data >/dev/null || { echo "cannot start minio"; exit 2; }
PORT="$("$REAL_DOCKER" port "$NAME" 9000/tcp | head -1 | sed 's/.*://')"
export REHEARSAL_URL="http://127.0.0.1:$PORT" REHEARSAL_TMP="$TMP"
for _ in $(seq 1 60); do "$REAL_CURL" -fs "$REHEARSAL_URL/minio/health/ready" >/dev/null 2>&1 && break; sleep 0.5; done
"$REAL_CURL" -fs "$REHEARSAL_URL/minio/health/ready" >/dev/null 2>&1 || { echo "minio never became ready"; exit 2; }
echo "container $NAME on $REHEARSAL_URL"

ADMIN="$TMP/mc-admin"; BC="$TMP/mc-bigchungus"; MAC="$TMP/mc-mac"; mkdir -p "$ADMIN" "$BC" "$MAC"
export REHEARSAL_MAC_DIR="$MAC"
amc() { MC_CONFIG_DIR="$ADMIN" "$REAL_MC" "$@"; }
bmc() { MC_CONFIG_DIR="$BC" "$REAL_MC" "$@"; }
mmc() { MC_CONFIG_DIR="$MAC" "$REAL_MC" "$@"; }
amc alias set seed "$REHEARSAL_URL" "$REHEARSAL_ROOT_USER" "$REHEARSAL_ROOT_PASS" >/dev/null || { echo "alias failed"; exit 2; }

# ---- 2. the pre-lock state
for b in projects share artifact-private artifact-staging; do amc mb --ignore-existing "seed/$b" >/dev/null; done
BUILTIN="$(amc admin policy ls seed 2>/dev/null)"
for f in "$BEFORE"/policies/*.json; do
  p="$(basename "$f" .json)"
  if grep -qx "$p" <<<"$BUILTIN"; then continue; fi
  amc admin policy create seed "$p" "$f" >/dev/null || fail "seed policy $p"
done
while IFS= read -r line; do
  [ -n "$line" ] || continue
  ak="$(python3 -c "import json,sys; print(json.loads(sys.argv[1])['accessKey'])" "$line")"
  pols="$(python3 -c "import json,sys; print(json.loads(sys.argv[1])['policyName'])" "$line")"
  amc admin user add seed "$ak" "$(rand 12)" >/dev/null || fail "seed user $ak"
  amc admin policy attach seed "${pols//,/ }" --user "$ak" >/dev/null 2>&1 || {
    for p in ${pols//,/ }; do amc admin policy attach seed "$p" --user "$ak" >/dev/null 2>&1 || fail "attach $p to $ak"; done
  }
done <"$BEFORE/mc-admin-user-list.json"
M1KEY=""; M1SECRET=""
while IFS= read -r line; do
  [ -n "$line" ] || continue
  prefix="$(python3 -c "import json,sys; print(json.loads(sys.argv[1])['key_prefix'])" "$line")"
  nm="$(python3 -c "import json,sys; print(json.loads(sys.argv[1])['name'])" "$line")"
  key="${prefix}$(upper)"; secret="$(rand 16)"
  amc admin user svcacct add --access-key "$key" --secret-key "$secret" --name "$nm" seed "$REHEARSAL_ROOT_USER" >/dev/null || fail "seed svcacct $prefix"
  if [ "$prefix" = M1PBXV ]; then M1KEY="$key"; M1SECRET="$secret"; fi
done <"$BEFORE/delorenj-svcaccts.jsonl"
export REHEARSAL_M1_SECRET="$M1SECRET"
[ -n "$M1KEY" ] || { echo "no M1PBXV in the before-state"; exit 2; }
# the machines before the lock: big-chungus delo/delodrive/deloroot = root, the Mac's delo = M1PBXV
for a in delo delodrive deloroot; do bmc alias set "$a" "$REHEARSAL_URL" "$REHEARSAL_ROOT_USER" "$REHEARSAL_ROOT_PASS" >/dev/null; done
mmc alias set delo "$REHEARSAL_URL" "$M1KEY" "$M1SECRET" >/dev/null || fail "Mac delo alias"
echo "seeded: $(amc admin policy ls seed | wc -l) policies, $(amc admin user ls seed | wc -l) users, $(amc admin user svcacct ls seed "$REHEARSAL_ROOT_USER" --json | wc -l) service accounts"
echo hello >"$TMP/probe.txt"
ok "pre-lock: big-chungus delo (root) puts into projects/" bmc cp "$TMP/probe.txt" delo/projects/rehearsal/pre.txt
ok "pre-lock: Mac delo (M1PBXV) puts into projects/" mmc cp "$TMP/probe.txt" delo/projects/rehearsal/pre-mac.txt
amc admin user ls seed --json | grep -q '"ship-board"' && pass "pre-lock: ship-board user present with policy ship-board-rw" || fail "ship-board user missing"

# ---- 3. the lock, as story 5.5 applied it
AGPASS="$(rand 12)"
lock() {
  amc admin user svcacct disable seed "$M1KEY" >/dev/null
  amc admin policy create seed agent-general-no-artifact-write "$AGENT_GENERAL_POLICY" >/dev/null 2>&1
  amc admin user add seed agent-general "$AGPASS" >/dev/null
  amc admin policy attach seed agent-general-no-artifact-write --user agent-general >/dev/null
  for a in delo delodrive deloroot; do bmc alias set "$a" "$REHEARSAL_URL" agent-general "$AGPASS" >/dev/null; done
}
echo "-- lock"
lock
refused "locked: big-chungus delo is refused a put into projects/" bmc cp "$TMP/probe.txt" delo/projects/rehearsal/locked.txt
refused "locked: big-chungus delo is refused a put into share/" bmc cp "$TMP/probe.txt" delo/share/rehearsal/locked.txt
refused "locked: big-chungus delo is refused a put into artifact-private/" bmc cp "$TMP/probe.txt" delo/artifact-private/rehearsal/locked.txt
refused "locked: the disabled M1PBXV key on the Mac is refused" mmc cp "$TMP/probe.txt" delo/projects/rehearsal/locked-mac.txt

# ---- 4. ROLLBACK.md steps 1-5, verbatim, under the stubs
STUBS="$TMP/stubs"; mkdir -p "$STUBS" "$TMP/steps"
cat >"$STUBS/mc" <<EOF
#!/usr/bin/env bash
case "\${MC_CONFIG_DIR:-}" in "$TMP"/*) ;; *) echo "mc stub: refusing a config dir outside the rehearsal (\${MC_CONFIG_DIR:-unset})" >&2; exit 99 ;; esac
args=()
for a in "\$@"; do
  case "\$a" in
    https://s3.delo.sh|http://127.0.0.1:9012) a="$REHEARSAL_URL" ;;
    http://*|https://*) [ "\$a" = "$REHEARSAL_URL" ] || { echo "mc stub: refusing non-rehearsal URL \$a" >&2; exit 99; } ;;
  esac
  args+=("\$a")
done
exec "$REAL_MC" "\${args[@]}"
EOF
cat >"$STUBS/op" <<'EOF'
#!/usr/bin/env bash
[ "$1" = read ] || exit 99
case "$2" in
  op://DeLoSecrets/hwatizsoschtnq5oleume6kdpu/username) printf '%s\n' "$REHEARSAL_ROOT_USER" ;;
  op://DeLoSecrets/hwatizsoschtnq5oleume6kdpu/password) printf '%s\n' "$REHEARSAL_ROOT_PASS" ;;
  "op://DeLoSecrets/msx4eomqfogehgh2p26yvzni4y/Secret Key") printf '%s\n' "$REHEARSAL_M1_SECRET" ;;
  op://DeLoSecrets/Cloudflare/username) printf '%s\n' rehearsal@example.invalid ;;
  op://DeLoSecrets/Cloudflare/globalAPIToken) printf '%s\n' rehearsal-not-a-token ;;
  *) echo "op stub: unknown ref $2" >&2; exit 1 ;;
esac
EOF
cat >"$STUBS/docker" <<EOF
#!/usr/bin/env bash
echo "docker \$*" >>"$TMP/docker-stub.log"
EOF
cat >"$STUBS/ssh" <<EOF
#!/usr/bin/env bash
host="\$1"; shift
[ "\$host" = mac ] || { echo "ssh stub: only 'mac' (got \$host)" >&2; exit 99; }
cmd="\$*"; cmd="\${cmd//\\/opt\\/homebrew\\/bin\\/mc/mc}"
echo "ssh mac: \$cmd" >>"$TMP/ssh-stub.log"
MC_CONFIG_DIR="$MAC" exec bash -c "\$cmd"
EOF
cat >"$STUBS/curl" <<EOF
#!/usr/bin/env bash
url=""; body=""
while [ \$# -gt 0 ]; do
  case "\$1" in
    -X|-H) shift 2 ;;
    --data) body="\$(cat)"; shift 2 ;;
    -s) shift ;;
    *) url="\$1"; shift ;;
  esac
done
case "\$url" in https://api.cloudflare.com/client/v4/user/tokens/*) ;; *) echo "curl stub: refusing \$url" >&2; exit 99 ;; esac
printf '%s\t%s\n' "\$url" "\$body" >>"$TMP/curl-stub.log"
echo '{"success":true,"errors":[],"messages":[],"result":{}}'
EOF
chmod +x "$STUBS"/*
# the saved agent-pad compose directory as the lock left it: a different compose file and no s3.env
PAD="$TMP/home/docker/stacks/websites/agent-pad"; mkdir -p "$PAD"
printf 'services: {}  # the post-lock compose file\n' >"$PAD/compose.yml"

python3 - "$BEFORE/ROLLBACK.md" "$TMP/steps" "$REPO" <<'PY'
import re, sys, pathlib
text, out, repo = pathlib.Path(sys.argv[1]).read_text(), pathlib.Path(sys.argv[2]), sys.argv[3]
for m in re.finditer(r"^## (\d+)\. .*?$(.*?)(?=^## |\Z)", text, re.M | re.S):
    n, body = m.group(1), m.group(2)
    block = re.search(r"```bash\n(.*?)```", body, re.S)
    if block:
        # the one machine-specific path in the file: the checkout the saved files live in
        code = block.group(1).replace("/home/delorenj/code/33GOD/bloodbank", repo)
        (out / f"step{n}.sh").write_text(code)
        print(f"extracted step {n}: {len(code.splitlines())} lines")
PY
runstep() {
  local n="$1"
  echo "-- ROLLBACK.md step $n (verbatim)"
  ( cd "$BEFORE" && PATH="$STUBS:$PATH" HOME="$TMP/home" MC_CONFIG_DIR="$BC" bash -eo pipefail "$TMP/steps/step$n.sh" ) >"$TMP/step$n.out" 2>&1
  local rc=$?
  sed 's/^/    /' "$TMP/step$n.out" | cut -c1-240 | head -20
  return $rc
}
ok "step 1 (rebind the root aliases) runs" runstep 1
grep -q "restart hot-master comfyui-s3-mirror" "$TMP/docker-stub.log" && pass "step 1 restarts hot-master and comfyui-s3-mirror (stub saw it, no real restart)" || fail "step 1 did not restart the mirrors"
ok "after step 1: delo is root again and can administer (admin info)" bmc admin info delo
ok "step 2 (re-enable M1PBXV, rebind the Mac) runs" runstep 2
ok "step 3 (drop agent-general) runs" runstep 3
ok "step 4 (re-enable both Cloudflare tokens) runs" runstep 4
ok "step 5 (agent-pad compose and s3.env) runs" runstep 5

# ---- the restore assertions
ok "restored: big-chungus delo puts into projects/" bmc cp "$TMP/probe.txt" delo/projects/rehearsal/restored.txt
ok "restored: big-chungus delodrive puts into projects/" bmc cp "$TMP/probe.txt" delodrive/projects/rehearsal/restored-drive.txt
ok "restored: big-chungus deloroot puts into share/" bmc cp "$TMP/probe.txt" deloroot/share/rehearsal/restored-root.txt
ok "restored: the Mac's delo (M1PBXV, rebound over ssh) puts into projects/" mmc cp "$TMP/probe.txt" delo/projects/rehearsal/restored-mac.txt
amc admin user svcacct info seed "$M1KEY" --json 2>/dev/null | grep -q '"accountStatus":"on"' && pass "restored: M1PBXV is enabled" || fail "M1PBXV is not enabled"
amc admin user ls seed --json | grep -q '"agent-general"' && fail "agent-general is still a user after step 3" || pass "step 3 removed the agent-general user"
mmc alias ls delo --json | grep -q "$M1KEY" && pass "the Mac's alias holds the M1PBXV key again" || fail "the Mac's alias does not hold the key"
ok "ROLLBACK step 7: a throwaway projects/ key is removed again" bmc rm delo/projects/rehearsal/restored.txt
python3 - "$TMP/curl-stub.log" "$BEFORE/cloudflare-shared-tokens.json" <<'PY' && pass "step 4: both Cloudflare PUT bodies are valid, active, named for the two saved tokens" || fail "step 4: Cloudflare bodies wrong"
import json, sys
calls = [l.rstrip("\n").split("\t", 1) for l in open(sys.argv[1])]
saved = {t["id"]: t for t in json.load(open(sys.argv[2]))}
assert len(calls) == len(saved) == 2, (len(calls), len(saved))
seen = set()
for url, body in calls:
    tid = url.rsplit("/", 1)[1]
    doc = json.loads(body)
    assert tid in saved and doc["status"] == "active" and doc["name"] == saved[tid]["name"], tid
    assert doc["policies"] == saved[tid]["policies"] and set(doc) <= {"name", "policies", "condition", "expires_on", "status"}
    seen.add(tid)
assert seen == set(saved)
PY
cmp -s "$PAD/compose.yml" "$BEFORE/agent-pad-compose.yml.before" && pass "step 5: compose.yml equals the saved agent-pad-compose.yml.before" || fail "step 5: compose.yml differs from the saved file"
grep -qx "S3_ACCESS_KEY=$REHEARSAL_ROOT_USER" "$PAD/s3.env" && [ "$(stat -c %a "$PAD/s3.env")" = 600 ] \
  && pass "step 5: s3.env holds the root pair, mode 600" || fail "step 5: s3.env wrong"
grep -q "compose up -d agent-pad-upload" "$TMP/docker-stub.log" && pass "step 5 brings agent-pad-upload up (stub saw it)" || fail "step 5 did not run compose up"
[ ! -s "$TMP/docker-stub.log" ] || sed 's/^/    docker stub: /' "$TMP/docker-stub.log"

# ---- step 6: the client revert, in a scratch worktree of the skillex all-skills checkout (the real one is never touched)
SKILLEX_ALL_SKILLS_REPO="${SKILLEX_ALL_SKILLS_REPO:-$HOME/code/skillex/all-skills}"
echo "-- ROLLBACK.md step 6 (verbatim, cd redirected to a scratch worktree of $SKILLEX_ALL_SKILLS_REPO)"
if [ -f "$TMP/steps/step6.sh" ] && git -C "$SKILLEX_ALL_SKILLS_REPO" worktree add --detach "$TMP/revert" HEAD >/dev/null 2>&1; then
  grep -v '^git commit' "$TMP/steps/step6.sh" >"$TMP/steps/step6-nocommit.sh"  # a scratch commit would run the repo's hooks
  before_n="$(grep -c ARTIFACTS_VIA_SERVICE "$TMP/revert/artifacts/scripts/publish.py")"
  if ( cd "$BEFORE" && SKILLEX_ALL_SKILLS="$TMP/revert" bash -eo pipefail "$TMP/steps/step6-nocommit.sh" ) >"$TMP/step6.out" 2>&1; then
    after_n="$(grep -c ARTIFACTS_VIA_SERVICE "$TMP/revert/artifacts/scripts/publish.py")"
    pass "step 6: the client revert applies and compiles ($(git -C "$TMP/revert" diff --cached --stat | tail -1 | sed 's/^ *//'))"
    # -X theirs also drops later code fixes inside conflicting hunks (the doc says so); the step's own `git log` names the commits to re-apply
    echo "    note: later client commits the revert may have dropped (ROLLBACK.md step 6 re-apply list):"; sed 's/^/      /' "$TMP/step6.out" | grep -E '^      [0-9a-f]{7,} ' | head -12
    [ "$after_n" -gt "$before_n" ] && pass "step 6: the legacy ARTIFACTS_VIA_SERVICE switch is back in publish.py ($before_n -> $after_n references)" || fail "step 6: ARTIFACTS_VIA_SERVICE did not come back"
  else
    sed 's/^/    /' "$TMP/step6.out" | head -12
    fail "step 6: the client revert did not apply"
  fi
  git -C "$SKILLEX_ALL_SKILLS_REPO" worktree remove --force "$TMP/revert" >/dev/null 2>&1; git -C "$SKILLEX_ALL_SKILLS_REPO" worktree prune
else
  fail "step 6: no step 6 block, or the scratch worktree could not be created"
fi

# ---- 5. re-lock and prove the refusal again
echo "-- re-lock"
lock
refused "re-locked: big-chungus delo is refused a put into projects/" bmc cp "$TMP/probe.txt" delo/projects/rehearsal/relocked.txt
refused "re-locked: big-chungus delo is refused a put into share/" bmc cp "$TMP/probe.txt" delo/share/rehearsal/relocked.txt
refused "re-locked: the disabled M1PBXV key on the Mac is refused" mmc cp "$TMP/probe.txt" delo/projects/rehearsal/relocked-mac.txt
amc admin user svcacct info seed "$M1KEY" --json 2>/dev/null | grep -q '"accountStatus":"off"' && pass "re-locked: M1PBXV is disabled" || fail "M1PBXV is not disabled after the re-lock"

echo "== $CHECKS checks, $FAILS failed"
[ "$FAILS" -eq 0 ]
