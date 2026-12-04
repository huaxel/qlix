"""Metadata-only view of the observed Qlik app model.

QLX-04 contract:

* Only three metadata methods are called: ``GetAppLayout``,
  ``GetAppProperties`` and ``GetTablesAndKeys``. No hypercube, field-value,
  selection, or row-data call is made, and no value is sampled.
* Table membership is preserved. Every field record belongs to the table that
  reported it, and a field name shared by several tables appears once per
  table with its own identifier.
* Associations are the Engine's own report (``GetTablesAndKeys.qk``): key
  field names grouped with the tables they link. They are never expanded into
  pairwise joins. An association that names a key field a referenced table does
  not list (possible with synthetic-key metadata) is kept as reported, and the
  gap is recorded under ``unknowns``. Member ``fieldIds`` reference only
  inventory entries; unlisted names appear separately in ``unlistedKeyFields``.
* Nothing is inferred. Key classification is reported verbatim
  (``qKeyType``); field data types, verified business keys, association
  cardinality, and join direction are reported as ``"unknown"`` and explained
  under ``unknowns``.
* Output is deterministic for the same Engine reply: tables, fields, and
  associations are sorted, and identifiers derive only from Qlik names.

Stable JSON shape (``schemaVersion`` 1)::

    {
      "schemaVersion": 1,
      "kind": "qlix.model",
      "app": {"id", "title", "lastReloadTime", "hasData", "readOnly",
              "isSessionApp", "openedWithoutData", "usage"},
      "scope": {"transport", "connection", "writes", "rowData",
                "engineMethods",
                "visibility": {"published", "publishTime", "source"},
                "sectionAccess": {"configured", "reducedBySectionAccess"}},
      "tables": [{"id", "name", "isSynthetic", "isLoose", "isDirectDiscovery",
                  "rowCount", "comment", "tags",
                  "fields": [{"id", "name", "originalFields", "present",
                              "isSynthetic", "isFieldOnTheFly", "keyType",
                              "comment", "tags", "readableName", "dataType",
                              "derivedFields": [{"definitionName", "active",
                                                 "tags"}]}]}],
      "associations": [{"id", "keyFields", "tables", "source", "cardinality",
                        "direction",
                        "members": [{"table", "tableId", "fieldIds",
                                     "unlistedKeyFields"}]}],
      "unknowns": [{"topic", "reason"}]
    }

A ``null`` value means the Engine did not report that property; an
``"unknown"`` string means this view deliberately does not establish it.
"""

from __future__ import annotations

from typing import Any

from .engine.client import Document, QlikEngineError

SCHEMA_VERSION = 1
MODEL_KIND = "qlix.model"

TRANSPORTS = ("broker", "direct-certificate")

# The complete, fixed set of Engine methods this view is allowed to call.
_ENGINE_METHODS = ("GetAppLayout", "GetAppProperties", "GetTablesAndKeys")

_DATA_TYPE_REASON = (
    "GetTablesAndKeys reports field membership and key classification, not data types."
)
_KEYS_REASON = (
    "The Engine reports key classification (qKeyType) and field associations (qk); "
    "it does not establish verified business keys or join conditions."
)
_CARDINALITY_REASON = (
    "The Engine does not report association cardinality; do not derive it from row "
    "counts or field statistics."
)
_DIRECTION_REASON = (
    "The Engine does not report association direction; associations are undirected field relations."
)
_ASSOCIATIONS_REASON = (
    "GetTablesAndKeys returned no qk association list; an empty association list is "
    "not established."
)
_VISIBILITY_REASON = (
    "The Engine did not report published/publishTime dynamic properties; "
    "base-versus-published visibility is not established."
)
_SECTION_ACCESS_REASON = (
    "GetAppProperties did not report qHasSectionAccess; section-access configuration "
    "is not established."
)
_MODEL_REDUCTION_REASON = (
    "Section access is configured; whether this identity observes a reduced model is "
    "not established by this metadata call."
)
_ASSOCIATION_MEMBERSHIP_REASON = (
    "At least one reported association names a key field that a referenced table does "
    "not list; the association is reported unchanged rather than corrected or dropped."
)


