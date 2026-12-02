"""Declarative Qlik frontend YAML compiler library.

Provides parsing, validation, and compilation of declarative Qlik frontend
specifications into deterministic Qlik Sense JSON properties payloads.
"""

from .bookmark_audit import BookmarkUse, collect_bookmarks
from .compiler import (
    compile_spec,
    compile_spec_file,
    compile_spec_to_dict,
    compile_spec_to_json,
)
from .expression_audit import ExpressionUse, VariableUse, collect_expressions, collect_variables
from .field_audit import (
    FieldInventoryReport,
    FieldUse,
    audit_field_inventory,
    collect_fields,
    measure_dependencies,
)
from .planner import PlanningError, ownership_baseline, plan_frontend
from .runtime import ApplyError, apply_frontend
from .schema import frontend_json_schema
from .spec import (
    ArityError,
    DanglingReferenceError,
    DimensionSortMode,
    DimensionSpec,
    FrontendSpec,
    InvalidIdentifierError,
    MeasureSpec,
    ObjectSpec,
    OutOfBoundsCellError,
    OverlappingCellsError,
    QlikSpecError,
    SheetSpec,
    SortDirection,
    UnsupportedVersionError,
    ValidationError,
    YamlLoadError,
    load_yaml_file,
    load_yaml_string,
    parse_spec,
)

__all__ = [
    "ArityError",
    "ApplyError",
    "DanglingReferenceError",
    "DimensionSortMode",
    "DimensionSpec",
    "FrontendSpec",
    "FieldInventoryReport",
    "InvalidIdentifierError",
    "MeasureSpec",
    "ObjectSpec",
    "OutOfBoundsCellError",
    "OverlappingCellsError",
    "QlikSpecError",
    "PlanningError",
    "SheetSpec",
    "SortDirection",
    "UnsupportedVersionError",
    "ValidationError",
    "YamlLoadError",
    "apply_frontend",
    "audit_field_inventory",
    "collect_bookmarks",
    "BookmarkUse",
    "collect_expressions",
    "collect_fields",
    "measure_dependencies",
    "FieldUse",
    "collect_variables",
    "ExpressionUse",
    "VariableUse",
    "compile_spec",
    "compile_spec_file",
    "compile_spec_to_dict",
    "compile_spec_to_json",
    "frontend_json_schema",
    "load_yaml_file",
    "load_yaml_string",
    "parse_spec",
    "ownership_baseline",
    "plan_frontend",
]
