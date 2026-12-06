# Native frontend compile-time contract

`qlix dsl compile examples/native-contract.yaml --check` validates the DSL and
checks selected parts of the generated native payload. The same compiler runs
inside offline `app check`. The validation does not normalize or change the
payload, and successful `--check` remains silent.

## Checked today

| Scope | Basis |
| --- | --- |
| Sheet and covered chart `qInfo.qId` and `qInfo.qType` | [Qlik Sense May 2026 NxInfo](https://help.qlik.com/en-US/sense-developer/May2026/Subsystems/NetSDKAPIref/Content/Qlik.Engine.NxInfo.htm). QIX can generate a missing ID; qlix instead requires the deterministic managed ID. |
| KPI and native straight-table hypercube containers, sort order integers, suppression flags, and fetch-window integer fields | [HyperCubeDef](https://help.qlik.com/en-US/sense-developer/May2026/Subsystems/EngineJSONAPI/Content/models-hypercubedef.htm) and [NxPage](https://help.qlik.com/en-US/sense-developer/May2026/Subsystems/EngineJSONAPI/Content/models-nxpage.htm). |
| Covered cube dimension/measure entries, a string library ID or inline definition object | [NxDimension](https://help.qlik.com/en-US/sense-developer/May2026/Subsystems/EngineJSONAPI/Content/models-nxdimension.htm) and [NxMeasure](https://help.qlik.com/en-US/sense-developer/May2026/Subsystems/EngineJSONAPI/Content/models-nxmeasure.htm). |
| `kpi` and `sn-table` renderer identifiers; exactly one measure and no dimensions for the qlix KPI | qlix compiler invariants, not general Qlik renderer constraints. |

Unknown properties are not checked. This is not a full native renderer schema
or a statement of compatibility with every Qlik version. It does not validate
all inline definitions, expression syntax, referenced live fields, or data.
Other chart types do not receive a native hypercube check in this slice.

## Paired QVS and frontend rehearsal

The [pilot Qlikfile](../examples/native-contract.Qlikfile.toml) pairs the
[frontend YAML](../examples/native-contract.yaml) with the synthetic
[inline QVS](../examples/synthetic-smoke.qvs). Run the data-free checks first:

```sh
qlix app check examples/native-contract.Qlikfile.toml
qlix script lineage examples/synthetic-smoke.qvs
```

The offline QVS check catches supported structural issues, such as a missing or
cyclic literal local include or an unclosed delimiter. It reports unresolved
references separately. It does not evaluate dynamic expansion, prove script
syntax or validate source data. A successful offline report still marks Engine
syntax and rendering `not_verified`.

For **syntax**, use Qlik itself on an authorized connection:

```sh
qlix script check examples/synthetic-smoke.qvs --connection NAME
```

This invokes `CheckScriptSyntax` in a transient app. It does not reload, save,
validate data sources, or establish which fields a reload produces. Record the
returned script digest with the review so the syntax result identifies the
script that was checked.

On 2026-12-06 the disposable-app proxy returned no diagnostics for the valid
fixture and two for [Qlik's documented invalid example](https://help.qlik.com/en-US/sense-developer/May2025/Subsystems/EngineAPI/Content/Sense_EngineAPI/CreatingAppLoadingData/EditDataLoadScript/check-script-syntax.htm)
(`oad …`, exit 1). The same Engine reported no diagnostics for `LOAD FROM ;`
and `LET vQlixSyntaxProbe = (1 + );`. Transient `GetScript` readback confirmed
the latter input reached the Engine unchanged. Treat a clean syntax result as
**no diagnostics reported**, not as a guarantee that the script will reload.
No persistent app was opened or changed during the syntax check.

For **reload and readback**, use a separately authorized disposable app and the
existing guarded phases. Confirm the loaded fields `SmokeStep` and `SmokeValue`.
Compare only owned frontend properties against Engine readback and record the
Qlik version and any known normalization. For **rendering**, compile the
[UI suite](../examples/native-contract-ui.yaml) and run it using a trusted,
authenticated driver:

```sh
qlix dsl ui-manifest examples/native-contract.yaml examples/native-contract-ui.yaml \
  --base-url "$PROXY" --app "$APP_UUID" --output "$WORK/ui.json"
qlix dsl ui-run "$WORK/ui.json" --driver "$DRIVER" --output "$WORK/report.json"
```

The suite expects a KPI of **3** and the straight table's **Step** and
**Synthetic total** headers with rows **(1,1)**, **(2,1)** and **(3,1)**. It does
not click, change selections, or reload the Engine. Record offline checks,
Engine syntax, reload/readback and rendering as separate results.

### Live result, 2026-12-06

On a newly authorized disposable app (`6d5ca839-…`), PEM script save,
receipt-bound first reload, and frontend apply each returned `verified`.
The Engine reported `SmokeStep` and `SmokeValue`. Five reviewed frontend
creations (two masters, one sheet and two charts) read back successfully;
a fresh plan reported five no-ops.

The packaged runner passed all assertions and cleanup through a trusted local
Playwright driver attached to the dedicated authenticated browser tab at a
1024 × 700 CSS viewport. An intentionally wrong header (`Steps`) failed at
`table_header_1` with cleanup still passing. The before/after browser plans were
byte-identical. An earlier run exposed a real difference: Qlik's straight-table
header accessible name contains instructions that are not in its printed label.
The runner now matches exact visible header text and refuses duplicates.

This verifies this fixture on one deployment, not all renderer options, chart
types, or Qlik versions. The app was not published or deleted. No existing app
was changed.
