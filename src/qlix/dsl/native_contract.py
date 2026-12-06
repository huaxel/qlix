"""Validate the subset of native Qlik properties emitted by qlix.

QIX structure reference: Qlik Sense May 2026 NxInfo, HyperCubeDef,
NxDimension, NxMeasure, and NxPage. These are egress checks, not a schema
for arbitrary Engine objects. Renderer-specific options remain unchecked.
"""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from pydantic import ValidationError as PydanticValidationError

from .spec import QlikSpecError


class NativeContractError(QlikSpecError):
    """The qlix compiler emitted an invalid covered native property."""


class _NativeShape(BaseModel):
    # QIX structures can carry app/renderer properties outside this subset.
    # Deliberately validate only the fields we can substantiate.
    model_config = ConfigDict(strict=True, extra="ignore")


class _Info(_NativeShape):
    qId: str
    qType: str


class _Object(_NativeShape):
    qInfo: _Info


class _DimensionOrMeasure(_NativeShape):
    qLibraryId: str = ""
    qDef: dict[str, Any] = Field(default_factory=dict)


class _Page(_NativeShape):
    qTop: int
    qLeft: int
    qWidth: int
    qHeight: int


class _Cube(_NativeShape):
    qDimensions: list[_DimensionOrMeasure]
    qMeasures: list[_DimensionOrMeasure]
    qInterColumnSortOrder: list[int] = Field(default_factory=list)
    qInitialDataFetch: list[_Page] = Field(default_factory=list)
    qSuppressZero: bool = False
    qSuppressMissing: bool = False


class _Chart(_Object):
    visualization: str
    qHyperCubeDef: _Cube


# Compiler mappings, not claims about every renderer/version Qlik ships.
_COVERED_CHARTS = {"kpi": "kpi", "straight_table": "sn-table"}


def _mismatch(source: str, path: str, message: str) -> NativeContractError:
    return NativeContractError(f"Native frontend contract: {source} at {path}: {message}")


def _validate(
    shape: type[_Object], properties: dict[str, Any], source: str, object_id: str, kind: str
) -> _Object:
    try:
        parsed = shape.model_validate(properties)
    except PydanticValidationError as exc:
        issue = exc.errors(include_input=False, include_url=False)[0]
        field = "/" + "/".join(map(str, issue["loc"]))
        raise _mismatch(source, field, issue["msg"]) from None
    if parsed.qInfo.qId != object_id:
        # qId is optional in QIX, but qlix must retain deterministic managed IDs.
        raise _mismatch(source, "/qInfo/qId", "does not match the compiled object ID")
    if parsed.qInfo.qType != kind:
        raise _mismatch(source, "/qInfo/qType", f"expected {kind}")
    return parsed


def validate_native_sheet(properties: dict[str, Any], sheet: str, object_id: str) -> None:
    _validate(_Object, properties, f"sheets.{sheet}", object_id, "sheet")


def validate_native_chart(
    properties: dict[str, Any], sheet: str, obj: str, object_id: str, dsl_kind: str
) -> None:
    kind = _COVERED_CHARTS.get(dsl_kind)
    if kind is None:
        return
    source = f"sheets.{sheet}.objects.{obj}"
    parsed = _validate(_Chart, properties, source, object_id, kind)
    assert isinstance(parsed, _Chart)
    if parsed.visualization != kind:
        raise _mismatch(source, "/visualization", f"expected {kind}")
    cube = parsed.qHyperCubeDef
    if dsl_kind == "kpi" and (cube.qDimensions or len(cube.qMeasures) != 1):
        raise _mismatch(
            source, "/qHyperCubeDef", "expected the qlix KPI's one measure and no dimensions"
        )
    for key, entries in (("qDimensions", cube.qDimensions), ("qMeasures", cube.qMeasures)):
        for index, item in enumerate(entries):
            if not (item.qLibraryId or item.qDef):
                raise _mismatch(
                    source,
                    f"/qHyperCubeDef/{key}/{index}",
                    "expected a library ID or inline definition",
                )
