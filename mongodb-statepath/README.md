# MongoDB (Bundle MongoDB)

Backing store for the Bundle DCM in the BYOX PR-bundle chain
([`../dev-planning/byox-pr-bundle-chain/spec.md`](../dev-planning/byox-pr-bundle-chain/spec.md)).
Copied from `quix-samples/docker/mongodb/` (`mongo:8.0.21`, `init.sh`, `state.sh`); only
the variable-group references in `init.sh` were reworded, because this rig sets plain
variables plus a `secretKey` instead of the `mongodb-connection` group.

`state.sh` reconciles ownership of the state directory and execs `mongod` through `gosu`;
its `state:` log line is the check that the data is on the mounted volume.

Variables are described in `app.yaml`. The workspace secret `mongo_password` must exist
before the first start.
