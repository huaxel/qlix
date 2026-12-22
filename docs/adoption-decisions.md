# Adopting an app qlix did not create

**Status: implemented; read-only whole-app adoption verified, never wrote to the app.**
Identity pinning, library references, unmanaged declarations, and conservative
object scaffolding are implemented and covered by tests. The latest App A
scaffold declares 201 objects across 42 sheets; read-only adoption matches all
652 entities (including 409 nested listboxes) and replans as a no-op. No apply ran. Extension pass-through stays
a non-goal. The `listbox` object type is separately supported (see
[what is not blocked](#what-is-not-blocked)).

The evidencing case is a live production app, called **App A** here, captured read-only with 0.5.1:
42 sheets, 1 044 objects, 203 master items, 243 model fields.

## Original blockers discovered before implementation

The counts below describe the initial state, before identity pinning, library
references, listboxes and unmanaged declarations were implemented. They are
historical evidence, not the current coverage summary.

| Observation | Count | Consequence before the adoption primitives |
| --- | --- | --- |
| Bindings that point at an **existing** app library GUID (`qLibraryId`) | **833 of 1 229** (196 dimensions, 260 measures, 377 list objects) | A spec always emits its own synthetic master ID (`<app>__dim__<key>`), so every adopted object reports `differs` |
| Objects of types the compiler cannot emit | 546 (409 `listbox`, 129 `qlik-button-for-navigation`, 8 others) | `listbox` is now a supported type; the rest are extension or edge types |
| Sheets fully expressible as they stand | 2 of 42 | Adoption is per-object opt-in, so this bounds ambition rather than blocking it |

The two root causes behind those initial counts were:

1. **Identity.** Every ID is derived from the specification key
   (`<app>__sheet__<key>`, `<sheet>__obj__<key>`), so an adopted sheet or object
   could never carry the live app's ID. Object keys are logical identifiers and
   cannot be UUIDs, so no amount of YAML rewriting fixes this. A spec now pins
   identity with `id:` (see [Decision 0](#decision-0--pin-an-existing-sheet-or-object-id)).
2. **Library references.** The compiler always creates the masters it declares,
   so a reference to an existing library item was impossible (see
   [Decision A](#decision-a--reference-an-existing-library-item-by-id)).

These initial counts mixed identity, library ownership, and type support. The
current scaffold handles a verified subset; exact property and atomic-array parity
still gates every proposed declaration.

## Decision 0 — pin an existing sheet or object ID

**Implemented.** A sheet or object may declare the ID it already has:

```yaml
sheets:
  overview:
    id: 00000000-0000-4000-8000-000000000013
    objects:
      headcount:
        id: 00000000-0000-4000-8000-000000000011
```

Semantics: an omitted `id` keeps the derived ID, so existing specifications
compile byte-identically. Existing IDs can include hyphens and underscores,
including the separators in qlix-derived IDs. IDs must be 3–512 ASCII characters
and cannot begin with a hyphen or `__`. An ID collision between pinned, derived,
referenced, or unmanaged objects is refused. Pinned IDs flow through sheet cells, container
nesting, navigation targets, sheet links, and a container's default tab.

This is what makes adoption possible at all: without it, `app adopt` compares
derived IDs against live GUIDs and every object reports `missing`.

## Decision A — reference an existing library item by ID

A spec entry may name a master item that already exists in the target app:

```yaml
dimensions:
  date:
    library_id: 00000000-0000-4000-8000-000000000016
    # Declared mirror of the live definition, used for offline truth and drift:
    field: Date
    label: "Date"
```

**Implemented offline**, with the semantics in the table below; the declared
mirror is required, a drifted mirror is a conflict, and a reference never
becomes owned. A referenced item is not emitted, so no apply path can write it.

Options considered:

| Option | Behaviour | Verdict |
| --- | --- | --- |
| A1 status quo | Specs own every master; adopting an existing app means recreating its masters under synthetic IDs | Rejected: changes live object identity, and adopted charts would reference the new masters, not the ones the app uses |
| A2 reference only | `library_id` is compile-only; no expression in the spec | Rejected alone: nothing in the repository states what the referenced master computes, so audits and review inspect an opaque GUID |
| A3 reference plus declared mirror | `library_id` plus the definition qlix would have written for that item | **Recommended** |

Proposed semantics for A3:

| Phase | Behaviour |
| --- | --- |
| compile | Omit the master from `masterDimensions`/`masterMeasures`; emit `qLibraryId` = the declared ID in every referencing object. The declared mirror is not written anywhere. |
| plan | Read the live master. A mirror that differs from live is a **conflict**, not a silent pass. A `library_id` that is absent live is a conflict. |
| apply | Never create, update, or delete a referenced master — it is not in the payload at all. The live apply re-checks the mirror through the plan it recomputes, so drift refuses before any write. |
| baseline | Record referenced IDs in a separate `references` list. The list is a review record, not proof of anything on its own: the structural guarantee is that a referenced item is never emitted, so no write path can reach it. A baseline whose list disagrees with its own spec is refused. |
| audits | `dsl compile` and `field_audit` read the declared mirror; a mirror that drifts from live is caught at plan time, not silently trusted. |

Invariants this must preserve: a checkout cannot grant itself write access to a
library item (trusted policy still decides), reference and ownership stay
distinguishable in every artifact, and no path exists where qlix overwrites a
master it did not create.

Open questions for the operator:

1. Is a mirror **required** for A3, or may a spec declare only `library_id` and
   accept that the object is unaudited? (Recommendation: required.)
2. Should a declared mirror that drifts block adoption with exit `2` (drift),
   or only `plan` conflicts until an operator re-reviews? (Recommendation:
   conflict, exit `2`.)
3. Does a referenced master ever become owned, for example after qlix creates
   it in a different target? (Recommendation: never implicitly; ownership is
   only ever an explicit, reviewed baseline.)

## Decision B — declare an object you do not manage

**Implemented.** Sheets may name objects they do not manage:

Extension objects are 135 of the 546 unmappable ones, and navigation buttons sit
on nearly every sheet. They cannot be compiled (see
[the non-goal](#non-goal-extension-objects-as-opaque-json)), but their presence
must be *reviewable*, otherwise a reviewer cannot tell "129 nav buttons, already
reviewed" from "three objects appeared since the last review".

Spec shape, a sibling of `objects` that never compiles:

```yaml
sheets:
  overview:
    unmanaged:
      - id: 00000000-0000-4000-8000-000000000018
        type: qlik-button-for-navigation
        note: "Qlik Dashboard bundle nav button"
```

Implemented semantics:

| Phase | Behaviour |
| --- | --- |
| compile | Emits nothing for a declared unmanaged object: no properties, no cell, no ID in the payload. Adding keys cannot make it writable. |
| adopt | Each declared ID must exist live as a direct child of its declared sheet; a missing or differently parented object blocks adoption. Live cells of declared-unmanaged objects are preserved verbatim, in their live order, so the sheet matches without describing them. |
| plan | The live sheet may keep declared-unmanaged children and their descendants; an **undeclared** live child still conflicts (`unmanagedChildren`). Cells stay in live order so arrays do not churn. |
| apply | Unchanged: no delete path, undeclared siblings preserved. Declarations never cause a write. |

Nested children follow their parent: declaring a filter pane unmanaged also
covers its listbox children, which are not addressable cells and cannot be
declared separately. Duplicate IDs, and IDs that are both declared and
unmanaged, are refused.

Open questions that remain:

1. Should export offer to generate these entries, so an operator starts from the
   truth rather than transcribing IDs?
2. Should a `type` mismatch between declaration and live be a conflict, or only
   informational? (Today `type` is accepted for review but not enforced.)

## Non-goal: extension objects as opaque JSON

Extension objects are JSON, and qlix could copy them byte-for-byte. It should
not, for three reasons that are independent of any format question:

1. **The schema is the vendor's.** `VizlibSankeyChart` carries 108 top-level
   keys of styling; `qlik-button-for-navigation` carries 16 `props` keys plus
   bundle metadata (version `2.0.9`, `deprecated: 2020-04-30`,
   `dependencies.qlik-sense: ">=5.5.x"`). A pass-through type would validate
   nothing — no required keys, no ranges, no dangling sheet targets — so
   `dsl compile` could not tell a working object from a broken one.
2. **It collapses verification.** `apply` compares *desired* against *observed*.
   If desired is a copy of observed, drift detection, arity rules, and dangling
   reference checks all degenerate, and live changes arrive as edits to the
   repository. That is a snapshot, and `qlix app export` already produces one
   that is read-only and cannot be mistaken for intent.
3. **Deployment dependency is invisible.** Extension properties render only if
   the bundle is installed and enabled on that deployment. qlix has no QRS
   extension inventory ("administrative QRS lifecycle commands are not
   implemented"), so it cannot verify installation, and a copied blob could
   produce a dead object qlix cannot detect.

This matches the existing release scope, which already excludes "arbitrary
JSON-to-DSL conversion".

## What is not blocked

The `listbox` object type (`feat/dsl-listbox-object`) compiles a standalone
listbox as a root sheet object, bound to one declared dimension, with search and
per-dimension display options. It is independent of the decisions above: it
unlocks authoring new listboxes immediately and takes effect for adoption once
Decision A exists.

## Live evidence (read-only)

The production sheet **`shtAaa` "Sheet One"** from App A was adopted with
its note tile (`txtAaa`) declared and its four other objects declared unmanaged:

- `qlix app adopt` → `adoptable`: sheet `matches`, object `matches`, baseline
  written to a private artifact.
- `qlix app plan --baseline` → `no_changes_observed`: script `noop`, frontend
  `noop`, zero creates, updates, or conflicts.
- Before declared-unmanaged support, the same sheet reported `differs`, then
  `conflict` on "children not declared by desired spec" — the two blockers this
  decision removes.

A second read-only adoption targeted the pivot `pvtAaa` on the same sheet, with
one inline dimension, two referenced library dimensions, an inline measure and
four declared-unmanaged siblings. Live result:

| Entity | Status |
| --- | --- |
| sheet `shtAaa` | `matches` |
| pivot `pvtAaa` | `matches` after declaring the sort criterion; plan `no_changes_observed` |

That is the end-to-end check for pinned IDs, library references and mirrors,
inline members, unmanaged cells, and `cId`-neutral comparison together on a
complex object. No apply ran: this establishes that identity, references, and
preservation line up on a real app; it does not establish a write.

## Measured parity: one live pivot

The Sheet One pivot `pvtAaa` (three dimensions — one inline, two library
references — and one inline measure) was compiled from a spec and compared with
the live object. The comparison drove five emitter fixes:

| Fix | Was | Qlik's own object |
| --- | --- | --- |
| `qInterColumnSortOrder` | dimensions + 1 | dimension positions only |
| Pivot page size | `100 × col_count` | `50 × 50` |
| Default sort criterion | numeric **and** ascii | numeric + load order |
| `othersLabel` | always emitted as "Autres" | only where an author set one |
| Pivot measure sort | measure ignored in criteria | first dimension sorts by an expression |

Two capabilities were needed at the spec level and added: **inline dimensions
and measures** (`inline: true`), because a live object's non-library members
carry no `qLibraryId` at all, and **measure-less tables**, because Qlik renders a
dimension-only table.

After those fixes, `cId` aside, the pivot differs in **one leaf**:

```
qDimensions[0].qDef.qSortCriterias[0].qExpression.qv
  qlix: the measure's declared expression
  live: "Sum(Amount)"
```

Qlik stores the sort criterion's expression as its own literal, and this app's
object still carries an older, simpler expression there. Admitting a declared
sort expression (or editing the live one) closes it; nothing else in the object
differs. That leaf is now **closed** by declaring it: `pivot_sort_criterion` writes one
dimension's criterion verbatim, expression string included. Nothing evaluates or
simplifies the expression, and the guards on `sort_by_first_measure` are
untouched — the declaration says "this is what the live object stores", which is
exactly what adoption needs and exactly what an authored object would not want.

With it, the live pivot reports **`matches`** and its plan is
**`no_changes_observed`**.

### The `cId` policy

`cId` is a client cell ID the Engine assigns per object; qlix always generated
its own deterministic value, so an adopted object could never match. It is
excluded from comparison (`matches_declared`, `_changes`, `_owned_differences`,
the adoption report, and the final apply verification) and **preserved on
merge**: a no-op plan stays a no-op, a real update keeps the Engine's value, and
a created object still gets qlix's deterministic one.

The apply path needed its own fix for both features: final verification
recompiles the specification, so it now expects the preserved cells and the
declared-unmanaged children rather than the bare compiled target. A regression
test applies a specification that carries an unmanaged live object and a foreign
`cId`, and asserts both survive.

## Third live object: a filter pane and its listbox

The `listbox` type and the filter pane were the one pair never compared with a
real object. The Sheet One filter `fltAa` (one inline `StaffId` dimension, one child
listbox `listbox-1`) showed four differences, all mechanical:

| Difference | Was | Qlik's own object |
| --- | --- | --- |
| filter `version` | fixed `1.39.8` | the app's renderer version, e.g. `0.19.2` |
| `qChildListDef` | `{"qData": {"title": "/title"}}` | `{"qData": {}}` |
| child listbox ID | derived from the parent | an app-assigned ID |
| child `qInitialDataFetch` | `100 × 1` | `[]` (the client fetches) |

The first and third are now declarable (`renderer_version`, `listbox_ids`); the
other two follow Qlik's own shape. A fifth obstacle was not a property at all:
the sheet's derived `bounds` differed from the live value in the sixteenth
digit (`4.3478260869565215` vs `4.347826086956522`), because Qlik and qlix
compute `100 / 23` by different routes. Comparison now tolerates float
round-trip noise (relative `1e-12`) and still compares integers exactly, so a
real layout change is unaffected.

Result: filter `fltAa`, its child listbox and the sheet all report `matches`,
and the plan is `no_changes_observed`.

## Fourth live object: a dimension-only table

The Sheet One table `tblA` (two inline dimensions, no measure) needed three more
"stop inventing a default" fixes, plus one spec relaxation:

| Difference | Was | Qlik's own object |
| --- | --- | --- |
| `filter` | emitted as `null` | absent |
| `totals.label` | `"Total"` | the client's locale label (`"Totaux"`) |
| `qInitialDataFetch` | `100 × col_count` | `[]` |
| inline dimension `label` | required non-empty | `[""]`, meaning "use the field name" |

An **inline** dimension may now carry an empty label; an owning master still
requires one, because it becomes the master item's title. Live result: table
`tblA` and the sheet both `matches`, plan `no_changes_observed`.

## One production sheet, fully managed

Combining the four single-object trials into one specification for the same live
sheet produced the first complete result: **every manageable entity matches**.

| Entity | Kind | Status |
| --- | --- | --- |
| `shtAaa` | sheet | `matches` |
| `fltAa` | filter pane | `matches` |
| `listbox-1` | its child listbox | `matches` |
| `pvtAaa` | pivot (inline + 2 referenced dimensions, declared criterion) | `matches` |
| `tblA` | dimension-only table | `matches` |
| `txtAaa` | text tile | `matches` |
| `pvtB` | pivot (4 dimensions, declared criteria, custom format) | `matches` |

The baseline records the two referenced masters (`mstrAaa`, `master-2`) under
`references`, and the plan is `no_changes_observed`. No write ran.

### The last object, and what it forced

That pivot's four dimensions carry sort criteria Qlik **copied from the master
items** they reference: two are `{qExpression: {}, qSortByLoadOrder: 1}` and two
are `{qExpression: {}, qSortByAscii: 1, qSortByLoadOrder: 1, qSortByNumeric: 1}`.
The same referenced master yields different criteria in a different pivot, so
this is per-object state, not something qlix can derive. Three capabilities were
missing and are now added:

| Capability | Why the live object needed it |
| --- | --- |
| `pivot_sort_criterion` `mode:` (`auto`, `numeric`, `ascii`, `frequency`, `load_order`) | No DSL sort mode states "numeric **and** ascii together", which is what Qlik copies |
| inline measure with an empty `label`, emitted only when set | Qlik's measure carries no `qLabel` |
| `number_format:` declared verbatim | The live measure used `#.##0,00` with `.` thousands; qlix presets use a space |

With those, **all five objects on the sheet are managed**, the specification
declares nothing unmanaged, and the plan is still `no_changes_observed`.

## Automated declaration (`--declare`)

Hand-promoting 605 cells is not a plan, so `app scaffold-sheet --declare` proposes declarations for supported objects only
when their compiled properties reproduce the export. For adoption safety, object
arrays must match exactly at each member dictionary: an unmodeled live-only member
key could otherwise be lost if a later structural edit replaces the array.
Everything else is demoted to `unmanaged` with a reason.

On App A the current converter yields **201 declared objects / 610 frontend
entities** (including 409 nested filter-child listboxes) out of 605 top-level
cells; 44 native action buttons have supported `setVariable` actions. Read-only
adoption and planning succeed:

| Check | Result |
| --- | --- |
| `app scaffold-sheet --declare --all` | 201 objects / 610 frontend entities declared, 404 top-level cells unmanaged |
| `app adopt` | `adoptable` — **652/652 entities `matches`** (42 sheets plus 610 frontend entities) |
| `app plan --baseline` | `no_changes_observed`; script `noop`, frontend `noop`, reload `unverified` |

What stays unmanaged, and why, in the current export:

| Reason | Count |
| --- | --- |
| Unsupported extensions and edge types (navigation bundle, Vizlib/SenseNova, containers, variable input, auto-chart, map, waterfall, combo, etc.) | 172 |
| Two legacy action buttons without literal labels | 2 |
| Bar charts refused by conservative shape checks (label settings, dimension count, title expression) | 28 |
| Text tiles without markdown | 22 |
| KPI without exactly one measure | 8 |
| Object-property or atomic-array mismatch (including 12 auto-chart KPIs and charts not yet at exact parity) | 170 |
| Pivot with more than one measure | 1 |
| Expression sort criterion without a value | 1 |

The scaffold verifies every compiled nested child listbox against the export
before retaining its filter pane. It now reproduces all 409 filter-child
listboxes, including the per-child sort criterion, detail flags, and Qlik's
standard list-object defaults; this moved all 77 previously demoted filter panes
into the declared subset. Unsupported bar shapes and other mismatches are still
refused locally, rather than invalidating unrelated objects. Table sort keys can
override a dimension's sort mode, including `load_order`; that mode is now
representable, but the affected table still differs on other properties, and a
second table's custom `qSortByExpression` criterion is not yet represented.

Twelve `kpi` objects are stored in `auto-chart` sheet cells. The DSL now has a
narrow `cell_type: auto-chart` override for KPIs whose resolved `visualization`
is `kpi`, so the stored cell value itself can be preserved. Those 12 still remain
unmanaged because their object properties do not yet reproduce; the current
mismatch count includes them. The unsupported-type row separately includes nine
objects whose Engine object type itself is `auto-chart`.

Five facts the converter forced into the open:

1. **Cell `bounds` are not derivable on every sheet.** A responsive sheet with its
   own height, or one on the large grid resolution, projects `rowspan: 1` to 6.55%
   where `100 / rows` says 3.03%. The specification still owns
   `col`/`row`/`colspan`/`rowspan`; only the projection is taken from live, and only
   on such sheets, so a plain 24×23 sheet still catches `bounds` drift. A baseline
   therefore records `layoutOptions`/`gridResolution`/`height`, because it is
   re-validated against itself later.
2. **A filter child's title is independent of its dimension's field labels.** One
   Qlik-built listbox stores `title: "Active staff"` while its `qFieldLabels` keep
   `=StaffId & '-' & Name`. The DSL conflated the two, so `listbox_options` now accepts
   a literal `title` or a `title_expression`, and the dimension keeps the field
   label. An earlier note here claimed the export's view of a child differed from
   the live object; that was wrong — a direct comparison of the two shows identical
   properties — and the real cause was this conflation.
3. **A child's title can be an expression** (`$(t.Month)`), which the label
   fallback used to mangle into text.
4. **Filter children carry substantial Engine state even when visually simple.**
   The 409 listboxes share Qlik defaults such as `qOtherTotalSpec`, `qExpressions`,
   `qNumberPresentations`, and `qActiveField`, plus an explicit combined numeric,
   ASCII, and load-order sort. The converter now captures per-child sort and detail
   state and emits the common defaults instead of treating them as live-only drift.
5. **Cube measures also carry saved defaults beyond their expression.** The compiler
   emits the observed `qMiniChartDef`, `qTrendLines`, and `qDef` defaults for
   accumulation, active expression, expressions, and tags; KPIs also receive the
   observed measure-axis and conditional-coloring defaults. Table mini-chart defaults
   differ from other cube types. This improves mismatch diagnostics but did not
   increase App A coverage: the remaining KPI candidates still differ on properties
   such as `qNumFormat`, `quarantine`, or attribute expressions. These defaults
   were verified in the App A capture; cube types absent from that capture have not
   been independently checked against an Engine readback. The KPI `quarantine`
   member is not a simple mirror of `qDef.qNumFormat` in the capture (96 present,
   none equal), so it is deliberately not synthesized from the declared format.

For tables, the scaffold also captures valid live pixel widths using per-column
DSL settings and maps `qInterColumnSortOrder` into ordered `sort_keys`. The sort
priority schema now supports up to 100 columns; this app needed prefixes as long
as 20. Table sort keys can override per-dimension modes, including `load_order`.
The converter also preserves explicit single-mode numeric, ASCII, and frequency
sorts, plus load-order direction; malformed permutations and sort directions are
refused before comparison. Mixed criteria that have no DSL form and custom
expression criteria remain unsupported, and exact array-member checks still gate
every declaration. The App A tables noted above continue to fail on other
properties, so this extraction fix does not change current coverage.

Three more invented defaults blocked most remaining objects, and removing them
took the declared count from 96 to 164:

| Default qlix emitted | Qlik's own object |
| --- | --- |
| filter `version: "1.39.8"` | absent unless the app has one |
| table `script: ""` | absent |
| `othersLabel: "Autres"` on table dimensions | present only where an author set it |

## Independent review

The original adoption implementation was reviewed read-only by a second model
before its first commit. Two blockers were confirmed in the code and fixed, not
argued away:

1. **Apply could never verify a specification that used `unmanaged`.** Final
   verification recompiles the spec, so a sheet with preserved cells and live
   children failed with "Final target properties differ" *after* Engine
   mutations. Verification now expects the preserved cells and the
   declared-unmanaged descendants. Covered by a regression test that applies a
   spec with an unmanaged object and a foreign `cId` and asserts both survive.
2. **The `cId` policy was inconsistent**: the plan ignored it, verification
   enforced it, and a merge would have rewritten the Engine's value invisibly.
   Comparison now ignores it everywhere and a merge keeps the live value.

Review findings also closed: a reference mirror no longer invents a
description or tags (a foreign master has its author's, not qlix's defaults); a
plan without a library inventory says so in `limitations`; a descending default
sort keeps its text tie-breaker; `othersLabel` follows one rule across object
types; `show_details` is refused where it is not emitted; a declared pivot
criterion cannot be mixed with a measure sort; inline members may not carry
master-only fields; adoption requires exact array-member properties; renderer
versions are omitted unless declared; a broker adoption reply must state its
`unmanaged` outcome; and `app scaffold-sheet` refuses a non-regular export file.

One finding was accepted as documented rather than changed: a nested child of a
declared-unmanaged object is implied. That is the point — a filter pane's
listbox is not addressable — but it does mean a *new* child under an unmanaged
parent is not reviewed. The scaffold's `type` field is likewise recorded, not
enforced.

## Historical landing rehearsal against the released 0.5.2

Before the later scaffold-conversion work, the initial adoption change set was
replayed onto `v0.5.2` (`2bd28e5`) in a throwaway checkout. This was not a rehearsal
of the current uncommitted changes:

| Result | Detail |
| --- | --- |
| Code conflicts | none — `cli.py`, `app_adopt.py`, the three DSL modules and both test files applied cleanly |
| Only conflict | `BACKLOG.md`, where both sides add a section; resolved by keeping the 0.5.2 release notes and the unreleased entries |
| Suite on the release | **723 passed**, 6 subtests (669 from 0.5.2 plus 54 here) |
| Checks | `ruff check`, `ruff format --check`, `mypy src` (57 files), 65 node tests, `uv build`, `scripts/check-wheel-skill.sh` all pass |

That rehearsal covered only the initial adoption change set; later converter and
parity work must be checked independently before landing. The released `qlix
inventory` command reads app structure like `app scaffold-sheet` does, but they
answer different questions — inventory reports masters/variables for a human,
while the scaffold writes sheet YAML for adoption.

## Decision C — the Engine's saved form is not part of the claim

Adoption compares a declaration with the object the Engine saved. Those are not the
same text: the Engine recomputes some properties from the object's geometry, adds
per-member defaults, drops presentation values it considers unset, and drops the inline
mirror that a library master already supplies. Requiring both texts to be equal made an
app that qlix itself deployed unadoptable once the app was re-saved: on
a second production app on 2026-12-21,
read-only adoption reported 85 of 333 declared entities as `differs`, carrying 465 leaf
differences of which 455 were Engine-owned and none behavioural — so `app adopt` could
never write a baseline and the frontend layer could not be applied at all.

Three rules, each measured on that app:

| Rule | Properties | Claim |
| --- | --- | --- |
| Recomputed from geometry | `qInitialDataFetch`, `qInterColumnSortOrder` | none: not compared in either direction |
| Engine default, or added per member, **inside `qHyperCubeDef` or `qListObjectDef`** | `qOtherLabel`, `qTotalLabel`, `othersLabel`, `qSortByAscii`, `autoSort`, `numFormatFromTemplate`, `quarantine`; inside `qMiniChartDef`: `qNullSuppression`, `qSuppressOther` | presence is free; a value stored on both sides must still agree, so a different one fails |
| Library mirror | `qOtherTotalSpec`, `measureAxis`, `conditionalColoring`, `isCustomFormatted`, `qNumFormat`, `showTitles`, `showDetails`, `subtitle`, `footnote`, `disableNavMenu` | presence is free where the object declares `qLibraryId`, or a `qListObjectDef.qLibraryId`; the master stays owned and is compared in full as its own target |

Everything else still requires exact dictionary keys inside arrays, so a declaration
that adds, drops or reorders an owned property keeps the previous `differs`. The same
names outside their Engine-owned home stay claims: `qNullSuppression` and
`qSuppressOther` on a chart object or a counted dimension are author settings, and
`showTitles` on an object with no library mirror is a claim.

After the change the same app reads 330 matches, 2 missing and 1 differs, and the three
outstanding differences are the ones the declaration actually asks for: a new measure, a
new pivot, and one sheet whose cells were rearranged.

The classes were then audited by mutation rather than by reading: every declared leaf of
that app was changed and re-compared, 27 597 probes in all. The first run found a real
over-reach — a name-only rule made `color.formatting.numFormatFromTemplate` uncomparable
on 77 objects, because it shares a name with the measure default the Engine adds inside a
cube — so the per-member defaults are now scoped to `qHyperCubeDef` and `qListObjectDef`.
On the re-run, a changed value is caught everywhere the Engine stored a value; the only
value changes tolerated are under pagination, column ordering and the mini-chart
definition, and the 50 remaining tolerances are properties the Engine stored nothing for,
where there is by definition nothing to compare against.

## Still open after this slice

- **404 top-level cells remain unmanaged** in the current export. They include
  unsupported types, cells the schema cannot yet express, and objects that fail
  exact round-trip checks. Promoting more types must preserve the rule that a
  generated declaration is adoptable and safe to apply.
- **A live write rehearsal** on a disposable app, not this production app. All
  observed app checks so far are read-only adopt/plan operations.
- **Array merge/write behavior still needs a live rehearsal.** Adoption and
  scaffold generation require exact dictionary keys within arrays, apart from the
  Engine-owned properties of [Decision C](#decision-c--the-engines-saved-form-is-not-part-of-the-claim).
  At apply time,
  the planner recursively merges arrays when every member has a
  unique stable identity (`qLibraryId`, object ID, action identity, field list, or
  measure expression) and the live members still match the baseline in order.
  Members are paired by identity, so adding, removing or reordering columns keeps
  the settings of those that remain; an inline measure whose formula changes in an
  otherwise equal-length list keeps its slot's settings. A list whose members have no
  identity, such as sort criteria, is left as stored until its own declaration changes.
  This preserves Engine-added member keys during ordinary edits. The prior
  declared members and the observed baseline values are tracked separately: a
  newly claimed member field that already differs from the desired value
  conflicts, and removing a previously declared field retires it only if its
  observed value has not drifted. A new or substituted field or master, and unidentified
  arrays remain atomic replacements. Verify these semantics against a disposable
  Engine before relying on them for writes.
- **Landing the current working-tree changes**: the historical 0.5.2 rehearsal
  predates them; no current branch-level rebase rehearsal, commit, push, or merge
  is implied by that result.

## Evidence

Capture and hashes are kept privately, outside this repository. Counts above derive from the
private export (`.private/frontend.json`): 1 229 hypercube/list-object bindings,
of which 833 resolve to an entry in the app's master library; object types
enumerated per sheet.

Reproduce the binding counts from that export:

```sh
python3 - <<'PY'
import json, collections
d = json.load(open(".private/frontend.json"))
masters = set(d["library"]["masters"])
seen = collections.Counter()
def walk(node):
    p = node["properties"]
    cube = p.get("qHyperCubeDef") or {}
    for key in ("qDimensions", "qMeasures"):
        for entry in cube.get(key) or []:
            ref = entry.get("qLibraryId") or ""
            seen["library" if ref in masters else "inline"] += 1
    ref = (p.get("qListObjectDef") or {}).get("qLibraryId") or ""
    if p.get("qListObjectDef"):
        seen["library" if ref in masters else "inline"] += 1
    for key in ("visualizations", "children"):
        for child in node.get(key) or []:
            walk(child)
for sheet in d["snapshot"]["sheets"]:
    walk(sheet)
print(seen)
PY
```
