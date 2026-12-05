#!/usr/bin/env bash
# Make a Mac (or any ssh-reachable macOS host) a working artifact publisher for artifact-service (I-16).
# Run from big-chungus. Idempotent: a second run changes nothing and says so.
#
#   ops/live/mac-artifact-client-setup.sh [--force-alias] [--skip-alias] HOST      # e.g. HOST = mac
#
# What it does on HOST (never writes a secret into a file in any repo):
#   1. PATH      a marked block in ~/.zshenv puts /opt/homebrew/bin and ~/.local/bin on the PATH of
#                NON-interactive ssh commands (publish.py calls a bare `mc`, the proofs run over ssh).
#   2. mc        installs the MinIO client (brew `minio-mc`; the minio/stable/mc tap formula downloads a
#                dl.min.io binary that now answers 410). Verifies it is the MinIO client, not Midnight Commander.
#   3. skillex   ~/code/skillex cloned/fast-forwarded from delorenj/skillex (a clone whose origin points
#                at delorenj/skills is retargeted), submodule all-skills over ssh, on main, fast-forwarded.
#                The node skillex CLI (@delorenj/skillex@latest, never pinned) replaces a legacy python one.
#   4. sources   clones the repo-owned skill sources (link-mode in all-skills/sources.toml) that the global
#                selection needs, to ~/code/<checkout id>.
#   5. skills    installs big-chungus's canonical ~/.agents/skills.json (old copy kept as skills.json.pre-*),
#                moves a symlinked ~/.agents/skills and real client alias dirs (~/.kimi/skills, ...) aside
#                as *.pre-skillex-<stamp>, then `skillex sync --scope global` and proves the second run is a no-op.
#   6. aliases   three NON-ROOT mc aliases (stories 5.4 and 5.5), read here with op from DeLoSecrets and sent over ssh stdin:
#                  artifacts        https://s3.delo.sh, MinIO user artifact-agent (stage + read; no write or delete in
#                                   projects/share/artifact-private)        item "MinIO artifact agent (stage+read)"
#                  artifacts-video  the R2 endpoint, a bucket-video read-only token
#                                                                           item "Cloudflare R2 - video reader (agents)"
#                  delo             https://s3.delo.sh, MinIO user agent-general (full S3 on the other buckets, read only
#                                   on projects/share, nothing on artifact-private; HeyMa `transcribe` uses it for
#                                   `recordings`)                            item "MinIO agent general (no artifact writes)"
#                Root never lands on a Mac. --force-alias rewrites all three (it is how an old root `delo` is replaced).
#                A re-run changes nothing and says so. Then ~/.mc/config.json.old is made equal to config.json (mc keeps
#                the previous config there, which would still hold a replaced root key).
#
# Then prove it: ops/live/artifact-service-client-staging-proof.py --stage-only-mib 200 (on the host),
# and: python3 ops/live/artifact-service-default-on-proof.py --ssh HOST   (from here).
set -euo pipefail

FORCE_ALIAS=0
SKIP_ALIAS=0
HOST=""
for a in "$@"; do
  case "$a" in
    --force-alias) FORCE_ALIAS=1 ;;
    --skip-alias) SKIP_ALIAS=1 ;;
    -h|--help) sed -n '2,33p' "$0"; exit 0 ;;
    -*) echo "unknown option $a" >&2; exit 2 ;;
    *) HOST="$a" ;;
  esac
done
[ -n "$HOST" ] || { echo "usage: $0 [--force-alias] [--skip-alias] HOST" >&2; exit 2; }

ALL_SKILLS="${ALL_SKILLS:-$HOME/code/skillex/all-skills}"
CANON_SELECTION="${CANON_SELECTION:-$HOME/.agents/skills.json}"
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=15 "$HOST")
STAMP="$(date +%Y%m%d-%H%M%S)"

say() { printf '== %s\n' "$*"; }

# ---- local inputs --------------------------------------------------------------------------------
[ -f "$CANON_SELECTION" ] || { echo "no canonical selection at $CANON_SELECTION" >&2; exit 1; }
[ -f "$ALL_SKILLS/sources.toml" ] || { echo "no $ALL_SKILLS/sources.toml" >&2; exit 1; }

# Repo-owned (link-mode) sources whose skills the global selection names: "<checkout> <repo>" per line.
SOURCES="$(python3 - "$ALL_SKILLS/sources.toml" "$CANON_SELECTION" <<'PY'
import json, sys, tomllib
declared = tomllib.load(open(sys.argv[1], "rb"))
selected = set(json.load(open(sys.argv[2])).get("skills", []))
for src in declared.get("source", []):
    if src.get("mode") != "link":
        continue
    names = {s if isinstance(s, str) else s["name"] for s in src.get("skills", [])}
    if names & selected:
        print(src.get("checkout", src["name"]), src["repo"])
