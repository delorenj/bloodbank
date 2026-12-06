# Story 5.5 rollback: restore the pre-lock state

Saved on 2026-12-05 before the first change. No secret value is in this directory: root appears only as the
`op://DeLoSecrets/hwatizsoschtnq5oleume6kdpu/...` reference (item "DeLoDrive (MinIO)", the same fields
`~/docker/stacks/persistence/minio/.env.op` uses). `op` here is `op-router`. Run every command from the machine named.

Use this when a post-lock publish fails or a legitimate consumer gets AccessDenied. Record why in the story's Auto Run Result.

**Order matters.** Run the steps in order, from this directory (`cd` here first: step 4 reads `cloudflare-shared-tokens.json`
by relative path). Step 1 must come first: the current `delo` alias is `agent-general`, which has no admin rights, so step 2's
`mc admin user svcacct ...` only works once step 1 has rebound `delo` to root. Steps 1-5 restore every writer; step 6 only
restores the retired client code and can wait.

**Rehearsed (DW-53).** `ops/live/artifact-rollback-rehearsal.sh` runs steps 1-6 as written against a throwaway MinIO container
(never the live MinIO, R2 or `~/.mc`): it seeds the pre-lock policies, users and service accounts from this directory, applies the
lock, runs the steps, asserts the restore and re-locks. Transcripts are in `ops/live/evidence/artifact-service-5-5/rollback-rehearsal-*.txt`.
Re-run it after changing this file.

## 1. big-chungus: rebind the root aliases

```bash
ROOT_USER=$(op read op://DeLoSecrets/hwatizsoschtnq5oleume6kdpu/username)
ROOT_PASS=$(op read op://DeLoSecrets/hwatizsoschtnq5oleume6kdpu/password)
mc alias set delo      https://s3.delo.sh      "$ROOT_USER" "$ROOT_PASS"
mc alias set delodrive http://127.0.0.1:9012   "$ROOT_USER" "$ROOT_PASS"
mc alias set deloroot  https://s3.delo.sh      "$ROOT_USER" "$ROOT_PASS"
unset ROOT_USER ROOT_PASS
docker restart hot-master comfyui-s3-mirror     # they bind-mount ~/.mc/config.json
```

`machine-aliases.txt` lists the aliases that existed (name, URL, 6-character key prefix).

## 2. Mac: rebind `delo` to the root service account and re-enable it

The Mac's `delo` was the root service account `M1PBXV...` (item "MinIO", `msx4eomqfogehgh2p26yvzni4y`).

```bash
# on big-chungus: find the full key by its prefix and enable it
KEY=$(mc admin user svcacct list delo delorenj --json | python3 -c "import sys,json; [print(json.loads(l)['accessKey']) for l in sys.stdin if json.loads(l)['accessKey'].startswith('M1PBXV')]")
mc admin user svcacct enable delo "$KEY"
# put the key back in the Mac's alias over ssh (stdin, never argv)
SECRET=$(op read "op://DeLoSecrets/msx4eomqfogehgh2p26yvzni4y/Secret Key")      # item "MinIO": fields "Access Key" and "Secret Key"
printf '%s\n%s\n' "$KEY" "$SECRET" | ssh mac 'read -r k; read -r s; /opt/homebrew/bin/mc alias set delo https://s3.delo.sh "$k" "$s"'
```

The item's fields are `Access Key` (should read `M1PBXV...`), `Secret Key` and `Endpoint`.
The Mac's alias list before the lock is in `machine-aliases.txt`.

## 3. MinIO: re-add the user, if the agent-general user has to go

Nothing about `agent-general` has to be undone for the rollback above to work, since root is again bound. To remove it:

```bash
mc admin user rm delo agent-general
mc admin policy rm delo agent-general-no-artifact-write
```

Every policy as it was is in `policies/<name>.json`; the user list is `mc-admin-user-list.json`; the `delorenj`
service accounts with their status (all `on`) are in `delorenj-svcaccts.jsonl`. No other user or policy is changed by the story.

## 4. Cloudflare R2: re-enable both shared tokens

`cloudflare-shared-tokens.json` holds each token's full body (id, name, status `active`, policies, condition, expiry).
Use the global key from item `Cloudflare` (`username` = the account email, `globalAPIToken`).

