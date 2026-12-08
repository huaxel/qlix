"""Read-only master and reference audit of one local export artifact.

``qlix app audit`` reads the JSON that ``qlix app export`` writes and reports
what an app owner would otherwise have to look for by hand:

* master dimensions and measures that no exported object references,
* titles that appear more than once among sheets or among master items,
* references the export's own inventory cannot satisfy — a ``qLibraryId`` that
  the master library omits or misclassifies, and a literal or bracketed field
  name the exported model does not list.

It is advisory and offline. The command never connects to Qlik and never
deletes, repairs, renames, or saves anything; the report says so. Deletion is
explicitly out of scope, and no finding here should be read as permission to
run a ``Destroy*`` call: a successful destroy is not proof of zero inbound
references, and the export cannot see objects the connected identity cannot
read.

Every conclusion is drawn only from the artifact. Where the artifact cannot
support a check, the check is skipped and recorded under ``unknown`` rather
than reported as clean: a missing model inventory, an incomplete master
library, or a ``masterobject`` template whose hypercube keeps local
placeholders (``d1``, ``m17``) that never appear in the app-level master
lists. That last exemption mirrors
:func:`qlix.dsl.runtime._require_library_references` so an ordinary published
app is not reported as broken.

Exit codes follow the locked contract: ``0`` no findings, ``2`` findings
present, ``1`` runtime or usage error (missing, unreadable, or invalid export).

Stable JSON shape (``schemaVersion`` 1)::

    {
      "schemaVersion": 1,
      "kind": "qlix/app-audit",
      "mode": "offline",
      "status": "no_findings" | "findings",
      "app": {"appId": "...",
              "export": {"path", "kind", "schemaVersion", "visibility",
                         "publishedAndCommunityCoverage"}},
      "readOnly": {"mutations", "deletion", "note"},
      "findings": {
        "unusedMaster": [{"id", "code", "category", "objectId", "objectType",
                          "title", "reason"}],
        "duplicateTitle": [{..., "title", "objectIds", "related": [
                          {"objectId", "objectType"}]}],
        "brokenReference": [{..., "reference", "referenceKind", "property",
                             "reason"}]
      },
      "counts": {"unusedMaster", "duplicateTitle", "brokenReference",
                 "total", "unknown"},
      "unknown": [{"code", "reason", "objectId"?, "objectType"?}]
    }

Finding IDs are stable for the same input: they derive from the object ID and
the unresolved reference, never from array position, and each category is
sorted by ID.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
from typing import Any, NamedTuple

from .exit_codes import EXIT_CHECK_FAILED, EXIT_OK

SCHEMA_VERSION = 1
KIND = "qlix/app-audit"
EXPORT_KIND = "qlix/frontend-export"
EXPORT_SCHEMA_VERSION = 1

UNUSED_MASTER = "unusedMaster"
DUPLICATE_TITLE = "duplicateTitle"
BROKEN_REFERENCE = "brokenReference"
CATEGORIES = (UNUSED_MASTER, DUPLICATE_TITLE, BROKEN_REFERENCE)

_MASTER_KINDS = ("dimension", "measure")

# A saved master visualization keeps short template placeholders in its
# hypercube; they resolve inside the template, not against the app-level master
# lists, so they are not auditable references. Same exemption as
# qlix.dsl.runtime._require_library_references.
_TEMPLATE_TYPE = "masterobject"

_READ_ONLY = {
    "mutations": "none",
    "deletion": "out-of-scope",
    "note": (
        "Advisory findings only. This audit never connects to Qlik and never deletes, "
        "repairs, renames, or saves anything; it cannot be used to prove an object is "
        "safe to destroy. A successful Destroy* call is not proof of zero inbound "
        "references, and objects invisible to the exporting identity are not audited."
    ),
}

_UNUSED_REASON = (
    "no exported sheet, chart, or template object references this master item; the "
    "export covers only objects the connected identity can read"
)
_DUPLICATE_REASON = "more than one {kind} uses this title"
_LIBRARY_MISSING_REASON = (
    "the exported master library does not list this object, so the reference cannot resolve"
)
_LIBRARY_MISTYPED_REASON = (
    "the exported master library lists this object as a {actual}, not a {expected}"
)
_FIELD_MISSING_REASON = (
    "the exported model field inventory does not list this field, so the reference "
    "cannot resolve from the artifact"
)

_STRING_LITERAL = re.compile(r"'(?:[^']|'')*'")
_BRACKETED = re.compile(r"\[([^[\]]+)\]")


class _Object(NamedTuple):
    """One exported generic object, flattened from a sheet or orphan tree."""

    object_id: str
    object_type: str
    title: str | None
    properties: dict[str, Any]


class _Master(NamedTuple):
    """One master library entry."""

    kind: str
    title: str | None
    properties: dict[str, Any]


def _mapping(value: object, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"Export {where} is not a JSON object.")
    return value


def read_export(path: Path) -> dict[str, Any]:
    """Read and identify one export artifact; never touches Qlik."""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ValueError(f"Cannot read the export artifact {path}: {exc.strerror or exc}") from exc
    try:
        bundle = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"The export artifact {path} is not valid JSON.") from exc
    if not isinstance(bundle, dict):
        raise ValueError(f"The export artifact {path} is not a JSON object.")
    if bundle.get("kind") != EXPORT_KIND or bundle.get("schemaVersion") != EXPORT_SCHEMA_VERSION:
        raise ValueError(
            f"The artifact {path} is not a {EXPORT_KIND} schemaVersion "
            f"{EXPORT_SCHEMA_VERSION} export."
        )
    return bundle


def _identity(bundle: dict[str, Any]) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """Return the app ID with the snapshot and library it is bound to."""
    target = _mapping(bundle.get("target"), "target")
    snapshot = _mapping(bundle.get("snapshot"), "snapshot")
    library = _mapping(bundle.get("library"), "library")
    app_id = target.get("appId")
    if not isinstance(app_id, str) or not app_id.strip():
        raise ValueError("Export target has no app ID.")
    for name, part in (("snapshot", snapshot), ("library", library)):
        if part.get("appId") != app_id:
            raise ValueError(f"Export {name} is bound to a different app than its target.")
    return app_id, snapshot, library


def _object_type(properties: dict[str, Any], declared: object) -> str:
    info = properties.get("qInfo")
    if isinstance(info, dict):
        observed = info.get("qType")
        if isinstance(observed, str) and observed:
            return observed
    return declared if isinstance(declared, str) and declared else "unknown"


def _properties_title(properties: dict[str, Any]) -> str | None:
    metadata = properties.get("qMetaDef")
    if isinstance(metadata, dict):
        title = metadata.get("title")
        if isinstance(title, str) and title.strip():
            return title
    return None


def _flatten(
    value: object,
    where: str,
    child_keys: tuple[str, ...],
    *,
    root_type: str | None = None,
    roots: list[_Object] | None = None,
) -> list[_Object]:
    """Flatten exported object records depth-first without trusting the tree.

    ``root_type`` labels the records at this level: the export lists sheets by
    position, and a sheet record need not repeat its Engine type. When ``roots``
    is given, only the records at this level are appended to it.
    """
    if not isinstance(value, list):
        raise ValueError(f"Export {where} is not a list.")
    collected: list[_Object] = []
    for index, item in enumerate(value):
        location = f"{where}[{index}]"
        if not isinstance(item, dict):
            raise ValueError(f"Export {location} is not a JSON object.")
        object_id = item.get("id")
        if not isinstance(object_id, str) or not object_id:
            raise ValueError(f"Export {location} has no object ID.")
        raw_properties = item.get("properties")
        properties = raw_properties if isinstance(raw_properties, dict) else {}
        declared = item.get("title")
        title = declared if isinstance(declared, str) and declared.strip() else None
        record = _Object(
            object_id=object_id,
            object_type=root_type or _object_type(properties, item.get("type")),
            title=title if title is not None else _properties_title(properties),
            properties=properties,
        )
        collected.append(record)
        if roots is not None:
            roots.append(record)
        for key in child_keys:
            if key in item:
                collected.extend(_flatten(item[key], f"{location}.{key}", child_keys))
    return collected


def _exported_objects(snapshot: dict[str, Any]) -> tuple[list[_Object], list[_Object]]:
    """Return the exported sheet records, then every sheet child and orphan object."""
    sheets: list[_Object] = []
    objects: list[_Object] = []
    if "sheets" in snapshot:
        objects.extend(
            _flatten(
                snapshot["sheets"],
                "snapshot.sheets",
                ("visualizations", "children"),
                root_type="sheet",
                roots=sheets,
            )
        )
    if "objects" in snapshot:
        objects.extend(_flatten(snapshot["objects"], "snapshot.objects", ("children",)))
    return sheets, objects


def _master_inventory(library: dict[str, Any]) -> dict[str, _Master]:
    raw = library.get("masters")
    if not isinstance(raw, dict):
        raise ValueError("Export library has no master inventory.")
    masters: dict[str, _Master] = {}
    for key, entry in raw.items():
        if not isinstance(key, str) or not key:
            raise ValueError("Export library has an invalid master ID.")
        if not isinstance(entry, dict):
            raise ValueError(f"Export library master {key} is not a JSON object.")
        kind = entry.get("type")
        if not isinstance(kind, str) or not kind:
            raise ValueError(f"Export library master {key} has no type.")
        properties = entry.get("properties")
        title = _properties_title(properties) if isinstance(properties, dict) else None
        masters[key] = _Master(
            kind=kind, title=title, properties=properties if isinstance(properties, dict) else {}
        )
    return masters


def _model_fields(snapshot: dict[str, Any]) -> list[str] | None:
    """Return the exported field inventory, or ``None`` when it is unusable."""
    raw = snapshot.get("modelFields")
    if not isinstance(raw, list) or not all(isinstance(name, str) for name in raw):
        return None
    return [name for name in raw if name.strip()]


def _library_references(properties: dict[str, Any]) -> list[tuple[str | None, str, str]]:
    """Return ``(library ID, expected kind, where)`` for each library reference.

    The accepted shapes mirror the export's own reference validation, so an
    artifact from ``qlix app export`` is read exactly the same way twice. A
    reference that is neither absent nor a string is returned with ``None`` so
    the caller can report it as unauditable instead of guessing.
    """
    references: list[tuple[str | None, str, str]] = []
    listing = properties.get("qListObjectDef")
    if isinstance(listing, dict):
        reference = listing.get("qLibraryId")
        if reference not in (None, "") and not isinstance(reference, str):
            references.append((None, "dimension", "qListObjectDef.qLibraryId"))
        elif isinstance(reference, str) and reference:
            references.append((reference, "dimension", "qListObjectDef.qLibraryId"))
    cube = properties.get("qHyperCubeDef")
    if isinstance(cube, dict):
        for group, kind in (("qDimensions", "dimension"), ("qMeasures", "measure")):
            entries = cube.get(group)
            if not isinstance(entries, list):
                continue
            for index, entry in enumerate(entries):
                if not isinstance(entry, dict):
                    continue
                where = f"qHyperCubeDef.{group}[{index}].qLibraryId"
                reference = entry.get("qLibraryId")
                if reference not in (None, "") and not isinstance(reference, str):
                    references.append((None, kind, where))
                elif isinstance(reference, str) and reference:
                    references.append((reference, kind, where))
    return references


def _unbracket(name: str) -> str:
    text = name.strip()
    if len(text) > 1 and text.startswith("[") and text.endswith("]"):
        text = text[1:-1].strip()
    return "" if "$(" in text or "${" in text else text


def _expression_fields(expression: str) -> list[str]:
    """Return the bracketed field names of one expression.

    Only simple bracketed identifiers are checked. The report marks the
    remaining expression coverage as unknown.
    """
    cleaned = _STRING_LITERAL.sub("", expression)
    # Set expressions can contain state and bookmark identifiers. Skip them,
    # expansions, comments and quoted identifiers rather than guessing.
    if any(token in cleaned for token in ("{", "}", "$", '"', "//", "/*", "'", "]]")):
        return []
    return [name.strip() for name in _BRACKETED.findall(cleaned) if name.strip()]


def _field_references(properties: dict[str, Any]) -> list[tuple[str, str]]:
    """Return ``(field name, where)`` for literal and bracketed field references."""
    references: list[tuple[str, str]] = []

    def from_field_defs(container: dict[str, Any], where: str) -> None:
        definitions = container.get("qFieldDefs")
        if not isinstance(definitions, list):
            return
        for index, definition in enumerate(definitions):
            if not isinstance(definition, str):
                continue
            location = f"{where}.qFieldDefs[{index}]"
            if definition.lstrip().startswith("="):
                references.extend((name, location) for name in _expression_fields(definition))
            else:
                name = _unbracket(definition)
                if name:
                    references.append((name, location))

    dimension = properties.get("qDim")
    if isinstance(dimension, dict):
        from_field_defs(dimension, "qDim")
    measure = properties.get("qMeasure")
    if isinstance(measure, dict) and isinstance(measure.get("qDef"), str):
        references.extend((name, "qMeasure.qDef") for name in _expression_fields(measure["qDef"]))

    listing = properties.get("qListObjectDef")
    if isinstance(listing, dict):
        definition = listing.get("qDef")
        if isinstance(definition, dict):
            from_field_defs(definition, "qListObjectDef.qDef")
    cube = properties.get("qHyperCubeDef")
    if isinstance(cube, dict):
        for group in ("qDimensions", "qMeasures"):
            entries = cube.get(group)
            if not isinstance(entries, list):
                continue
            for index, entry in enumerate(entries):
                if not isinstance(entry, dict):
                    continue
                definition = entry.get("qDef")
                if not isinstance(definition, dict):
                    continue
                where = f"qHyperCubeDef.{group}[{index}].qDef"
                from_field_defs(definition, where)
                # A measure keeps its expression in its own qDef string.
                expression = definition.get("qDef")
                if isinstance(expression, str) and expression.strip():
                    references.extend(
                        (name, f"{where}.qDef") for name in _expression_fields(expression)
                    )
    return references


def _finding(
    finding_id: str,
    code: str,
    category: str,
    reason: str,
    *,
    object_id: str | None = None,
    object_type: str | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {"id": finding_id, "code": code, "category": category}
    if object_id is not None:
        entry["objectId"] = object_id
    if object_type is not None:
        entry["objectType"] = object_type
    if title is not None:
        entry["title"] = title
    entry["reason"] = reason
    return entry


def _unknown(
    code: str,
    reason: str,
    *,
    object_id: str | None = None,
    object_type: str | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {"code": code, "reason": reason}
    if object_id is not None:
        entry["objectId"] = object_id
    if object_type is not None:
        entry["objectType"] = object_type
    return entry


def _normalized_title(title: str) -> str:
    return " ".join(title.split()).casefold()


def _duplicate_findings(
    kind: str, titles: list[tuple[str, str]], unknown: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Group one object kind's titles and report every group with a repeat."""
    groups: dict[str, list[tuple[str, str]]] = {}
    for object_id, title in titles:
        if not title.strip():
            unknown.append(
                _unknown(
                    "untitled-object",
                    f"the export reports this {kind} without a title, so its title "
                    "cannot be compared",
                    object_id=object_id,
                    object_type=kind,
                )
            )
            continue
        groups.setdefault(_normalized_title(title), []).append((object_id, title))
    findings: list[dict[str, Any]] = []
    for normalized, members in groups.items():
        if len(members) < 2:
            continue
        members = sorted(members)
        digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]
        finding = _finding(
            f"duplicate-title:{kind}:{digest}",
            "duplicate-title",
            DUPLICATE_TITLE,
            _DUPLICATE_REASON.format(kind=kind) + f" ({len(members)} objects)",
            object_id=members[0][0],
            object_type=kind,
            title=members[0][1],
        )
        finding["objectIds"] = [object_id for object_id, _title in members]
        finding["related"] = [
            {"objectId": object_id, "objectType": kind} for object_id, _title in members
        ]
        findings.append(finding)
    return findings