PY
)"

"${SSH[@]}" true || { echo "cannot ssh to $HOST" >&2; exit 1; }
[ "$("${SSH[@]}" uname -s)" = Darwin ] || { echo "$HOST is not macOS" >&2; exit 1; }

# ---- remote: everything that needs no secret ------------------------------------------------------
say "host setup on $HOST"
# The script itself is stdin, so the sources and the selection travel base64-encoded as arguments.
SRC_B64="$(printf '%s' "$SOURCES" | base64 | tr -d '\n')"
SEL_B64="$(base64 < "$CANON_SELECTION" | tr -d '\n')"

"${SSH[@]}" "/bin/bash -s -- $STAMP '$SRC_B64' '$SEL_B64'" <<'REMOTE'
set -euo pipefail
STAMP="$1"; SRC_B64="$2"; SEL_B64="$3"
export PATH="/opt/homebrew/bin:$HOME/.local/bin:$PATH"
export HOMEBREW_NO_AUTO_UPDATE=1
say() { printf '  -- %s\n' "$*"; }
die() { printf '  !! %s\n' "$*" >&2; exit 1; }
command -v brew >/dev/null || die "Homebrew is not at /opt/homebrew (install it first)"
command -v node >/dev/null || die "node is missing (brew install node)"
command -v git  >/dev/null || die "git is missing"

# 1. PATH for non-interactive ssh ---------------------------------------------------------------
ZSHENV="$HOME/.zshenv"
BEGIN='# >>> artifact-client PATH (mac-artifact-client-setup.sh) >>>'
END='# <<< artifact-client PATH <<<'
if grep -qF "$BEGIN" "$ZSHENV" 2>/dev/null; then
  say "PATH block already in ~/.zshenv"
else
  { [ -s "$ZSHENV" ] && [ -n "$(tail -c1 "$ZSHENV")" ] && echo; \
    printf '%s\nexport PATH="$PATH:/opt/homebrew/bin:$HOME/.local/bin"\n%s\n' "$BEGIN" "$END"; } >> "$ZSHENV"
  say "added the PATH block to ~/.zshenv"
fi

# 2. mc -------------------------------------------------------------------------------------------
is_minio_mc() { command -v mc >/dev/null && mc --version 2>&1 | head -3 | grep -qi 'minio\|RELEASE\.'; }
if is_minio_mc; then
  say "mc already installed: $(mc --version 2>&1 | head -1)"
else
  command -v mc >/dev/null && die "a different mc is on the PATH ($(command -v mc)); remove it (Midnight Commander conflicts) and rerun"
  brew install minio-mc >/dev/null 2>&1 || brew install minio/stable/mc >/dev/null 2>&1 || die "could not install mc (brew minio-mc, then minio/stable/mc)"
  is_minio_mc || die "mc installed but is not the MinIO client"
  say "installed mc: $(mc --version 2>&1 | head -1)"
fi

# 3. skillex checkout + CLI -------------------------------------------------------------------------
mkdir -p "$HOME/code"
SK="$HOME/code/skillex"
if [ ! -d "$SK/.git" ]; then
  git clone -q git@github.com:delorenj/skillex.git "$SK"
  say "cloned skillex"
fi
cd "$SK"
origin="$(git config --get remote.origin.url || true)"
if [ "$origin" != "git@github.com:delorenj/skillex.git" ]; then
  git config remote.origin.url git@github.com:delorenj/skillex.git
  say "retargeted skillex origin ($origin)"
fi
git fetch -q origin
git merge --ff-only origin/main >/dev/null 2>&1 || say "skillex is not fast-forwardable (local work?); left as is: $(git rev-parse --short HEAD)"
# .gitmodules uses https for the private skills repo, which has no credentials here; use ssh.
git submodule init all-skills >/dev/null 2>&1 || true
git config submodule.all-skills.url git@github.com:delorenj/skills.git
if [ -d all-skills ] && [ -n "$(ls -A all-skills 2>/dev/null)" ] && ! git -C all-skills rev-parse --git-dir >/dev/null 2>&1; then
  mv all-skills "/tmp/all-skills-leftover-$STAMP"; mkdir all-skills
  say "moved a non-git all-skills dir to /tmp/all-skills-leftover-$STAMP"
fi
git submodule update --init all-skills >/dev/null 2>&1 || die "all-skills submodule would not initialise (ssh access to delorenj/skills?)"
git -C all-skills fetch -q origin
git -C all-skills checkout -q main
git -C all-skills merge --ff-only origin/main >/dev/null 2>&1 || say "all-skills is not fast-forwardable; left at $(git -C all-skills rev-parse --short HEAD)"
say "skillex $(git rev-parse --short HEAD), all-skills $(git -C all-skills rev-parse --short HEAD) on main"

