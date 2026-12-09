"""The app inventory reports declarations, and refuses replies it cannot trust."""

from __future__ import annotations

from typing import Any

import pytest

from qlix.app_inventory import ENGINE_METHODS, read_inventory
from qlix.engine.client import Document, QlikEngineError, QlikSessionLimitError

APP = "c39c0215-afe5-4a05-ac44-92f3880cfbe8"
DOC_HANDLE = 42
LIST_HANDLE = 77

MASTER_LIST = {
    "qInfo": {"qId": "master-inventory"},
    "qDimensionList": {"qItems": [{"qInfo": {"qId": "dim-2"}}, {"qInfo": {"qId": "dim-1"}}]},
    "qMeasureList": {"qItems": [{"qInfo": {"qId": "meas-1"}}]},
    "qAppObjectList": {"qItems": []},
}

HANDLES = {"dim-1": 91, "dim-2": 92, "meas-1": 81}

PROPERTIES = {
    91: {
        "qInfo": {"qId": "dim-1", "qType": "dimension"},
        "qDim": {"qFieldDefs": ["[Region]"], "qFieldLabels": ["Region"], "qGrouping": "N"},
        "qMetaDef": {"title": "Region", "description": "Sales region", "tags": ["geo"]},
    },
    92: {
        "qInfo": {"qId": "dim-2", "qType": "dimension"},
        "qDim": {"qFieldDefs": ["[Year]"]},
    },
    81: {
        "qInfo": {"qId": "meas-1", "qType": "measure"},
        "qMeasure": {"qDef": "Sum(Sales)", "qLabel": "Sales"},
        "qMetaDef": {"title": "Total sales", "description": "In the app currency"},
    },
}

VARIABLES = [
    {"qName": "vSales", "qDefinition": "100", "qIsScriptCreated": True},
    {"qName": "vConfig", "qDefinition": "unrelated", "qIsConfig": True},
    {"qName": "vReserved", "qDefinition": "unrelated", "qIsReserved": True},
    {"qName": "vLater", "qDefinition": "'literal'"},
]


class Engine:
    """Scripted Engine channel: records every call and answers from a table."""

    def __init__(self, **overrides: Any) -> None:
        self.methods: list[str] = []
        self.replies: dict[str, Any] = {
            "GetObjects": {
                "qList": [
                    {"qInfo": {"qId": "sheet-b"}, "qMeta": {"title": "Second"}},
                    {"qInfo": {"qId": "sheet-a"}, "qMeta": None},
                ]
            },
            "CreateSessionObject": {"qReturn": {"qHandle": LIST_HANDLE}},
            "GetLayout": lambda _params, _handle: {"qLayout": MASTER_LIST},
            "DestroySessionObject": {"qSuccess": True},
            "GetDimension": lambda params, _handle: {"qReturn": {"qHandle": HANDLES[params[0]]}},
            "GetMeasure": lambda params, _handle: {"qReturn": {"qHandle": HANDLES[params[0]]}},
            "GetProperties": lambda _params, handle: PROPERTIES[handle],
            "GetVariables": {"qList": VARIABLES},
            **overrides,
        }

    async def rpc(self, handle, method, params=None, timeout_ms=None):
        self.methods.append(method)
        reply = self.replies.get(method)
        assert reply is not None, f"unexpected Engine call: {method}"
        return reply(params or [], handle) if callable(reply) else reply


async def read(engine: Engine) -> dict[str, Any]:
    return await read_inventory(
        engine, Document(engine, DOC_HANDLE, APP), transport="direct-certificate", connection="work"
    )


async def test_inventory_reports_sheets_masters_and_variables():
    engine = Engine()
    report = await read(engine)

    assert report["schemaVersion"] == 1
    assert report["kind"] == "qlix.app-inventory"
    assert report["app"] == {"id": APP}
    assert report["scope"] == {
        "transport": "direct-certificate",
        "connection": "work",
        "writes": "none",
        "rowData": "not_read",
        "variableValues": "not_evaluated",
        "objectProperties": "not_read",
        "visibility": "engine-visible-to-connected-identity",
        "engineMethods": list(ENGINE_METHODS),
    }
    assert report["counts"] == {"sheets": 2, "dimensions": 2, "measures": 1, "variables": 2}
    assert report["sheets"] == [
        {"id": "sheet-a", "title": None},
        {"id": "sheet-b", "title": "Second"},
    ]
    assert [row["id"] for row in report["dimensions"]] == ["dim-1", "dim-2"]
    assert report["dimensions"][0] == {
        "id": "dim-1",
        "title": "Region",
        "fieldDefs": ["[Region]"],
        "fieldLabels": ["Region"],
        "grouping": "N",
        "description": "Sales region",
        "tags": ["geo"],
    }
    assert report["dimensions"][1] == {
        "id": "dim-2",
        "title": None,
        "fieldDefs": ["[Year]"],
        "fieldLabels": [],
        "grouping": None,
        "description": None,
        "tags": [],
    }
    assert report["measures"] == [
        {
            "id": "meas-1",
            "title": "Total sales",
            "label": "Sales",
            "definition": "Sum(Sales)",
            "description": "In the app currency",
            "tags": [],
        }
    ]
    assert report["variables"] == [
        {"name": "vLater", "definition": "'literal'"},
        {"name": "vSales", "definition": "100", "scriptCreated": True},
    ]
    assert len(report["unknowns"]) == 3


