# Bundle Transform

A stateful **Service** in the BYOX PR-bundle chain
([spec](../dev-planning/byox-pr-bundle-chain/spec.md) §6.3).

```
bundle-raw --JSONListDeserializer + extract_ts--> join_lookup(QuixConfigurationService)
  -> {**row, "row_ts": timestamp} ---------------------------------> bundle-rows
  -> hopping 10s/3s grace 2s "bundle-final"   .final("partition")  -> bundle-windows
  -> hopping 10s/3s grace 2s "bundle-current" .current("partition") -> bundle-updates
```

- `JSONListDeserializer` overrides `split_values`; parsing stays in QS's `JSONDeserializer`.
- The lookup uses `fallback="default"` and per-field `default=None`; an empty config topic
  (L2) gives `threshold`/`unit` = `null`.
- `on_late` logs `LATE store=… key=… reading_id=… ts=… window=[…) late_by=…` and returns
  `False`. Grep evidence only; the verdict does not read it.
- No `state_dir`: QS resolves `Quix__Deployment__State__Path`. The startup block prints both;
  they must match on L3.

Variables are described in `app.yaml`.
