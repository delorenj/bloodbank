# Apicurio Registry (runtime schema registry)

Apicurio is the **runtime** schema registry for 33GOD. Producers and
consumers fetch schemas from Apicurio at publish/consume time; Apicurio
answers "what is the current shape of `artifact.created.v1`?" for any
service.

Apicurio is **not** the authoring surface. Bloodbank's `schemas/` tree is
its canonical schema source of truth; external domains own their schemas and
inventories in their respective repositories. Holyfields holds a transitional
copy for downstream consumers, not the canonical Bloodbank schema tree.

Synchronizing schemas into Apicurio is a separate runtime registry pipeline,
tracked by HOLYF-2. EventCatalog generation and publication do not implement
or prove that registry synchronization.

This directory currently holds only this README. The registry service
itself is defined in `../docker-compose.yml` (service `apicurio-registry`,
port `8080`). Runtime-specific artifacts (sync scripts, seed payloads,
export snapshots) will be added here by later tickets without changing
the compose root.

For the pub/sub wiring that consumes Apicurio, see
`../components/pubsub.yaml` and the NATS topology notes in `../nats/README.md`.