def _object(value: object, context: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise QlikEngineError(f"{context} is not a JSON object.")
    return value


def _optional_str(body: dict[str, Any], key: str, context: str) -> str | None:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise QlikEngineError(f"{context}.{key} is not a string.")
    return value


def _optional_bool(body: dict[str, Any], key: str, context: str) -> bool | None:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, bool):
        raise QlikEngineError(f"{context}.{key} is not a boolean.")
    return value


def _optional_int(body: dict[str, Any], key: str, context: str) -> int | None:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool):
        raise QlikEngineError(f"{context}.{key} is not an integer.")
    return value


def _name(body: dict[str, Any], key: str, context: str) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value.strip():
        raise QlikEngineError(f"{context}.{key} is not a non-empty name.")
    return value


def _optional_string_list(body: dict[str, Any], key: str, context: str) -> list[str] | None:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise QlikEngineError(f"{context}.{key} is not a list of strings.")
    return [item for item in value if isinstance(item, str)]


def _required_string_list(body: dict[str, Any], key: str, context: str) -> list[str]:
    values = _optional_string_list(body, key, context)
    if values is None or not values:
        raise QlikEngineError(f"{context}.{key} is not a non-empty list of names.")
    return values


def _optional_object_list(body: dict[str, Any], key: str, context: str) -> list[object]:
    value = body.get(key)
    if value is None:
        return []
    if not isinstance(value, list):
        raise QlikEngineError(f"{context}.{key} is not a list.")
    return value


def _required_object_list(body: dict[str, Any], key: str, context: str) -> list[object]:
    value = body.get(key)
    if not isinstance(value, list):
        raise QlikEngineError(f"{context}.{key} is not a list.")
    return value


def _escape(value: str) -> str:
    """Escape the identifier separators and control characters in a Qlik name.

    Identifiers must stay unique when names contain ``/``, ``%``, or control
    characters; the JSON itself always keeps the exact reported name.
    """
    escaped = []
    for char in value:
        if char == "%":
            escaped.append("%25")
        elif char == "/":
            escaped.append("%2F")
        elif ord(char) < 32 or ord(char) == 127:
            escaped.append(f"%{ord(char):02X}")
        else:
            escaped.append(char)
    return "".join(escaped)


def _table_id(name: str) -> str:
    return f"table:{_escape(name)}"


def _field_id(table: str, field: str) -> str:
    return f"field:{_escape(table)}/{_escape(field)}"


def _sort_key(name: str) -> tuple[str, str]:
    return (name.casefold(), name)


def _build_derived_field(raw: object, context: str) -> dict[str, Any]:
    body = _object(raw, context)
    return {
        "definitionName": _name(body, "qDefinitionName", context),
        "active": _optional_bool(body, "qActive", context),
        "tags": _optional_string_list(body, "qTags", context),
    }


def _build_field(raw: object, table_name: str, context: str) -> dict[str, Any]:
    body = _object(raw, context)
    name = _name(body, "qName", context)
    derived = [
        _build_derived_field(item, f"{context}.qDerivedFields[{index}]")
        for index, item in enumerate(_optional_object_list(body, "qDerivedFields", context))
    ]
    derived.sort(key=lambda item: _sort_key(item["definitionName"]))
    return {
        "id": _field_id(table_name, name),
        "name": name,
        "originalFields": _optional_string_list(body, "qOriginalFields", context),
        "present": _optional_bool(body, "qPresent", context),
        "isSynthetic": _optional_bool(body, "qIsSynthetic", context),
        "isFieldOnTheFly": _optional_bool(body, "qIsFieldOnTheFly", context),
        "keyType": _optional_str(body, "qKeyType", context),
        "comment": _optional_str(body, "qComment", context),
        "tags": _optional_string_list(body, "qTags", context),
        "readableName": _optional_str(body, "qReadableName", context),
        "dataType": "unknown",
        "derivedFields": derived,
    }