mkdir -p "$HOME/.local"
if [ -e "$HOME/.local/bin/skillex" ] || [ -L "$HOME/.local/bin/skillex" ]; then
  if [ "$(readlink "$HOME/.local/bin/skillex" 2>/dev/null || true)" != "../lib/node_modules/@delorenj/skillex/dist/cli.js" ]; then
    mv "$HOME/.local/bin/skillex" "$HOME/.local/bin/skillex.legacy-$STAMP"
    say "moved the legacy skillex launcher aside"
  fi
fi
npm install -g --prefix "$HOME/.local" @delorenj/skillex@latest >/dev/null 2>&1 || die "npm install @delorenj/skillex failed"
say "skillex CLI $(skillex --version)"

# 4. repo-owned skill sources the global selection needs ---------------------------------------------
{ printf '%s' "$SRC_B64" | base64 -d; echo; } | while read -r checkout repo; do
  [ -n "${checkout:-}" ] || continue
  if [ -d "$HOME/code/$checkout/.git" ]; then
    say "source $checkout present"
  else
    git clone -q "$repo" "$HOME/code/$checkout" || die "cannot clone $repo to ~/code/$checkout"
    say "cloned source $checkout"
  fi
done

# 5. global selection + activation roots ----------------------------------------------------------------
mkdir -p "$HOME/.agents"
cd "$HOME/.agents"
printf '%s' "$SEL_B64" | base64 -d > "$HOME/.agents/skills.json.canon-new"
if cmp -s skills.json skills.json.canon-new; then
  rm -f skills.json.canon-new
  say "skills.json already equals the canonical selection"
else
  [ -f skills.json ] && cp -p skills.json "skills.json.pre-$STAMP"
  mv skills.json.canon-new skills.json
  say "installed the canonical skills.json (old one: skills.json.pre-$STAMP)"
fi
if [ -L "$HOME/.agents/skills" ]; then
  mv "$HOME/.agents/skills" "$HOME/.agents/skills.symlink-aside-$STAMP"
  say "moved the old ~/.agents/skills symlink aside"
fi

SAFE='^/Users/[^/]+/(\.kimi|\.openclaw|\.zcode|\.opencode|\.copilot|\.gemini|\.codex|\.claude|\.config/opencode)/skills$'
for _ in 1 2 3 4 5 6 7 8; do
  out="$(skillex sync --scope global --json 2>&1 || true)"
  verdict="$(printf '%s' "$out" | /usr/bin/python3 -c '
import json, sys
d = json.load(sys.stdin)
f = d.get("findings") or []
if d.get("ok"):
    print("OK")
else:
    for x in f:
        print(x.get("code"), x.get("path", ""))
' 2>&1)"
  [ "$verdict" = OK ] && break
  code="${verdict%% *}"; path="${verdict#* }"
  if [ "$code" = E_ACTIVATION_CONFLICT ] && [ -d "$path" ] && [ ! -L "$path" ] && printf '%s' "$path" | grep -Eq "$SAFE"; then
    mv "$path" "$path.pre-skillex-$STAMP"
    say "moved foreign client skills dir aside: $path"
    continue
  fi
  die "skillex sync refused: $verdict (resolve it by hand; never delete foreign content)"
done
[ "$verdict" = OK ] || die "skillex sync did not converge"
skillex sync --scope global --dry-run --exit-code >/dev/null 2>&1 || die "second sync still plans changes"
for s in artifacts artifact-service; do
  real="$(/usr/bin/python3 -c "import os,sys;print(os.path.realpath(os.path.expanduser('~/.agents/skills/'+sys.argv[1])))" "$s")"
  [ "$real" = "$HOME/code/skillex/all-skills/$s" ] || die "~/.agents/skills/$s resolves to $real"
done
say "global selection synced; artifacts and artifact-service resolve into all-skills; second sync is a no-op"
REMOTE

# ---- the scoped mc aliases (secrets) ---------------------------------------------------------------------------
# DeLoSecrets items by UUID (never by title: the vault has duplicate titles).
AGENT_ITEM="${ARTIFACT_AGENT_ITEM:-zvxa9ak0g2bfd20rpjl4n6u5ct}"          # "MinIO artifact agent (stage+read)"
VIDEO_READER_ITEM="${VIDEO_READER_ITEM:-3ntydxz0btynchuy8d55vcjovi}"      # "Cloudflare R2 - video reader (agents)"
GENERAL_ITEM="${AGENT_GENERAL_ITEM:-c7u1lqhu7hcv287xf7k1dd3bkd}"          # "MinIO agent general (no artifact writes)"