def audit_export(bundle: dict[str, Any], *, source: str) -> dict[str, Any]:
    """Audit one already-loaded export; pure, offline, and read-only."""
    app_id, snapshot, library = _identity(bundle)
    masters = _master_inventory(library)
    sheets, objects = _exported_objects(snapshot)
    model_fields = _model_fields(snapshot)

    unknown: list[dict[str, Any]] = []
    broken: dict[str, dict[str, Any]] = {}
    used: set[str] = set()

    library_complete = library.get("masterLibraryComplete") is True
    if not library_complete:
        unknown.append(
            _unknown(
                "library-incomplete",
                "the export does not mark its master inventory as complete, so library "
                "references are not audited and an absent master is not reported",
            )
        )
    if model_fields is None:
        unknown.append(
            _unknown(
                "model-fields-absent",
                "the export has no usable model field inventory, so field references are "
                "not audited",
            )
        )
    field_index = {name.casefold() for name in model_fields or []}

    for entry in objects:
        references = _library_references(entry.properties)
        if entry.object_type == _TEMPLATE_TYPE:
            # A template's placeholders are not app-level master references. Its
            # ids still count as uses so a reused master is never called unused.
            used.update(
                reference for reference, _kind, _where in references if reference is not None
            )
            unknown.append(
                _unknown(
                    "skipped-masterobject-template",
                    "a saved master visualization keeps local template placeholders that "
                    "never appear in the app-level master lists, so its references are not "
                    "audited",
                    object_id=entry.object_id,
                    object_type=entry.object_type,
                )
            )
            continue

        for reference, expected, where in references:
            if reference is None:
                unknown.append(
                    _unknown(
                        "unauditable-library-reference",
                        f"the exported property {where} is neither absent nor a string ID",
                        object_id=entry.object_id,
                        object_type=entry.object_type,
                    )
                )
                continue
            used.add(reference)
            master = masters.get(reference)
            if master is None:
                reason = _LIBRARY_MISSING_REASON
            elif master.kind != expected:
                reason = _LIBRARY_MISTYPED_REASON.format(actual=master.kind, expected=expected)
            else:
                continue
            if not library_complete:
                continue
            finding_id = f"broken-reference:library:{entry.object_id}:{expected}:{reference}"
            broken.setdefault(
                finding_id,
                {
                    **_finding(
                        finding_id,
                        "broken-library-reference",
                        BROKEN_REFERENCE,
                        reason,
                        object_id=entry.object_id,
                        object_type=entry.object_type,
                        title=entry.title,
                    ),
                    "reference": reference,
                    "referenceKind": expected,
                    "property": where,
                },
            )

        if not entry.properties:
            unknown.append(
                _unknown(
                    "unauditable-object",
                    "the export records no properties for this object, so its references "
                    "cannot be read",
                    object_id=entry.object_id,
                    object_type=entry.object_type,
                )
            )
            continue
    definitions = [
        _Object(master_id, master.kind, master.title, master.properties)
        for master_id, master in masters.items()
        if master.kind in _MASTER_KINDS
    ]
    for entry in [*objects, *definitions] if model_fields is not None else []:
        if entry.object_type == _TEMPLATE_TYPE:
            continue
        seen: set[str] = set()
        for name, where in _field_references(entry.properties):
            key = name.casefold()
            if key in seen:
                continue
            seen.add(key)
            if key in field_index:
                continue
            finding_id = f"broken-reference:field:{entry.object_id}:{key}"
            broken.setdefault(
                finding_id,
                {
                    **_finding(
                        finding_id,
                        "broken-field-reference",
                        BROKEN_REFERENCE,
                        _FIELD_MISSING_REASON,
                        object_id=entry.object_id,
                        object_type=entry.object_type,
                        title=entry.title,
                    ),
                    "reference": name,
                    "referenceKind": "field",
                    "property": where,
                },
            )

    unused = [
        _finding(
            f"unused-master:{master.kind}:{master_id}",
            "unused-master",
            UNUSED_MASTER,
            _UNUSED_REASON,
            object_id=master_id,
            object_type=master.kind,
            title=master.title,
        )
        for master_id, master in sorted(masters.items())
        if master.kind in _MASTER_KINDS and master_id not in used
    ]
    for master_id, master in sorted(masters.items()):
        if master.kind not in _MASTER_KINDS:
            unknown.append(
                _unknown(
                    "unauditable-master-kind",
                    f"the export library reports kind {master.kind!r}, which this audit "
                    "does not classify as a master dimension or measure",
                    object_id=master_id,
                    object_type=master.kind,
                )
            )

    duplicates = [
        *_duplicate_findings(
            "sheet",
            [(sheet.object_id, sheet.title or "") for sheet in sheets],
            unknown,
        ),
        *_duplicate_findings(
            "master",
            [
                (master_id, master.title or "")
                for master_id, master in sorted(masters.items())
                if master.kind in _MASTER_KINDS
            ],
            unknown,
        ),
    ]

    raw_scope = bundle.get("scope")
    scope = raw_scope if isinstance(raw_scope, dict) else {}
    unknown.append(
        _unknown(
            "visibility-scoped",
            "the export contains only objects the connected identity can read; sheets "
            "shared to other identities are outside this audit",
        )
    )
    unknown.append(
        _unknown(
            "expression-fields-not-audited",
            "only literal field definitions and simple bracketed field names are checked; "
            "set analysis, expansions, comments, and bare identifiers are not audited",
        )
    )
    if "inspectionConflicts" in snapshot:
        unknown.append(
            _unknown(
                "inspection-conflicts",
                "the export reports objects whose declared parent or type disagrees with "
                "the Engine, so their references are read from the export as recorded",
            )
        )

    findings = {
        UNUSED_MASTER: sorted(unused, key=lambda item: item["id"]),
        DUPLICATE_TITLE: sorted(duplicates, key=lambda item: item["id"]),
        BROKEN_REFERENCE: sorted(broken.values(), key=lambda item: item["id"]),
    }
    counts = {category: len(findings[category]) for category in CATEGORIES}
    total = sum(counts.values())
    unknown.sort(key=lambda item: (item["code"], item.get("objectId", "")))
    export = {
        "path": source,
        "kind": bundle.get("kind"),
        "schemaVersion": bundle.get("schemaVersion"),
        "visibility": scope.get("visibility"),
        "publishedAndCommunityCoverage": scope.get("publishedAndCommunityCoverage"),
    }
    return {
        "schemaVersion": SCHEMA_VERSION,
        "kind": KIND,
        "mode": "offline",
        "status": "findings" if total else "no_findings",
        "app": {"appId": app_id, "export": export},
        "readOnly": dict(_READ_ONLY),
        "findings": findings,
        "counts": {**counts, "total": total, "unknown": len(unknown)},
        "unknown": unknown,
    }


def run(args: argparse.Namespace) -> int:
    """Audit one export artifact, print one JSON report, and return its exit code."""
    bundle = read_export(args.export)
    report = audit_export(bundle, source=str(args.export))
    print(json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False))
    return EXIT_CHECK_FAILED if report["counts"]["total"] else EXIT_OK
