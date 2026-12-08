# Reconciling the two frontend scaffolds

Two branches solve adjacent problems and must not both be merged as they stand.
This note records what each does, the three places they contradict, and an
integration order. Nothing here changes either branch.

## The two designs

| | `review/040-onboarding-followup` | this branch (`feat/dsl-listbox-object`) |
| --- | --- | --- |
| Feature | `app scaffold` / `app audit`: export → starter DSL YAML, offline | DSL primitives for adopting an app qlix did not create |
| Starting point | a saved `qlix app export` JSON | a live app through a policy-bound read |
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

## Status update

This branch now ships a deliberately minimal counterpart: `qlix app scaffold-sheet`
(offline) scaffolds one or all live sheets from an export artifact, pinning each
sheet ID and declaring every cell `unmanaged`. On Koios HR V1 it scaffolded 42
sheets / 605 top-level cells, and the app adopted read-only with 42/42 sheets
matching and a no-op plan. It does not convert charts, so it is not a replacement
for `app scaffold`: it makes an app adoptable sheet by sheet, while `app scaffold`
still owns object-level conversion and its report.

## Integration order

Steps 1, 2 and 4 are done: the primitives and `app scaffold-sheet` landed first,
then `app scaffold` (unchanged, new-app mode plus `--existing-app`) and
`app audit`. Step 3 is now implemented as `app scaffold --adopt`, sharing the verified
object converter with `scaffold-sheet --declare`.


The primitives must land first; the scaffold can then grow an adoption mode
rather than being rewritten.

1. **Land this branch's primitives** (pinned `id:`, `library_id` with mirror,
   `inline: true`, `unmanaged:`, measure-less tables, `cId` policy). Each is
   independently tested; none changes `app scaffold` today.
2. **Keep `app scaffold` as-is for new apps.** Its logical-key mode and
   `--existing-app` mode remain correct for apps qlix created; nothing in the
   reconciliation removes them.
3. **Add an adoption mode** — suggestion: `--adopt`, mutually exclusive with
   `--existing-app` — that, from the same export artifact:
   - pins each sheet and object `id:` from the export;
   - emits `library_id` plus the declared mirror for every `qLibraryId`
     reference, instead of a synthesized master;
   - emits `inline: true` for members with no library ID;
   - emits `unmanaged:` entries for every object it cannot express, so the sheet
     is adoptable from the first run;
   - reports `references` and `unmanaged` counts alongside `unsupported`.
4. **Then fold `app audit` in unchanged.** It is read-only and orthogonal.

## What stays true either way

Neither scaffold is a backup, neither is lossless, and a scaffolded spec is a
reviewed proposal: `app adopt` still compares it against the live app and refuses
until every declared ID matches. As of this note, one live sheet and one live
pivot have been adopted read-only that way; 41 sheets remain unchecked.
