from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from qlik_ctl.engine.master_guard import verify_and_get_live_dimension, verify_and_get_live_measure


async def test_missing_review_fails_without_reading_engine():
    doc = SimpleNamespace(get_measure=AsyncMock(), get_dimension=AsyncMock())
    with pytest.raises(SystemExit, match="Missing reviewed measure"):
        await verify_and_get_live_measure(doc, "m")
    with pytest.raises(SystemExit, match="Missing or invalid reviewed dimension"):
        await verify_and_get_live_dimension(doc, "d", [])
    doc.get_measure.assert_not_called()
    doc.get_dimension.assert_not_called()


async def test_measure_drift_error_redacts_both_expression_values():
    payload = {"qMeasure": {"qDef": "unreviewed literal"}}
    measure = SimpleNamespace(get_properties=AsyncMock(return_value=payload))
    doc = SimpleNamespace(get_measure=AsyncMock(return_value=measure))
    with pytest.raises(SystemExit, match="drifted") as failure:
        await verify_and_get_live_measure(doc, "m", "reviewed expression")
    assert "literal" not in str(failure.value)
    assert "expression" not in str(failure.value)


async def test_dimension_returns_detached_definition_only_on_exact_match():
    payload = {"qDim": {"qFieldDefs": ["A", "B"]}}
    dimension = SimpleNamespace(get_properties=AsyncMock(return_value=payload))
    doc = SimpleNamespace(get_dimension=AsyncMock(return_value=dimension))
    with pytest.raises(SystemExit, match="drifted"):
        await verify_and_get_live_dimension(doc, "d", ["B", "A"])
    verified = await verify_and_get_live_dimension(doc, "d", ["A", "B"])
    verified["qFieldDefs"].append("C")
    assert payload["qDim"]["qFieldDefs"] == ["A", "B"]
