# Atom contracts

An atom is a building block several repos share. Its owner is named in `~/code/33GOD/features.toml` under
`[atoms]`, and the owner's repo holds its contract here, as `<atom>.v<major>.toml`. Bloodbank owns two so far:

| Atom | Says | Contract |
| --- | --- | --- |
| `artifact.write` | how to store or remove an artifact, and what each answer means | [artifact.write.v1.toml](artifact.write.v1.toml) |
| `artifact.identity` | the two ids that name an artifact, and how to recompute them | [artifact.identity.v1.toml](artifact.identity.v1.toml) |

The schemas in `schemas/bloodbank/project/` stay the source of truth for message shapes. A contract points at them.

## Run the probes

```bash
mise run probe:atoms                                # every contract, about 40 seconds
python3 ops/live/atom-probe.py artifact.write       # one atom
python3 ops/live/atom-probe.py --show               # also print what was observed
python3 ops/live/atom-probe.py --check              # file shape and Atlas links only, publishes nothing
```

The probes use the live service, so run them on big-chungus from a checkout inside `~/code/33GOD`. They need:

- `bloodbank-artifact-service` running, and the `artifacts` skill installed
- docker, to read Candystore, and `mc` with the aliases `artifacts` and `delo`
- `jq`, and Python 3.11 or newer

Exit 0 means every expectation held. Exit 1 prints one `FAIL` line for each one that did not, with the expression
and what it answered.

Each probe publishes one or two tiny pages named `atom-probe-<atom>-<random>` in the `bloodbank` project. It then
deletes them through the service, along with their copies in the DeLoDocs vault, and fails when that cleanup fails.
The published and deleted facts stay in Candystore: history is never removed. If a run is killed, remove what it left
with `publish.py --delete NAME --project bloodbank --date YYYY-MM-DD`.

The probes cover pages on `s3.delo.sh/projects`. Shares, private artifacts and videos follow the same contract. Their
own live proofs are `ops/live/artifact-service-{share,private,r2-publish}-proof.py`.

## Write a contract

- `[atom]` needs `name`, `major`, `minor`, `owner`, `component`, `summary`, `interface` and `returns`. Raise `minor`
  for an addition. A breaking change is a new file with the next `major`.
- Each `[[probe]]` needs `name`, `run` (a command, run from the repo root, that prints one JSON observation of the live
  box) and `expect` (jq expressions that must all be `true`). The command reports and the contract judges. No fixtures.
- Link the file from the component's Atlas record, `33god-platform/components/<component>.yaml`, under `contracts:` as
  `<atom>: bloodbank/contracts/atoms/<file>`. The runner fails without that link.
- In `ops/live/test_atom_probe.py`, add a violation for every new expectation. The suite fails if one has none.
