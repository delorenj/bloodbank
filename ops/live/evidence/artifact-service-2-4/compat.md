# Story 2.4 caller compatibility (via-service receipts)

Each caller runs its real parse path (whole entry point, or the block extracted from the current file) with HOME=<scratch> and the `receipt_fixture.py` stand-in. `ok` = URL reported and success for published/duplicate/superseded/pending; failure path taken, no URL accepted, for failed/rejected. Every row also holds the scratch spool at 1 command for pending and 0 for the rest.

| caller | file | parse path | published | duplicate | superseded | pending | failed | rejected |
|---|---|---|---|---|---|---|---|---|
| atlas.py | `33god-platform/scripts/atlas.py cmd_hubs` | last stdout line startswith https:// + exit code | ok | ok | ok | ok | ok | ok |
| atlas-drift.sh | `33god-platform/scripts/atlas-drift.sh` | tail -1 + case https://* | ok | ok | ok | ok | ok | ok |
| factory-forge.sh | `33god-platform/scripts/factory-forge.sh` | tail -1 + case https://* | ok | ok | ok | ok | ok | ok |
| waybill | `33god-platform/waybill/waybill/publish.py publish()` | JSON receipt ok is True + entry_url | ok | ok | ok | ok | ok | ok |
| asks.py | `skillex/all-skills/asks-ledger/scripts/asks.py cmd_publish` | exit code + last stdout line | ok | ok | ok | ok | ok | ok |
| holocene reviews.ts | `holocene/apps/api/src/reviews.ts defaultPublisher` | JSON.parse(lines before last), ok, entry_url === last line | ok | ok | ok | ok | ok | ok |
| tolt build.mjs | `tolt/tools/owner-desk/build.mjs` | execFileSync exit code only | ok | ok | ok | ok | ok | ok |
| GIB match_two_device | `green-in-between/native/tools/qa/match_two_device.py default_publish` | last line startswith PUBLISH_URL + exit code | ok | ok | ok | ok | ok | ok |
| GIB android_novice | `green-in-between/native/tools/qa/android_novice.py real_publish` | last line startswith URL + exit code | ok | ok | ok | ok | ok | ok |
| starship install.sh | `~/.config/zshyzsh/starship/install.sh --publish` | set -e exit code only (share) | ok | ok | ok | ok | ok | ok |

Result: all rows ok
