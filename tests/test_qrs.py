from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from qlik_ctl.engine import qrs
from qlik_ctl.engine.client import QlikApiError

APP = "00000000-0000-0000-0000-000000000001"
OTHER = "00000000-0000-0000-0000-000000000002"
BASE = "https://example.invalid/proxy"


async def test_qrs_app_list_uses_virtual_proxy_and_projects_only_metadata(monkeypatch):
    page = object()
    request = AsyncMock(
        return_value=[
            {"id": APP, "name": "Zeta", "owner": "omit here"},
            {"id": OTHER, "name": "alpha"},
        ]
    )
    monkeypatch.setattr(qrs, "qrs_json", request)
    assert await qrs.list_apps(page, BASE + "/") == [
        {"id": OTHER, "name": "alpha"},
        {"id": APP, "name": "Zeta"},
    ]
    request.assert_awaited_once_with(page, BASE + "/qrs/app")


def _doc(expected=None):
    props = {"qInfo": {"qId": "m1", "qType": "measure"}, "qMeasure": {"qDef": "1"}}
    return SimpleNamespace(
        app_id=APP,
        get_measure=AsyncMock(
            return_value=SimpleNamespace(get_properties=AsyncMock(return_value=props))
        ),
        get_dimension=AsyncMock(),
        list_master_ids=AsyncMock(
            return_value={
                "measure": ["m1"] if expected is None else expected,
                "dimension": [],
            }
        ),
    )


async def test_qrs_master_inventory_matches_qix(monkeypatch):
    page = object()
    request = AsyncMock(return_value=[{"objectType": "measure", "engineObjectId": "m1"}])
    monkeypatch.setattr(qrs, "qrs_json", request)
    doc = _doc()
    result = await qrs.snapshot_masters(page, BASE, doc)
    assert result["masterLibraryComplete"] is True
    assert result["masters"]["m1"]["qDef"] == "1"
    request.assert_awaited_once_with(page, f"{BASE}/qrs/app/object/full?filter=app.id%20eq%20{APP}")
    doc.get_measure.assert_awaited_once_with("m1")


async def test_qrs_missing_engine_master_fails_without_claiming_completeness(monkeypatch):
    request = AsyncMock(return_value=[])
    monkeypatch.setattr(qrs, "qrs_json", request)
    with pytest.raises(QlikApiError, match="disagrees with Engine"):
        await qrs.snapshot_masters(object(), BASE, _doc())


async def test_qrs_master_readback_error_is_not_swallowed(monkeypatch):
    request = AsyncMock(return_value=[{"objectType": "measure", "engineObjectId": "m1"}])
    monkeypatch.setattr(qrs, "qrs_json", request)
    doc = _doc()
    doc.get_measure.side_effect = QlikApiError("read failed")
    with pytest.raises(QlikApiError, match="read failed"):
        await qrs.snapshot_masters(object(), BASE, doc)