```bash
CF_EMAIL=$(op read op://DeLoSecrets/Cloudflare/username); CF_KEY=$(op read op://DeLoSecrets/Cloudflare/globalAPIToken)
for ID in $(python3 -c "import json; [print(t['id']) for t in json.load(open('cloudflare-shared-tokens.json'))]"); do
  python3 - "$ID" <<'PY' | curl -s -X PUT -H "X-Auth-Email: $CF_EMAIL" -H "X-Auth-Key: $CF_KEY" -H 'Content-Type: application/json' \
      --data @- "https://api.cloudflare.com/client/v4/user/tokens/$ID"
import json,sys
t=[t for t in json.load(open('cloudflare-shared-tokens.json')) if t['id']==sys.argv[1]][0]
body={k:t[k] for k in ('name','policies','condition','expires_on') if t.get(k) is not None}
body['status']='active'
print(json.dumps(body))
PY
done
```

A token that was DELETED (not disabled) cannot come back. Mint a new one with the same policies, put the pair in the shared
item "Cloudflare R2 - video bucket (v.delo.sh)" (`yd5qvshbstx2kfn2gualwm2jwa`: `access_key_id` = token id, `secret_access_key` = sha256 of the token value) and point the legacy code at it.

## 5. agent-pad: restore the root env file and the compose wiring

```bash
cd ~/docker/stacks/websites/agent-pad
cp /home/delorenj/code/33GOD/bloodbank/_bmad-output/implementation-artifacts/spec-5-5-before/agent-pad-compose.yml.before compose.yml
umask 077
printf 'S3_ACCESS_KEY=%s\nS3_SECRET_KEY=%s\n' \
  "$(op read op://DeLoSecrets/hwatizsoschtnq5oleume6kdpu/username)" \
  "$(op read op://DeLoSecrets/hwatizsoschtnq5oleume6kdpu/password)" > s3.env
docker compose up -d agent-pad-upload
```

(`s3.env` held only `S3_ACCESS_KEY` and `S3_SECRET_KEY`, the root pair; it is gitignored by `*.env`.)

## 6. Client and reader commits

Steps 1-5 already restore every writer; this step brings the retired client write path back. A plain `git revert` of the story's
commits no longer applies (later commits edited the same files: the rehearsal's first run conflicted in `artifact-service/SKILL.md`
for the client and in five files here), so revert with `-X theirs`. `-X theirs` resolves every conflicting hunk to the pre-story
text, so it also drops any later code fix that landed inside such a hunk (rehearsed against skillex all-skills 283092e: 14 files
change, 1613 insertions and 513 deletions, and the DW-17 pre-stat 1 GiB refusal in `publish.py` and `bus.py` disappears). It is
not only doc hunks. The block below lists the later commits to re-apply by hand after the revert.

```bash
# skillex all-skills (the artifacts client): newest first. ARTIFACTS_VIA_SERVICE=0 and the root-alias publish path return.
cd "${SKILLEX_ALL_SKILLS:-$HOME/code/skillex/all-skills}"
git revert --no-commit -X theirs f5ce68d 26fddff
(cd artifacts/scripts && python3 -m py_compile publish.py video.py bus.py)
# later client fixes the revert may have dropped: re-apply each one that is still wanted (git cherry-pick --no-commit -X theirs <sha>
# is wrong here, it would re-take the story's own text; copy the fix's hunks by hand from `git show <sha> -- artifacts/scripts`)
git log --oneline 26fddff..HEAD -- artifacts/scripts | grep -v '^f5ce68d'   # f5ce68d is reverted above
git commit -m "artifacts: roll back the story 5.5 lock (legacy storage-write path)"
```

Then bump the `~/code/skillex` pointer. This repo needs no code revert: the lock lives in the MinIO policy and the Cloudflare tokens,
and `git revert eb18acf` conflicts (it also deletes this directory). Only remove the marker: `git rm ops/live/artifact-lock-cutover.json`.
The reader-side commits (holocene and its 33GOD pointer, waybill `audit_sources.py`, `~/docker` policy README and agent-pad) are
reverted per repo with plain `git revert`; they only widen what readers list and were not rehearsed (they touch no writer).

## 7. Verify the rollback

`python3 ops/live/artifact-scoped-credentials-proof.py` (and `--ssh mac`) must pass, and a `mc cp` with `delo` into a throwaway
`projects/` key must succeed again (remove it with `mc rm`).
