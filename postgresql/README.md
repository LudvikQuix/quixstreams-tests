# PostgreSQL (Bundle PostgreSQL)

Target of the Bundle Sink in the BYOX PR-bundle chain
([`../dev-planning/byox-pr-bundle-chain/spec.md`](../dev-planning/byox-pr-bundle-chain/spec.md)).
Copied unchanged from `quix-samples/docker/postgres/` (`postgres:16.15` with wal2json,
`init.sh`, `state.sh`).

In-cluster the server is reached as `postgresql:80` (the deployment maps port 80 onto
5432); locally (L2, `tools/bundle_local/compose.yaml`) as `postgresql:5432` with
`/app/state` on tmpfs.

Variables are described in `app.yaml`. The workspace secret `postgres_password` must exist
before the first start.