def _build_table(raw: object, index: int) -> dict[str, Any]:
    context = f"GetTablesAndKeys.qtr[{index}]"
    body = _object(raw, context)
    name = _name(body, "qName", context)
    fields: list[dict[str, Any]] = []
    seen: set[str] = set()
    for field_index, field_raw in enumerate(_required_object_list(body, "qFields", context)):
        field = _build_field(field_raw, name, f"{context}.qFields[{field_index}]")
        if field["name"] in seen:
            raise QlikEngineError(f"{context} reports field {field['name']!r} twice.")
        seen.add(field["name"])
        fields.append(field)
    fields.sort(key=lambda field: _sort_key(field["name"]))
    return {
        "id": _table_id(name),
        "name": name,
        "isSynthetic": _optional_bool(body, "qIsSynthetic", context),
        "isLoose": _optional_bool(body, "qLoose", context),
        "isDirectDiscovery": _optional_bool(body, "qIsDirectDiscovery", context),
        "rowCount": _optional_int(body, "qNoOfRows", context),
        "comment": _optional_str(body, "qComment", context),
        "tags": _optional_string_list(body, "qTableTags", context),
        "fields": fields,
    }


def _build_associations(
    raw_associations: list[object], table_fields: dict[str, set[str]]
) -> tuple[list[dict[str, Any]], bool]:
    """Normalize the Engine's key-field report; flag uncorroborated membership.

    A reported association is kept exactly as the Engine grouped it, even when a
    referenced table does not list one of the key fields (synthetic-key metadata
    can shape the report that way). Such a gap is returned to the caller so the
    output can record it as an explicit unknown instead of refusing the model.
    """
    associations: list[dict[str, Any]] = []
    seen: set[str] = set()
    membership_gaps = False
    for index, raw in enumerate(raw_associations):
        context = f"GetTablesAndKeys.qk[{index}]"
        body = _object(raw, context)
        key_fields = _required_string_list(body, "qKeyFields", context)
        tables = _required_string_list(body, "qTables", context)
        if len(set(key_fields)) != len(key_fields):
            raise QlikEngineError(f"{context}.qKeyFields repeats a field name.")
        if len(set(tables)) != len(tables):
            raise QlikEngineError(f"{context}.qTables repeats a table name.")
        ordered_tables = sorted(tables, key=_sort_key)
        members = []
        for table in ordered_tables:
            reported_fields = table_fields.get(table)
            if reported_fields is None:
                raise QlikEngineError(
                    f"{context} references table {table!r}, which the table inventory "
                    "does not report."
                )
            unlisted = [name for name in key_fields if name not in reported_fields]
            membership_gaps |= bool(unlisted)
            members.append(
                {
                    "table": table,
                    "tableId": _table_id(table),
                    "fieldIds": [
                        _field_id(table, name) for name in key_fields if name in reported_fields
                    ],
                    "unlistedKeyFields": unlisted,
                }
            )
        canonical = sorted(key_fields, key=_sort_key)
        association_id = "association:" + "/".join(_escape(name) for name in canonical)
        if association_id in seen:
            raise QlikEngineError(f"{context} repeats the association for key fields {key_fields}.")
        seen.add(association_id)
        associations.append(
            {
                "id": association_id,
                "keyFields": key_fields,
                "tables": ordered_tables,
                "source": "GetTablesAndKeys.qk",
                "cardinality": "unknown",
                "direction": "unknown",
                "members": members,
            }
        )
    associations.sort(key=lambda item: item["id"])
    return associations, membership_gaps


def _app_identity(
    app_id: str, layout: dict[str, Any], properties: dict[str, Any]
) -> dict[str, Any]:
    layout_context = "GetAppLayout.qLayout"
    usage = _optional_str(layout, "qUsage", layout_context)
    if usage is None:
        usage = _optional_str(properties, "qUsage", "GetAppProperties.qProp")
    return {
        "id": app_id,
        "title": _optional_str(layout, "qTitle", layout_context),
        "lastReloadTime": _optional_str(layout, "qLastReloadTime", layout_context),
        "hasData": _optional_bool(layout, "qHasData", layout_context),
        "readOnly": _optional_bool(layout, "qReadOnly", layout_context),
        "isSessionApp": _optional_bool(layout, "qIsSessionApp", layout_context),
        "openedWithoutData": _optional_bool(layout, "qIsOpenedWithoutData", layout_context),
        "usage": usage,
    }


