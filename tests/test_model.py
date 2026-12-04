"""Unit tests for the metadata-only observed model (QLX-04)."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from qlix.engine.client import QlikEngineError
from qlix.model import build_model, read_model

APP = "c39c0215-afe5-4a05-ac44-92f3880cfbe8"


def layout(**overrides: Any) -> dict[str, Any]:
    return {
        "qTitle": "Demo app",
        "qLastReloadTime": "2026-01-02T03:04:05.000Z",
        "qHasData": True,
        "qReadOnly": False,
        "qIsSessionApp": False,
        "qIsOpenedWithoutData": False,
        "qUsage": "ANALYTICS",
        **overrides,
    }


def properties(**overrides: Any) -> dict[str, Any]:
    return {"qHasSectionAccess": False, **overrides}


def field(name: str, **overrides: Any) -> dict[str, Any]:
    return {"qName": name, **overrides}


def table(name: str, fields: list[dict[str, Any]], **overrides: Any) -> dict[str, Any]:
    return {"qName": name, "qFields": fields, **overrides}


def inventory(
    tables: list[dict[str, Any]], associations: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    result: dict[str, Any] = {"qtr": tables}
    if associations is not None:
        result["qk"] = associations
    return result


def demo_inventory() -> dict[str, Any]:
    return inventory(
        [
            table(
                "Orders",
                [
                    field("OrderID", qKeyType="PRIMARY_KEY", qOriginalFields=["OrderID"]),
                    field("CustomerID", qKeyType="NOT_KEY"),
                    field("Region"),
                ],
                qNoOfRows=1200,
            ),
            table(
                "Customers",
                [
                    field("CustomerID", qKeyType="PRIMARY_KEY"),
                    field("Region"),
                ],
                qNoOfRows=300,
            ),
        ],
        [{"qKeyFields": ["CustomerID"], "qTables": ["Orders", "Customers"]}],
    )


def build(
    tables_and_keys: dict[str, Any] | None = None,
    *,
    app_layout: dict[str, Any] | None = None,
    app_properties: dict[str, Any] | None = None,
    transport: str = "broker",
    connection: str | None = "work",
) -> dict[str, Any]:
    return build_model(
        APP,
        layout() if app_layout is None else app_layout,
        properties() if app_properties is None else app_properties,
        demo_inventory() if tables_and_keys is None else tables_and_keys,
        transport=transport,
        connection=connection,
    )


def topics(model: dict[str, Any]) -> list[str]:
    return [item["topic"] for item in model["unknowns"]]


def test_preserves_table_membership_and_reported_associations() -> None:
    model = build()

    assert model["schemaVersion"] == 1
    assert model["kind"] == "qlix.model"
    assert model["app"] == {
        "id": APP,
        "title": "Demo app",
        "lastReloadTime": "2026-01-02T03:04:05.000Z",
        "hasData": True,
        "readOnly": False,
        "isSessionApp": False,
        "openedWithoutData": False,
        "usage": "ANALYTICS",
    }
    assert model["scope"]["transport"] == "broker"
    assert model["scope"]["connection"] == "work"
    assert model["scope"]["writes"] == "none"
    assert model["scope"]["rowData"] == "not_read"
    assert model["scope"]["engineMethods"] == [
        "GetAppLayout",
        "GetAppProperties",
        "GetTablesAndKeys",
    ]

    assert [item["name"] for item in model["tables"]] == ["Customers", "Orders"]
    customers, orders = model["tables"]
    assert customers["id"] == "table:Customers"
    assert customers["rowCount"] == 300
    assert [item["name"] for item in customers["fields"]] == ["CustomerID", "Region"]
    assert [item["name"] for item in orders["fields"]] == [
        "CustomerID",
        "OrderID",
        "Region",
    ]

    # The same field name stays a member of each table with its own identifier.
    customer_key = customers["fields"][0]
    order_key = orders["fields"][0]
    assert customer_key["id"] == "field:Customers/CustomerID"
    assert order_key["id"] == "field:Orders/CustomerID"
    assert customer_key["keyType"] == "PRIMARY_KEY"
    assert order_key["keyType"] == "NOT_KEY"
    assert order_key["dataType"] == "unknown"
    assert orders["fields"][1]["originalFields"] == ["OrderID"]

    assert model["associations"] == [
        {
            "id": "association:CustomerID",
            "keyFields": ["CustomerID"],
            "tables": ["Customers", "Orders"],
            "source": "GetTablesAndKeys.qk",
            "cardinality": "unknown",
            "direction": "unknown",
            "members": [
                {
                    "table": "Customers",
                    "tableId": "table:Customers",
                    "fieldIds": ["field:Customers/CustomerID"],
                    "unlistedKeyFields": [],
                },
                {
                    "table": "Orders",
                    "tableId": "table:Orders",
                    "fieldIds": ["field:Orders/CustomerID"],
                    "unlistedKeyFields": [],
                },
            ],
        }
    ]


def test_does_not_infer_associations_from_shared_field_names() -> None:
    # Region is a member of both tables but the Engine did not report it as a key.
    model = build()
    assert [item["keyFields"] for item in model["associations"]] == [["CustomerID"]]


def test_composite_association_stays_one_group() -> None:
    tables_and_keys = inventory(
        [
            table("A", [field("K1"), field("K2")]),
            table("B", [field("K1"), field("K2")]),
        ],
        [{"qKeyFields": ["K2", "K1"], "qTables": ["B", "A"]}],
    )
    model = build(tables_and_keys)
    association = model["associations"][0]
    assert association["keyFields"] == ["K2", "K1"]
    assert association["tables"] == ["A", "B"]
    assert association["id"] == "association:K1/K2"
    assert association["members"] == [
        {
            "table": "A",
            "tableId": "table:A",
            "fieldIds": ["field:A/K2", "field:A/K1"],
            "unlistedKeyFields": [],
        },
        {
            "table": "B",
            "tableId": "table:B",
            "fieldIds": ["field:B/K2", "field:B/K1"],
            "unlistedKeyFields": [],
        },
    ]


def test_absent_qk_is_an_explicit_unknown() -> None:
    model = build(inventory([table("Orders", [field("OrderID")])]))
    assert model["associations"] == []
    assert "associations.reported" in topics(model)
    assert "association.cardinality" in topics(model)
    assert "association.direction" in topics(model)


def test_reported_visibility_and_section_access() -> None:
    model = build(
        app_layout=layout(published=True, publishTime="2026-01-03T00:00:00.000Z"),
        app_properties=properties(qHasSectionAccess=True),
    )
    assert model["scope"]["visibility"] == {
        "published": True,
        "publishTime": "2026-01-03T00:00:00.000Z",
        "source": "GetAppLayout",
    }
    assert model["scope"]["sectionAccess"] == {
        "configured": True,
        "reducedBySectionAccess": None,
    }
    assert "app.visibility" not in topics(model)
    assert "app.sectionAccess" not in topics(model)
    assert "app.modelReduction" in topics(model)


def test_unreported_visibility_and_section_access_are_unknown() -> None:
    model = build(
        app_layout={
            "qTitle": "Demo app",
            "qHasData": None,
        },
        app_properties={},
    )
    assert model["scope"]["visibility"] == {
        "published": None,
        "publishTime": None,
        "source": None,
    }
    assert model["scope"]["sectionAccess"] == {
        "configured": None,
        "reducedBySectionAccess": None,
    }
    assert "app.visibility" in topics(model)
    assert "app.sectionAccess" in topics(model)


def test_configured_section_access_false_is_not_reported_as_reduction() -> None:
    model = build(app_properties=properties(qHasSectionAccess=False))
    assert model["scope"]["sectionAccess"] == {
        "configured": False,
        "reducedBySectionAccess": False,
    }
    assert "app.modelReduction" not in topics(model)
    assert "app.sectionAccess" not in topics(model)


def test_publish_time_without_published_state_stays_explicit() -> None:
    model = build(app_layout=layout(publishTime="2026-01-03T00:00:00.000Z"))
    assert model["scope"]["visibility"] == {
        "published": None,
        "publishTime": "2026-01-03T00:00:00.000Z",
        "source": "GetAppLayout",
    }
    assert "app.visibility" in topics(model)


def test_table_flags_and_field_flags_are_reported_verbatim() -> None:
    tables_and_keys = inventory(
        [
            table(
                "Synthetic",
                [
                    field(
                        "K",
                        qIsSynthetic=True,
                        qPresent=True,
                        qIsFieldOnTheFly=True,
                        qTags=["key", "text"],
                        qComment="synthetic key",
                        qReadableName="Key",
                        qDerivedFields=[
                            {"qDefinitionName": "B", "qActive": True, "qTags": ["x"]},
                            {"qDefinitionName": "A", "qActive": False},
                        ],
                    )
                ],
                qIsSynthetic=True,
                qIsDirectDiscovery=True,
                qLoose=True,
                qTableTags=["synthetic"],
                qComment="table comment",
            )
        ],
        [],
    )
    model = build(tables_and_keys)
    table_row = model["tables"][0]
    assert table_row["isSynthetic"] is True
    assert table_row["isDirectDiscovery"] is True
    assert table_row["isLoose"] is True
    assert table_row["tags"] == ["synthetic"]
    assert table_row["comment"] == "table comment"
    assert table_row["rowCount"] is None
    field_row = table_row["fields"][0]
    assert field_row["isSynthetic"] is True
    assert field_row["present"] is True
    assert field_row["isFieldOnTheFly"] is True
    assert field_row["tags"] == ["key", "text"]
    assert field_row["comment"] == "synthetic key"
    assert field_row["readableName"] == "Key"
    assert [item["definitionName"] for item in field_row["derivedFields"]] == ["A", "B"]


def test_identifiers_remain_unique_for_separator_names() -> None:
    tables_and_keys = inventory(
        [
            table("A.B", [field("C")]),
            table("A", [field("B.C")]),
            table("x/y", [field("f")]),
            table("x%2Fy", [field("f")]),
            table("line\nbreak", [field("f")]),
        ]
    )
    model = build(tables_and_keys)
    table_ids = [item["id"] for item in model["tables"]]
    assert len(table_ids) == len(set(table_ids))
    assert "table:x%2Fy" in table_ids
    assert "table:x%252Fy" in table_ids
    assert "table:line%0Abreak" in table_ids
    field_ids = [item["fields"][0]["id"] for item in model["tables"]]
    assert len(field_ids) == len(set(field_ids))


def test_output_is_deterministic_for_reordered_engine_replies() -> None:
    first = demo_inventory()
    second = copy.deepcopy(first)
    second["qtr"].reverse()
    for table_row in second["qtr"]:
        table_row["qFields"].reverse()
    second["qk"][0]["qTables"].reverse()

    assert json.dumps(build(first), sort_keys=False) == json.dumps(build(second), sort_keys=False)


def test_scope_reports_the_transport_that_was_used() -> None:
    direct = build(transport="direct-certificate", connection=None)
    assert direct["scope"]["transport"] == "direct-certificate"
    assert direct["scope"]["connection"] is None


def test_unknowns_are_sorted_and_explain_their_topic() -> None:
    model = build()
    assert topics(model) == [
        "app.visibility",
        "association.cardinality",
        "association.direction",
        "field.dataType",
        "keys.verified",
    ]
    assert all(item["reason"] for item in model["unknowns"])


@pytest.mark.parametrize(
    ("tables_and_keys", "message"),
    [
        (
            inventory([table("T", [field("F")]), table("T", [field("G")])]),
            "reports table 'T' twice",
        ),
        (
            inventory([table("T", [field("F"), field("F")])]),
            "reports field 'F' twice",
        ),
        (
            inventory(
                [table("T", [field("F")])],
                [{"qKeyFields": ["F"], "qTables": ["T", "Missing"]}],
            ),
            "does not report",
        ),
        (
            inventory([table("T", [field("F")])], [{"qKeyFields": [], "qTables": ["T"]}]),
            "qKeyFields is not a non-empty list",
        ),
        (
            inventory([table("T", [field("F")])], [{"qKeyFields": ["F"], "qTables": []}]),
            "qTables is not a non-empty list",
        ),
        (
            inventory(
                [table("T", [field("F")])],
                [
                    {"qKeyFields": ["F"], "qTables": ["T"]},
                    {"qKeyFields": ["F"], "qTables": ["T"]},
                ],
            ),
            "repeats the association",
        ),
        (
            inventory([table("T", [field("F", qIsSynthetic="yes")])]),
            "qIsSynthetic is not a boolean",
        ),
        (
            inventory([table("T", [field("F", qTags="tag")])]),
            "qTags is not a list of strings",
        ),
        (
            inventory([table("T", [field("F")], qNoOfRows=True)]),
            "qNoOfRows is not an integer",
        ),
        (
            inventory([{"qName": "T"}]),
            "qFields is not a list",
        ),
        (
            inventory([table("", [field("F")])]),
            "qName is not a non-empty name",
        ),
        (
            {"qtr": "tables"},
            "qtr is not a list",
        ),
        (
            {"qtr": [table("T", [field("F")])], "qk": {}},
            "qk is not an association list",
        ),
    ],
)
def test_malformed_engine_metadata_is_refused(
    tables_and_keys: dict[str, Any], message: str
) -> None:
    with pytest.raises(QlikEngineError, match=message):
        build(tables_and_keys)


def test_non_object_app_metadata_is_refused() -> None:
    with pytest.raises(QlikEngineError, match="GetAppLayout.qLayout is not a JSON object"):
        build_model(APP, [], {}, demo_inventory(), transport="broker")
    with pytest.raises(QlikEngineError, match="GetAppProperties.qProp is not a JSON object"):
        build_model(APP, {}, [], demo_inventory(), transport="broker")


def test_unknown_transport_and_empty_app_id_are_programmer_errors() -> None:
    with pytest.raises(ValueError, match="Unsupported transport"):
        build(transport="qrs")
    with pytest.raises(ValueError, match="app_id"):
        build_model("", layout(), properties(), demo_inventory(), transport="broker")


class FakeDocument:
    """Stand-in document that records the metadata calls the view is allowed to make."""

    def __init__(
        self,
        *,
        app_id: str = APP,
        app_layout: dict[str, Any] | None = None,
        app_properties: dict[str, Any] | None = None,
        tables_and_keys: dict[str, Any] | None = None,
        failure: Exception | None = None,
    ) -> None:
        self.app_id = app_id
        self.layout = layout() if app_layout is None else app_layout
        self.properties = properties() if app_properties is None else app_properties
        self.tables = demo_inventory() if tables_and_keys is None else tables_and_keys
        self.failure = failure
        self.calls: list[str] = []

    async def get_app_layout(self) -> dict[str, Any]:
        self.calls.append("GetAppLayout")
        return self.layout

    async def get_app_properties(self) -> dict[str, Any]:
        self.calls.append("GetAppProperties")
        return self.properties

    async def get_tables_and_keys(self) -> dict[str, Any]:
        self.calls.append("GetTablesAndKeys")
        if self.failure is not None:
            raise self.failure
        return self.tables


async def test_read_model_calls_only_the_three_metadata_methods() -> None:
    doc = FakeDocument()
    model = await read_model(doc, transport="broker", connection="work")
    assert doc.calls == ["GetAppLayout", "GetAppProperties", "GetTablesAndKeys"]
    assert model["app"]["id"] == APP
    assert model["scope"]["engineMethods"] == doc.calls


async def test_read_model_propagates_engine_errors() -> None:
    doc = FakeDocument(failure=QlikEngineError("GetTablesAndKeys failed: denied"))
    with pytest.raises(QlikEngineError, match="denied"):
        await read_model(doc, transport="broker")


def test_null_property_does_not_erase_reported_visibility() -> None:
    model = build(
        app_layout=layout(published=True),
        app_properties=properties(published=None),
    )
    assert model["scope"]["visibility"] == {
        "published": True,
        "publishTime": None,
        "source": "GetAppLayout",
    }


def test_reported_unpublished_state_is_not_an_unknown() -> None:
    model = build(app_layout=layout(published=False))
    assert model["scope"]["visibility"] == {
        "published": False,
        "publishTime": None,
        "source": "GetAppLayout",
    }
    assert "app.visibility" not in topics(model)


def test_empty_reported_association_list_is_established() -> None:
    model = build(inventory([table("T", [field("F")])], []))
    assert model["associations"] == []
    assert "associations.reported" not in topics(model)


def test_uncorroborated_association_membership_is_reported_not_refused() -> None:
    # Synthetic-key metadata can name a key field that a referenced table does not
    # list; the association is kept as reported and the gap is explicit.
    tables_and_keys = inventory(
        [table("Syn", [field("$Syn")]), table("Src", [field("Other")])],
        [{"qKeyFields": ["$Syn"], "qTables": ["Syn", "Src"]}],
    )
    model = build(tables_and_keys)
    assert model["associations"][0]["keyFields"] == ["$Syn"]
    assert model["associations"][0]["tables"] == ["Src", "Syn"]
    assert model["associations"][0]["members"] == [
        {"table": "Src", "tableId": "table:Src", "fieldIds": [], "unlistedKeyFields": ["$Syn"]},
        {
            "table": "Syn",
            "tableId": "table:Syn",
            "fieldIds": ["field:Syn/$Syn"],
            "unlistedKeyFields": [],
        },
    ]
    assert "association.membership" in topics(model)


def test_json_contract_key_sets_are_stable() -> None:
    model = build()
    assert set(model) == {
        "schemaVersion",
        "kind",
        "app",
        "scope",
        "tables",
        "associations",
        "unknowns",
    }
    assert set(model["app"]) == {
        "id",
        "title",
        "lastReloadTime",
        "hasData",
        "readOnly",
        "isSessionApp",
        "openedWithoutData",
        "usage",
    }
    assert set(model["scope"]) == {
        "transport",
        "connection",
        "writes",
        "rowData",
        "engineMethods",
        "visibility",
        "sectionAccess",
    }
    assert set(model["scope"]["visibility"]) == {"published", "publishTime", "source"}
    assert set(model["scope"]["sectionAccess"]) == {"configured", "reducedBySectionAccess"}
    assert set(model["tables"][0]) == {
        "id",
        "name",
        "isSynthetic",
        "isLoose",
        "isDirectDiscovery",
        "rowCount",
        "comment",
        "tags",
        "fields",
    }
    assert set(model["tables"][0]["fields"][0]) == {
        "id",
        "name",
        "originalFields",
        "present",
        "isSynthetic",
        "isFieldOnTheFly",
        "keyType",
        "comment",
        "tags",
        "readableName",
        "dataType",
        "derivedFields",
    }
    assert set(model["associations"][0]) == {
        "id",
        "keyFields",
        "tables",
        "source",
        "cardinality",
        "direction",
        "members",
    }
    assert set(model["associations"][0]["members"][0]) == {
        "table",
        "tableId",
        "fieldIds",
        "unlistedKeyFields",
    }
    assert set(model["unknowns"][0]) == {"topic", "reason"}


def test_empty_app_model_is_valid_and_serializable() -> None:
    model = build(
        inventory([], []),
        app_layout=layout(qHasData=False),
    )
    assert model["tables"] == []
    assert model["associations"] == []
    assert model["app"]["hasData"] is False
    assert "associations.reported" not in topics(model)
    assert json.loads(json.dumps(model)) == model


def test_model_json_round_trips_without_loss() -> None:
    model = build()
    assert json.loads(json.dumps(model, ensure_ascii=False)) == model
