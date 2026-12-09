# Reconciling the two frontend scaffolds

This note records a historical read-only comparison between the original
`app scaffold` implementation and this branch's adoption work. This branch now
ships `app scaffold-sheet --declare`; the current command split and evidence are
summarized below. The comparison is not authorization to merge or publish either
branch.

## The two designs

| | `review/040-onboarding-followup` | this branch (`feat/dsl-listbox-object`) |
| --- | --- | --- |
| Feature | `app scaffold` / `app audit`: export → starter DSL YAML, offline | DSL primitives for adopting an app qlix did not create |
| Starting point | a saved `qlix app export` JSON | a saved export JSON |
| ID strategy | logical key → derived deterministic ID; `--existing-app` keeps qlix IDs but **requires** the `{app}__{kind}__` namespace | `id:` pins the live sheet/object ID verbatim |
| Existing master items | either a `qLibraryId` reference or a **new** DSL master synthesized from an inline definition | `library_id` references an existing item and never writes it; `inline: true` keeps a non-library definition inside the object |
| Unsupported objects | `TODO` comment in the YAML plus an `unsupported` entry in the JSON report | `unmanaged:` declaration: preserved, never described, never written |
| Writes | never (offline) | never in this branch's slice (adopt/plan only) |

## Where they contradict

1. **Identity.** `_Scaffold._object_key` (`app_scaffold.py:156`) accepts an
   export object ID only when it starts with `{app_name}__{prefix}__`, and raises
   "outside the expected qlix namespace" otherwise. Every object in an app qlix
   did not create fails that check — the Koios HR V1 pivot is `LJsnQp`, not
   `koios_hr_v1__obj__…`. Pinned IDs are the missing primitive, not a preference.

2. **Inline members.** `_dimension_ref` / `_measure_ref` declare a *new* master
   when a cube entry has no `qLibraryId` (`app_scaffold.py:356`, `:387`). That is
   right for authoring a new app and wrong for adoption: the live object
   references nothing, so a compiled object that references a fresh master can
   never match, and adopting would add master items the app did not have.
   `inline: true` keeps the definition in the object, which is what the live
   object holds.

3. **Unsupported objects.** A `TODO` comment is documentation; it does not keep
   the sheet adoptable, and `app adopt` reports every undeclared live child as a
   conflict ("target sheet contains children not declared by desired spec"). The
   Koios "Budget Dev" sheet needs its four foreign objects declared `unmanaged:`
   before the sheet matches at all — which is exactly what the scaffold could
   emit, since it already walks the export.

## Current status

`qlix app scaffold-sheet` supports both preservation-only output and conservative
object declaration from a saved export. `--declare` converts a supported object
only when its compiled properties match the export; array members must match
exactly, so no live-only member keys are claimed. Unsupported or mismatching
objects remain declared `unmanaged`. It pins live sheet/object IDs, references
existing masters without owning them, and checks nested filter children before
retaining a filter pane. This is intentionally a verified subset, not a general
chart converter or opaque JSON copier.

At apply time, the planner can preserve Engine-added keys in arrays only when
current, baseline, and desired arrays have the same ordered, unique member
identities; structural changes and unidentified arrays remain atomic.

In a previous read-only run on the Koios HR V1 capture, the result was 201 declared objects / 610
frontend entities across 42 sheets, including 409 nested filter-child listboxes
and 44 native action buttons with supported `setVariable` actions. Read-only
`app adopt` reports 652/652 entities matching (42 sheets plus the 610 frontend
entities); `app plan --baseline` is `no_changes_observed`. The remaining 404
top-level cells stay unmanaged.
No live write or write rehearsal has been performed. See
`docs/adoption-decisions.md` for current coverage categories and parity constraints.

`qlix app scaffold` supports new-app authoring and an explicit `--adopt` mode
that shares the verified object converter with `scaffold-sheet --declare`. `qlix inventory` reports masters and
variables for human inspection; it does not generate sheet YAML, so it does not
replace `scaffold-sheet`.

## Integration status

`scaffold-sheet` can select an individual sheet. `app scaffold --adopt` proposes
an app-wide managed subset with explicit unmanaged declarations. `app audit`
remains read-only and separate from both scaffold commands.

## What stays true

Neither scaffold is a backup, neither is lossless, and generated YAML remains a
reviewed proposal: `app adopt` compares it against the live app before recording a
baseline. The 652/652 result proves only read-only comparison and planning; it
does not establish that applying the spec safely writes to a real Engine.
