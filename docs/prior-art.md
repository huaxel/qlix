# Prior art: Git and Qlik Sense

This page records what already exists so the project's pitch stays honest. It is a
reading of public documentation and source on 2026-12-07, not a benchmark or a
feature-by-feature audit. Anything marked unverified is unverified.

## What is not novel

Three parts of qlix are plainly not new:

- **Apps built from files.** Qlik's own [CLI `app build`](https://qlik.dev/toolkits/qlik-cli/app/app-build/)
  builds apps from a load script and native definitions for objects, measures,
  dimensions and variables, with `--no-reload` and `--no-save`.
- **Git-driven deployment.** [Gitoqlok](https://docs.gitoqlok.com/version-control/deploy-from-git)
  rebuilds an app from a chosen commit, preserves object IDs, and promotes across
  environments.
- **Object-level diffs, approval gates and QVD lineage.** [Motio](https://motio.com/platforms/qlik)
  covers governed promotion and reload/QVD lineage.

A claim that qlix is "the first BI as code for Qlik" would be false. Do not make it.

## The difference that does hold

The contrast is what Git owns, not whether Git is involved.

- Snapshot tooling records what somebody built in Qlik and replays it. The app is
  the source of truth; Git is its history.
- qlix declares what Git manages in `Qlikfile.toml`, QVS and sheet YAML. A target
  resolves through trusted policy to an endpoint, an app UUID and a capability
  set that the checkout cannot grant itself. Undeclared objects stay unmanaged,
  matching existing objects can be adopted read-only, and a reviewed plan is
  refused when the live app drifted after review.

That is closer to Terraform's ownership model than to versioning an app snapshot.
The reviewable demonstration is [the adoption pilot](../examples/BI-AS-CODE.md):
adopt one sheet, change its YAML title, leave a neighbouring unmanaged sheet
alone, then watch a stale plan be refused.

## `mdeviatov/qsapi`

[Repository](https://github.com/mdeviatov/qsapi), commit `f6be97f`, single
squashed commit dated 2021-04-27. About 1,200 lines of Python. It is the
"unattended snapshot bot" archetype, and it is useful mainly as the clearest
statement of the alternative design.

**What it does.** `qlik_explore.py` opens every app on an instance and writes the
load script, variable list, connection list, master dimensions and measures, and
each sheet with its direct children into a per-app directory tree.
`git_processing.py` then runs `git add -A`, commits `Snapshot from <timestamp>`
and pushes `master`, on a daily schedule.

**Why it is worth reading.** It independently arrives at three Engine techniques
qlix also uses:

| Technique | qsapi | qlix |
| --- | --- | --- |
| One `CreateSessionObject` carrying several list definitions to batch inventories | `lib/sense_engine_api.py:15` builds one object with `qAppObjectListDef`, `qDimensionListDef`, `qMeasureListDef` and `qVariableListDef` | Same pattern in `list_master_ids` (`src/qlix/engine/client.py`) |
| Native properties per object rather than a flattened view | `GetFullPropertyTree` per sheet and per child (`lib/sense_engine_api.py:418`) | `GetProperties` for every generic, recursively, cycle-checked and validated against the inventory (`capture_live` in `src/qlix/dsl/runtime.py`) |
| Certificate identity against the Engine WebSocket | `ssl` context over `root.pem`, `client.pem`, `client_key.pem`, plus an `X-Qlik-User` header | Same chain and header in `src/qlix/engine/certificate.py` |

qlix is ahead on the mechanics that matter: the object walk recurses past one
level of `qChildList` and tracks parents, so container grandchildren and shared
objects are not lost, and every property is reconciled against the inventory
before it is trusted.

**Where it stops.** There is no policy, no ownership baseline, no plan hash, no
drift refusal and no recovery artifact. A run deletes every non-`.git` directory
in the working tree, writes the whole snapshot again, and commits everything that
changed. Snapshots cannot record which objects were meant to be managed, so a
manual edit in Qlik and a manual edit in Git are indistinguishable afterwards.

**Two details worth keeping in mind.** Neither is needed by qlix today.

- Its variable inventory asks for `qShowReserved` and `qShowConfig`, and carries
  `qData: {"tags": "/tags"}`. qlix deliberately requests the opposite for export
  (`src/qlix/app_export.py`), because a config or reserved variable cannot be
  managed from Git. Tags are the one part of that request worth revisiting if a
  future archive mode needs to know how a variable was classified for lifecycle.
- When a title is not a valid filename it sanitizes it and writes
  `{name}_changed.txt` next to the result, recording the original. That habit
  matters for any future export that names one file per object after a Qlik
  title. qlix uses fixed artifact filenames, so it has no such collision today.

**It does not run as published.** `set_connection` passes `ssl=` and
`extra_headers=` to `websockets.connect`; `websockets` 16.1.1 exposes neither
(`additional_headers` replaced the latter, `ssl` is gone). Dependencies are
unpinned, the entry points hard-code `/opt/envs/qlik/bin/python`, and `init_env`
runs twice at import. Treat it as a 2021 design sketch, not a working reference.

## What this page does not claim

No statement here about Gitoqlok or Motio rests on running their products. Their
descriptions come from their public documentation. If either now ships
declared-ownership semantics, this page is out of date and should be corrected
rather than defended.