async def test_refused_master_list_layout_never_uses_the_dead_session_for_cleanup():
    def refuse(_params, _handle):
        raise QlikSessionLimitError("session refused")

    engine = Engine(GetLayout=refuse)
    with pytest.raises(QlikSessionLimitError):
        await Document(engine, DOC_HANDLE, APP).list_master_ids()
    assert engine.methods == ["CreateSessionObject", "GetLayout"]


async def test_master_list_still_requires_acknowledged_cleanup_on_a_usable_session():
    engine = Engine(DestroySessionObject={"qSuccess": False})
    with pytest.raises(QlikEngineError, match="confirm cleanup"):
        await Document(engine, DOC_HANDLE, APP).list_master_ids()
    assert engine.methods.count("DestroySessionObject") == 1


async def test_inventory_calls_only_the_declared_methods():
    engine = Engine()
    await read(engine)

    assert set(engine.methods) == set(ENGINE_METHODS)
    # One master snapshot: a dimension and a measure can never come from two reads.
    assert engine.methods.count("CreateSessionObject") == 1
    assert engine.methods.count("GetVariables") == 1


async def test_an_app_with_no_masters_or_variables_reports_empty_lists():
    empty = Engine(
        GetObjects={"qList": []},
        GetLayout=lambda _params, _handle: {
            "qLayout": {
                "qInfo": {"qId": "master-inventory"},
                "qDimensionList": {"qItems": []},
                "qMeasureList": {"qItems": []},
                "qAppObjectList": {"qItems": []},
            }
        },
        GetVariables={"qList": []},
    )
    report = await read(empty)

    assert report["counts"] == {"sheets": 0, "dimensions": 0, "measures": 0, "variables": 0}
    assert [report[key] for key in ("sheets", "dimensions", "measures", "variables")] == [
        [],
        [],
        [],
        [],
    ]
    # An empty app reads no master at all, so no master property read happens.
    assert set(empty.methods) < set(ENGINE_METHODS)
    assert not {"GetDimension", "GetMeasure", "GetProperties"} & set(empty.methods)


async def test_a_misidentified_master_is_refused():
    engine = Engine(
        GetProperties=lambda _params, handle: (
            {
                "qInfo": {"qId": "dim-1", "qType": "measure"},
                "qDim": {"qFieldDefs": ["[Region]"]},
            }
            if handle == 91
            else PROPERTIES[handle]
        )
    )
    with pytest.raises(QlikEngineError, match="properties disagree"):
        await read(engine)


async def test_a_master_without_a_definition_is_refused():
    engine = Engine(
        GetProperties=lambda _params, handle: (
            {"qInfo": {"qId": "dim-1", "qType": "dimension"}}
            if handle == 91
            else PROPERTIES[handle]
        )
    )
    with pytest.raises(QlikEngineError, match="has no definition"):
        await read(engine)


async def test_a_definition_of_the_wrong_type_is_refused():
    engine = Engine(
        GetProperties=lambda _params, handle: (
            {
                "qInfo": {"qId": "meas-1", "qType": "measure"},
                "qMeasure": {"qDef": 7},
            }
            if handle == 81
            else PROPERTIES[handle]
        )
    )
    with pytest.raises(QlikEngineError, match="Master measure definition is not a string"):
        await read(engine)


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        ({}, "did not return a variable inventory"),
        ({"qList": ["not-an-entry"]}, "invalid variable entry"),
        (
            {"qList": [{"qName": "v", "qDefinition": 1}]},
            "missing or ambiguous definition",
        ),
        (
            {"qList": [{"qName": " ", "qDefinition": "1"}]},
            "missing or ambiguous definition",
        ),
        (
            {
                "qList": [
                    {"qName": "v", "qDefinition": "1"},
                    {"qName": "v", "qDefinition": "2"},
                ]
            },
            "missing or ambiguous definition",
        ),
        (
            {"qList": [{"qName": "v", "qDefinition": "1", "qIsReserved": "yes"}]},
            "invalid variable classification",
        ),
    ],
)
async def test_an_untrustworthy_variable_inventory_is_refused(reply, message):
    with pytest.raises(QlikEngineError, match=message):
        await read(Engine(GetVariables=reply))


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        ({"qList": [{"qInfo": {}}]}, "missing or duplicate sheet ID"),
        (
            {"qList": [{"qInfo": {"qId": "s"}}, {"qInfo": {"qId": "s"}}]},
            "missing or duplicate sheet ID",
        ),
        ({"qList": [{"qInfo": {"qId": "s"}, "qMeta": {"title": 3}}]}, "Sheet title"),
        ({"qList": {"qInfo": {"qId": "s"}}}, "did not return a sheet list"),
    ],
)
async def test_an_untrustworthy_sheet_list_is_refused(reply, message):
    with pytest.raises(QlikEngineError, match=message):
        await read(Engine(GetObjects=reply))