def _scope(
    transport: str,
    connection: str | None,
    layout: dict[str, Any],
    properties: dict[str, Any],
) -> dict[str, Any]:
    published: bool | None = None
    publish_time: str | None = None
    source: str | None = None
    for source_name, body in (
        ("GetAppLayout", layout),
        ("GetAppProperties", properties),
    ):
        if "published" in body:
            value = _optional_bool(body, "published", source_name)
            if value is not None:
                published = value
                source = source_name
        if "publishTime" in body:
            time_value = _optional_str(body, "publishTime", source_name)
            if time_value is not None:
                publish_time = time_value
                if source is None:
                    source = source_name
    configured = _optional_bool(properties, "qHasSectionAccess", "GetAppProperties.qProp")
    return {
        "transport": transport,
        "connection": connection,
        "writes": "none",
        "rowData": "not_read",
        "engineMethods": list(_ENGINE_METHODS),
        "visibility": {
            "published": published,
            "publishTime": publish_time,
            "source": source,
        },
        "sectionAccess": {
            "configured": configured,
            # Without configured section access there is nothing to reduce the model;
            # with it (or when unreported) reduction is left explicitly unknown.
            "reducedBySectionAccess": False if configured is False else None,
        },
    }


def _unknowns(
    scope: dict[str, Any],
    *,
    associations_reported: bool,
    association_membership_gaps: bool,
) -> list[dict[str, str]]:
    topics = {
        "association.cardinality": _CARDINALITY_REASON,
        "association.direction": _DIRECTION_REASON,
        "field.dataType": _DATA_TYPE_REASON,
        "keys.verified": _KEYS_REASON,
    }
    if not associations_reported:
        topics["associations.reported"] = _ASSOCIATIONS_REASON
    if association_membership_gaps:
        topics["association.membership"] = _ASSOCIATION_MEMBERSHIP_REASON
    visibility = scope["visibility"]
    if visibility["published"] is None:
        topics["app.visibility"] = _VISIBILITY_REASON
    section_access = scope["sectionAccess"]
    if section_access["configured"] is None:
        topics["app.sectionAccess"] = _SECTION_ACCESS_REASON
    elif section_access["configured"] is True:
        topics["app.modelReduction"] = _MODEL_REDUCTION_REASON
    return [{"topic": topic, "reason": topics[topic]} for topic in sorted(topics)]


def build_model(
    app_id: str,
    layout: object,
    properties: object,
    tables_and_keys: object,
    *,
    transport: str,
    connection: str | None = None,
) -> dict[str, Any]:
    """Normalize one metadata capture into the stable ``qlix.model`` document."""
    if transport not in TRANSPORTS:
        raise ValueError(f"Unsupported transport: {transport}")
    if not isinstance(app_id, str) or not app_id:
        raise ValueError("app_id must be a non-empty string.")
    layout_body = _object(layout, "GetAppLayout.qLayout")
    properties_body = _object(properties, "GetAppProperties.qProp")
    inventory = _object(tables_and_keys, "GetTablesAndKeys")

    tables: list[dict[str, Any]] = []
    table_fields: dict[str, set[str]] = {}
    for index, raw in enumerate(_required_object_list(inventory, "qtr", "GetTablesAndKeys")):
        table = _build_table(raw, index)
        if table["name"] in table_fields:
            raise QlikEngineError(f"GetTablesAndKeys reports table {table['name']!r} twice.")
        table_fields[table["name"]] = {field["name"] for field in table["fields"]}
        tables.append(table)
    tables.sort(key=lambda table: _sort_key(table["name"]))

    raw_associations = inventory.get("qk")
    associations_reported = isinstance(raw_associations, list)
    if raw_associations is None:
        raw_associations = []
    if not isinstance(raw_associations, list):
        raise QlikEngineError("GetTablesAndKeys.qk is not an association list.")
    associations, membership_gaps = _build_associations(raw_associations, table_fields)

    scope = _scope(transport, connection, layout_body, properties_body)
    return {
        "schemaVersion": SCHEMA_VERSION,
        "kind": MODEL_KIND,
        "app": _app_identity(app_id, layout_body, properties_body),
        "scope": scope,
        "tables": tables,
        "associations": associations,
        "unknowns": _unknowns(
            scope,
            associations_reported=associations_reported,
            association_membership_gaps=membership_gaps,
        ),
    }


async def read_model(
    doc: Document, *, transport: str, connection: str | None = None
) -> dict[str, Any]:
    """Capture the observed model through metadata calls only, then normalize it."""
    layout = await doc.get_app_layout()
    properties = await doc.get_app_properties()
    tables_and_keys = await doc.get_tables_and_keys()
    return build_model(
        doc.app_id,
        layout,
        properties,
        tables_and_keys,
        transport=transport,
        connection=connection,
    )
