"""Handle probes must distinguish missing objects from an indeterminate Engine reply."""

from unittest.mock import AsyncMock

import pytest

from qlix.engine.client import (
    Document,
    EngineSession,
    QlikEngineError,
    QlikSessionLimitError,
    is_not_found_error,
)


@pytest.mark.parametrize(
    ("lookup", "method"),
    [
        ("variable_exists", "GetVariableByName"),
        ("field_exists", "GetField"),
        ("bookmark_exists", "GetBookmark"),
    ],
)
@pytest.mark.parametrize(
    ("reply", "verdict"),
    [
        ({"qReturn": {"qHandle": 8}}, True),
        ({"qReturn": None}, False),
        # The Engine's missing-object reference; Qlik's client reports it as not found.
        ({"qReturn": {"qType": None, "qHandle": None}}, False),
        ({"qReturn": {"qType": None, "qHandle": None, "qGenericType": ""}}, False),
        ({"qReturn": {"qType": "GenericVariable", "qHandle": None}}, None),
        ({"qReturn": {"qType": None, "qHandle": None, "qGenericId": "PRIVATE_ID"}}, None),
        ({"qReturn": {"qType": None, "qHandle": None, "qError": "PRIVATE_VALUE"}}, None),
        (None, None),
        ({}, None),
        ({"qReturn": {}}, None),
        ({"qReturn": []}, None),
        ({"qReturn": {"qHandle": None}}, None),
        ({"qReturn": {"qHandle": True}}, None),
        ({"qReturn": {"qHandle": 1.0}}, None),
        ({"qReturn": {"qHandle": "PRIVATE_VALUE"}}, None),
        ({"qReturn": {"qHandle": 0}}, None),
        ({"qReturn": {"qHandle": -1}}, None),
        ({"qReturn": {"qHandle": 7}}, None),  # The document itself is not the requested object.
        ({"qReturn": {"qHandle": 8, "qType": "Doc"}}, None),
        ({"qReturn": {"qHandle": 8, "qError": "PRIVATE_VALUE"}}, None),
        ({"qReturn": None, "qSuccess": False}, None),
        ({"qReturn": {"qHandle": 8}, "qSuccess": False}, None),
    ],
)
async def test_lookup_result(lookup, method, reply, verdict):
    session = AsyncMock(spec=EngineSession)
    session.rpc.return_value = reply
    doc = Document(session, 7, "app")
    call = getattr(doc, lookup)("PRIVATE_NAME")
    if verdict is None:
        with pytest.raises(QlikEngineError, match=method) as failure:
            await call
        assert "PRIVATE_" not in str(failure.value)
    else:
        assert (await call) is verdict
    session.rpc.assert_awaited_once_with(7, method, ["PRIVATE_NAME"])


@pytest.mark.parametrize(
    ("lookup", "kind"),
    [
        ("field_exists", "Field"),
        ("variable_exists", "GenericVariable"),
        ("bookmark_exists", "GenericBookmark"),
    ],
)
async def test_lookup_accepts_a_typed_object_reference(lookup, kind):
    session = AsyncMock(spec=EngineSession)
    ref = {"qType": kind, "qHandle": 8, "qGenericId": "object-id", "qGenericType": "subtype"}
    session.rpc.return_value = {"qReturn": ref}
    probe = getattr(Document(session, 7, "app"), lookup)
    if lookup == "bookmark_exists":
        with pytest.raises(QlikEngineError):
            await probe("other-id")
        assert await probe("object-id")
    else:
        assert await probe("name")  # A variable name is not its generic ID.


def test_standalone_not_found_check_recognizes_exact_wrapped_master_diagnostic():
    assert is_not_found_error(QlikEngineError("GetMeasure failed: Measure not found."))
    assert not is_not_found_error(QlikEngineError("GetField failed: Measure not found."))


@pytest.mark.parametrize(
    ("error", "absent"),
    [
        (QlikEngineError("Object not found"), True),
        (QlikEngineError("Qlik Engine RPC error (code 27): LOCERR_GENERIC_OBJECT_NOT_FOUND"), True),
        (QlikEngineError("Object not found or access denied: PRIVATE_NAME"), False),
        (QlikEngineError("Permission check failed: Object not found"), False),
        (QlikEngineError("Qlik Engine RPC error (code 1001): Object not found"), False),
        (QlikEngineError("Engine rejected the RPC (code 27)."), False),
        (QlikSessionLimitError("Object not found"), False),
    ],
)
async def test_lookup_errors_through_the_session_wrapper(error, absent):
    transport = AsyncMock()
    error.detail = "PRIVATE_DIAGNOSTIC_BODY"
    transport.rpc.side_effect = error
    async with EngineSession(transport, "wss://example.invalid/app/test") as session:
        doc = Document(session, 7, "app")
        if absent:
            assert not await doc.variable_exists("name")
        else:
            with pytest.raises(type(error)) as failure:
                await doc.variable_exists("name")
            assert "PRIVATE_" not in str(failure.value)
            assert type(failure.value) is type(error)
            assert failure.value.detail == error.detail
    transport.rpc.assert_awaited_once_with(7, "GetVariableByName", ["name"], None)
