# BB-73 execution evidence

Candidate base: `31e747782efe32d81c45c056f39e8a0ce8c8c4a6`, branch `feat/bb-73-eventcatalog`. All generated files stay ignored under `compose/eventcatalog/site`; no live service was started and no board or external repo was written.

Input: `/home/delorenj/code/green-in-between` at `18a13664e0f5bd945e5cc23988f6abe1ad428d72`; inventory SHA-256 `5b5f7bd400b45c109fa05393da4ca4e8e0974ab0360e5e1cf2e902579cd49ca4`. GIB schema paths were clean at inspection; unrelated GIB files were dirty and preserved. Generated source/actual rendered revision `sha256:2803dc416650b48b32520f31c92fb556885e93c65b25c3b022b705f4d8471955`, at `compose/eventcatalog/site/bloodbank-catalog.json` and `compose/eventcatalog/site/dist/bloodbank-catalog.json`. Revision refers to precommit Bloodbank HEAD plus exact input and generator hashes. Generation after a new commit changes its provenance revision; regenerate and rebuild on the delivery host.

Observed coverage from actual inputs: 238 Bloodbank schema types and 32 GIB pairs (23 event, 9 command), 25 GIB schemarefs. Counts are not acceptance constants. Build validated all 270 rendered pages and their schema files and dependencies against source inputs.

Checks:
- `mise run eventcatalog:test`: exit 0, 10 tests, including repeat bytes, actual source and rendered page/schema/revision tamper, missing inputs, dirty input hash, and unversioned commands.
- `mise run eventcatalog:generate` twice, then `mise run eventcatalog:build`: exit 0. `@eventcatalog/core@2.11.1` generated 1217 pages; rendered checker verified 270 message pages, all declared refs and every copied dependency.
- Isolated nginx:alpine container mounted the actual `dist` read-only and bound an ephemeral loopback port; all 1371 HTTP GETs (270 message pages, each reference checked, and all copied schema targets/dependencies with byte hashes) returned and matched. Container stopped afterward. This was not the live `bloodbank-eventcatalog`.
- `docker compose -f compose/docker-compose.yml config --quiet`: exit 0.
- `mise run smoketest:schemas`: exit 1, baseline unrelated failure: `services/artifact-sidecar/test_sidecar.py::RendererTests.test_interpreter_without_nats_fails_loudly` returned 0 instead of nonzero; 476 tests ran. No repair outside scope.

## Review fixes

The review candidate now requires the actual rendered Download schema anchor to point to the expected target, resolves the Git common directory independently of cwd, and corrects the Apicurio ownership note. `python3 -m unittest -v test_catalog.CatalogTests.test_rendered_tamper_is_rejected test_catalog.CatalogTests.test_rendered_download_href_cli_on_private_build test_catalog.CatalogTests.test_default_external_path_in_normal_checkout_from_other_cwd` from `compose/eventcatalog`: exit 0, three tests. The CLI regression copied the existing real build privately, refreshed its manifest to match current generated inputs, confirmed an untampered pass, then rejected changed/removed href and missing anchor. The fresh-checkout regression used temporary initialized repositories and a different cwd without `GIB_REPO`. As requested, no wider gate, new build, live change, or push was performed; the parent will re-review and rebuild.

Remaining: independent source/quality review, landing and operator rollout; confirm served revision and current GIB inventory after rollout. HOLYF-2 owner notification is the parent's task. The current npm dependency release emits deprecation and peer-resolution warnings; assess updates separately.
