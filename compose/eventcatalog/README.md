# EventCatalog discovery

Bloodbank generates EventCatalog resources from `schemas/` and the external
inventory declarations in `inventories.json`. External owners retain their
contracts: GIB owns `server/schemas/gib/catalog.json` and its referenced files.
The generator does not register schemas in Apicurio or activate producers.
Holyfields is not this catalog's generator.

## Prerequisites and generation

- Python 3, Git, mise, Node.js and npm (tested with Node 26/npm 11).
- Checkout `green-in-between` with `server/schemas/gib/catalog.json` and all
  referenced schemas. Default resolution is `../../green-in-between` from the
  primary Bloodbank checkout; set `GIB_REPO=/absolute/path` for another location.
  The checkout is read only. Other owner inventories are declared in
  `inventories.json` using the same shape; `schema_base` sets the base of each
  row's `schema` path.
- Network access to npm for the lockfile-pinned real `@eventcatalog/core@2.11.1`
  build and Docker access for the nginx consumer.

From the Bloodbank checkout root:

```sh
export GIB_REPO=/absolute/path/to/green-in-between
mise run eventcatalog:generate
mise run eventcatalog:check
mise run eventcatalog:test
mise run eventcatalog:build
```

`generate` populates ignored `compose/eventcatalog/site/`; rerunning it with
unchanged inputs is byte-identical. It refuses unknown existing files. `check`
compares the *actual* generated resources and schema bytes with inputs, including
exact external `(kind,type)` sets, every declared schemaref and the closure of
relative JSON Schema references and JSON pointers. A missing inventory, schema,
reference, page or revision fails closed. EventCatalog requires a documentation
version, so `0.0.0` labels the generated documentation only; it is **not** a
wire revision, and a source that declares no schemaref keeps none. A schema
that describes command and reply appears once as a command, not as an invented
reply resource.

`site/bloodbank-catalog.json` records full Git HEADs, SHA-256 hashes of all
consumed schema files and inventories (including dirty working-tree bytes),
generator inputs, every actual page and schema target, and a content-addressed
revision. It is also copied into the rendered site as `/bloodbank-catalog.json`.
The revision identifies the resource manifest, not a deployed server or a claim
that the repositories are clean. Preserve this manifest alongside a published
build for the GIB PM's POOL-154 AC4 handoff.

## Build and serve

The build task runs the pinned npm dependency lock, builds real EventCatalog
static HTML, then checks every rendered message page, every declared reference,
for their download links and relative `$ref` dependencies. The output is
`compose/eventcatalog/site/dist`. A successful build is not a deployment.
After review and source landing, the operator generates and builds on the
intended host, then runs:

```sh
docker compose -f compose/docker-compose.yml up -d --no-deps eventcatalog
curl --fail http://localhost:3000/bloodbank-catalog.json
curl --fail http://localhost:3000/docs/events/gib.game.session.opened/0.0.0/
curl --fail http://localhost:3000/contracts/events/gib.game.session.opened/schemas/gib/game/session.opened.json
```

Port 3000 is only the default. Set `BLOODBANK_EVENTCATALOG_PORT` in the ignored
`compose/.env` when another service owns it. On big-chungus the catalog is
`http://localhost:3073`, because `intelliforia-local-web-1` holds 3000.

When a shared checkout has uncommitted schema edits, generate and build in a
clean worktree at `origin/main` with `GIB_REPO` on a clean checkout, then copy
`site/` (without `node_modules`) into the checkout that runs compose. The
manifest then names committed bytes only.

The configured consumer is nginx with the built directory mounted read-only;
it does not consume the uncompiled source. For the handoff, retain the served
manifest, URL, content revision and both source revisions, and verify rendered
and served content against the **current** GIB inventory. Rebuild and redeploy
when any input changes. No source commit alone proves runtime availability.