# alias_state ALIAS WANT_ACCESS_KEY WANT_URL -> "ok" when the host already has that alias with that key and URL.
alias_state() {
  "${SSH[@]}" "PATH=/opt/homebrew/bin:\$PATH; mc alias list $1 --json 2>/dev/null | head -1" | python3 -c '
import json, sys
want_key, want_url = sys.argv[1:3]
try:
    row = json.loads(sys.stdin.readline())
except ValueError:
    print("absent"); sys.exit(0)
if row.get("status") != "success":
    print("absent")
else:
    print("ok" if row.get("accessKey") == want_key and row.get("URL", "").rstrip("/") == want_url.rstrip("/")
          else "different")' "$2" "$3"
}

# set_alias ALIAS URL ACCESS_KEY SECRET_KEY: the secret travels on ssh stdin, never in argv or a file.
set_alias() {
  local set_cmd='export PATH=/opt/homebrew/bin:$PATH; read -r ak; read -r sk; mc alias set '"$1 $2"' "$ak" "$sk" >/dev/null'
  printf '%s\n%s\n' "$3" "$4" | "${SSH[@]}" "/bin/bash -c '$set_cmd'"
}

if [ "$SKIP_ALIAS" = 1 ]; then
  say "aliases skipped"
else
  say "mc aliases artifacts, artifacts-video and delo on $HOST"
  agent_user="$(op read "op://DeLoSecrets/$AGENT_ITEM/username")"
  state="$(alias_state artifacts "$agent_user" https://s3.delo.sh)"
  if [ "$state" = ok ] && [ "$FORCE_ALIAS" = 0 ] && \
     "${SSH[@]}" 'PATH=/opt/homebrew/bin:$PATH; mc stat artifacts/artifact-staging >/dev/null 2>&1'; then
    echo "  -- alias artifacts already works (use --force-alias to rewrite it)"
  else
    agent_secret="$(op read "op://DeLoSecrets/$AGENT_ITEM/credential")"  # assigned first: set -e sees a failed read
    [ -n "$agent_secret" ] || die "empty credential in $AGENT_ITEM"
    set_alias artifacts https://s3.delo.sh "$agent_user" "$agent_secret"
    echo "  -- alias artifacts written ($state before)"
  fi
  video_endpoint="$(op read "op://DeLoSecrets/$VIDEO_READER_ITEM/endpoint")"
  video_key="$(op read "op://DeLoSecrets/$VIDEO_READER_ITEM/access_key_id")"
  state="$(alias_state artifacts-video "$video_key" "$video_endpoint")"
  if [ "$state" = ok ] && [ "$FORCE_ALIAS" = 0 ] && \
     "${SSH[@]}" 'PATH=/opt/homebrew/bin:$PATH; mc ls artifacts-video/video >/dev/null 2>&1'; then
    echo "  -- alias artifacts-video already works (use --force-alias to rewrite it)"
  else
    video_secret="$(op read "op://DeLoSecrets/$VIDEO_READER_ITEM/secret_access_key")"
    [ -n "$video_secret" ] || die "empty secret_access_key in $VIDEO_READER_ITEM"
    set_alias artifacts-video "$video_endpoint" "$video_key" "$video_secret"
    echo "  -- alias artifacts-video written ($state before)"
  fi
  general_user="$(op read "op://DeLoSecrets/$GENERAL_ITEM/username")"
  state="$(alias_state delo "$general_user" https://s3.delo.sh)"
  if [ "$state" = ok ] && [ "$FORCE_ALIAS" = 0 ] && \
     "${SSH[@]}" 'PATH=/opt/homebrew/bin:$PATH; mc ls delo/ >/dev/null 2>&1'; then
    echo "  -- alias delo already works (use --force-alias to rewrite it)"
  else
    general_secret="$(op read "op://DeLoSecrets/$GENERAL_ITEM/credential")"
    [ -n "$general_secret" ] || die "empty credential in $GENERAL_ITEM"
    set_alias delo https://s3.delo.sh "$general_user" "$general_secret"
    echo "  -- alias delo written ($state before)"
  fi
  for a in artifacts artifacts-video delo; do
    "${SSH[@]}" "PATH=/opt/homebrew/bin:\$PATH; mc alias list $a --json" | python3 -c '
import json, sys
row = json.loads(sys.stdin.readline())
print("  -- mc alias list", sys.argv[1] + ":", row.get("status"), row.get("URL"), row.get("accessKey"))
sys.exit(0 if row.get("status") == "success" else 1)' "$a"
  done
  # mc rewrites config.json.old with the PREVIOUS config on every alias change: make it equal to the current one.
  if "${SSH[@]}" 'cmp -s ~/.mc/config.json ~/.mc/config.json.old'; then
    echo "  -- config.json.old already equals config.json"
  else
    "${SSH[@]}" 'cp ~/.mc/config.json ~/.mc/config.json.old && chmod 600 ~/.mc/config.json.old'
    echo "  -- config.json.old overwritten with the current config (no replaced key survives there)"
  fi
fi
say "done: $HOST is an artifact publisher"
