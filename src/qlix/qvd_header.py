"""Read the XML header of a QVD file without decoding its records.

A QVD starts with a UTF-8 XML header, separated from the binary sections by a
line break and a NUL byte. The header names each field and says how Qlik
interprets it (``$numeric``, ``$timestamp``, ``NumberFormat/Type``), which is
enough to tell a linter that a field is already numeric or date-typed.

Only a bounded prefix is read, and only the header is parsed. Nothing
here contacts Qlik or validates the binary section.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal, cast, get_args

FieldType = Literal["numeric", "date", "timestamp", "time", "interval", "text", "unknown"]
EvidenceKind = Literal["qvd-xml-header", "qvd-schema-json"]

MAX_HEADER_BYTES = 8 * 1024 * 1024
MAX_SCHEMA_BYTES = MAX_HEADER_BYTES
_HEADER_CHUNK_BYTES = 64 * 1024
_SCHEMA_KIND = "qlix/qvd-schema"
_FIELD_TYPES = frozenset(get_args(FieldType))

_DATE_TAGS: dict[str, FieldType] = {
    "$date": "date",
    "$timestamp": "timestamp",
    "$time": "time",
    "$interval": "interval",
}
_NUMERIC_TAGS = {"$numeric", "$integer", "$real", "$double", "$money"}
_TEXT_TAGS = {"$text", "$ascii"}
_NUMBER_FORMAT_TYPES: dict[str, FieldType] = {
    "INTEGER": "numeric",
    "REAL": "numeric",
    "FIX": "numeric",
    "MONEY": "numeric",
    "DATE": "date",
    "TIMESTAMP": "timestamp",
    "TIME": "time",
    "INTERVAL": "interval",
    "ASCII": "text",
    "UNKNOWN": "unknown",
}


class QvdHeaderError(ValueError):
    """Raised when a file is not a QVD or its header cannot be read."""


@dataclass(frozen=True)
class QvdField:
    """One field declared by a QVD header."""

    name: str
    type: FieldType


@dataclass(frozen=True)
class QvdHeader:
    """The table metadata qlix uses, without records or symbol tables."""

    table_name: str | None
    records: int | None
    fields: tuple[QvdField, ...]
    evidence_kind: EvidenceKind
    evidence_sha256: str

    def field_type(self, name: str) -> FieldType | None:
        """Return the type of a field using its exact Qlik name."""
        for field in self.fields:
            if field.name == name:
                return field.type
        return None


def _header_end(data: bytes) -> int:
    index = data.find(b"\x00")
    if index < 0:
        raise QvdHeaderError("QVD header terminator not found.")
    return index


def _field_type(tags: list[str], number_format: str | None) -> FieldType:
    lowered = {tag.strip().lower() for tag in tags}
    if lowered & _TEXT_TAGS and lowered & (_NUMERIC_TAGS | _DATE_TAGS.keys()):
        return "unknown"
    for tag, field_type in _DATE_TAGS.items():
        if tag in lowered:
            return field_type
    mapped = _NUMBER_FORMAT_TYPES.get(number_format.strip().upper()) if number_format else None
    if mapped in {"date", "timestamp", "time", "interval"}:
        return mapped
    if lowered & _NUMERIC_TAGS:
        return "numeric"
    if lowered & _TEXT_TAGS:
        return "text"
    return mapped if mapped is not None else "unknown"


def parse_qvd_header(data: bytes) -> QvdHeader:
    """Parse already-read header bytes."""
    end = _header_end(data)
    xml = data[:end]
    if b"<!DOCTYPE" in xml or b"<!ENTITY" in xml:
        raise QvdHeaderError("QVD header must not declare XML entities or a DTD.")
    try:
        root = ET.fromstring(xml.decode("utf-8-sig"))
    except (UnicodeDecodeError, ET.ParseError) as exc:
        raise QvdHeaderError("QVD header is not valid UTF-8 XML.") from exc
    if root.tag != "QvdTableHeader":
        raise QvdHeaderError("Unexpected QVD header root.")
    fields: list[QvdField] = []
    names: set[str] = set()
    for element in root.findall("./Fields/QvdFieldHeader"):
        name = element.findtext("FieldName") or ""
        if not name.strip():
            raise QvdHeaderError("QVD header declares a field without a name.")
        if name in names:
            raise QvdHeaderError("QVD header declares a duplicate field name.")
        names.add(name)
        tags = [
            (tag.text or "").strip()
            for tag in element.findall("./Tags/String")
            if (tag.text or "").strip()
        ]
        number_format = element.findtext("./NumberFormat/Type")
        fields.append(QvdField(name=name, type=_field_type(tags, number_format)))
    if not fields:
        raise QvdHeaderError("QVD header declares no fields.")
    table_name = (root.findtext("TableName") or "").strip() or None
    records_text = (root.findtext("NoOfRecords") or "").strip()
    records = (
        int(records_text)
        if records_text.isascii() and records_text.isdecimal() and len(records_text) <= 20
        else None
    )
    return QvdHeader(
        table_name=table_name,
        records=records,
        fields=tuple(fields),
        evidence_kind="qvd-xml-header",
        evidence_sha256=sha256(xml).hexdigest(),
    )


def read_qvd_header(path: Path, *, max_bytes: int = MAX_HEADER_BYTES) -> QvdHeader:
    """Parse the XML header from at most ``max_bytes`` bytes of ``path``.

    Bytes are read in bounded chunks and reading stops with the first chunk that
    contains the header terminator, so an ordinary header costs one small read
    instead of the whole budget. The final read may include a tail of the block
    that follows the terminator; the binary sections are never parsed.
    """
    if max_bytes <= 0:
        raise QvdHeaderError("QVD header byte budget must be positive.")
    prefix = bytearray()
    remaining = max_bytes
    try:
        # Unbuffered, so a buffered reader cannot fetch past the caller's budget.
        with path.open("rb", buffering=0) as source:
            while remaining > 0:
                chunk = source.read(min(remaining, _HEADER_CHUNK_BYTES))
                if not chunk:
                    break
                remaining -= len(chunk)
                end = chunk.find(b"\x00")
                if end >= 0:
                    prefix += chunk[: end + 1]
                    break
                prefix += chunk
    except OSError as exc:
        raise QvdHeaderError(f"Cannot read QVD {path}: {exc}") from exc
    return parse_qvd_header(bytes(prefix))


def qvd_schema_payload(header: QvdHeader) -> dict[str, Any]:
    """Export only the metadata needed to replay static type checks."""
    return {
        "schemaVersion": 1,
        "kind": _SCHEMA_KIND,
        "fields": [{"name": field.name, "type": field.type} for field in header.fields],
    }


def read_qvd_schema(path: Path) -> QvdHeader:
    """Load a strict, versioned schema snapshot as local type evidence."""
    from .dsl.planner import PlanningError, decode_plan_json

    if not path.is_file():
        raise QvdHeaderError("QVD schema must be a local regular file.")
    with path.open("rb") as source:
        data = source.read(MAX_SCHEMA_BYTES + 1)
    if len(data) > MAX_SCHEMA_BYTES:
        raise QvdHeaderError("QVD schema exceeds the metadata size limit.")
    try:
        payload = decode_plan_json(data.decode("utf-8"), label="QVD schema")
    except (UnicodeDecodeError, PlanningError) as exc:
        raise QvdHeaderError("QVD schema is not strict UTF-8 JSON.") from exc
    if (
        not isinstance(payload, dict)
        or payload.keys() != {"schemaVersion", "kind", "fields"}
        or type(payload["schemaVersion"]) is not int
        or payload["schemaVersion"] != 1
        or payload["kind"] != _SCHEMA_KIND
        or not isinstance(payload["fields"], list)
        or not payload["fields"]
    ):
        raise QvdHeaderError("Expected a qlix/qvd-schema version 1 with nonempty fields.")
    names: set[str] = set()
    fields: list[QvdField] = []
    for item in payload["fields"]:
        if not isinstance(item, dict) or item.keys() != {"name", "type"}:
            raise QvdHeaderError("QVD schema has an invalid field entry.")
        name, field_type = item["name"], item["type"]
        if (
            not isinstance(name, str)
            or not name.strip()
            or "\x00" in name
            or any("\ud800" <= char <= "\udfff" for char in name)
            or name in names
            or not isinstance(field_type, str)
            or field_type not in _FIELD_TYPES
        ):
            raise QvdHeaderError("QVD schema has an invalid or duplicate field.")
        names.add(name)
        fields.append(QvdField(name, cast(FieldType, field_type)))
    return QvdHeader(
        table_name=None,
        records=None,
        fields=tuple(fields),
        evidence_kind="qvd-schema-json",
        evidence_sha256=sha256(data).hexdigest(),
    )
