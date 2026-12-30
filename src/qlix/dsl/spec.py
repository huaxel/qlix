"""Declarative Qlik frontend YAML specification schema and parser.

Provides strict, versioned schema definitions and validation for Qlik
frontend components (dimensions, measures, sheets, chart objects).
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Annotated, Any, Literal, cast

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictFloat,
    StrictInt,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic import ValidationError as PydanticValidationError


class QlikSpecError(Exception):
    """Base exception for all Qlik frontend specification errors."""


class YamlLoadError(QlikSpecError):
    """Raised when YAML loading fails, duplicate keys exist, or nonfinite values occur."""


class ValidationError(QlikSpecError):
    """Raised when specification fails schema constraints or semantic validation."""


class InvalidIdentifierError(ValidationError):
    """Raised when a logical identifier has an invalid syntax or is a live GUID."""


class DanglingReferenceError(ValidationError):
    """Raised when an object references an undefined dimension or measure."""


class ArityError(ValidationError):
    """Raised when dimension or measure count violates chart type constraints."""


class OutOfBoundsCellError(ValidationError):
    """Raised when an object's cell position extends beyond the sheet grid."""


class OverlappingCellsError(ValidationError):
    """Raised when two or more objects occupy overlapping grid cells on a sheet."""


class UnsupportedVersionError(ValidationError):
    """Raised when specification version is unsupported."""


IDENTIFIER_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_-]*$")
QLIK_VARIABLE_PATTERN = r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$"
QLIK_VARIABLE_RE = re.compile(QLIK_VARIABLE_PATTERN)
ROLE_YEAR_SET_TOKEN = "{{role_year_set}}"
UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

# Existing Engine IDs include UUIDs, legacy hyphenated IDs, and qlix-derived IDs.
ENGINE_ID_RE = re.compile(r"(?!__)[A-Za-z0-9_][A-Za-z0-9_-]{2,511}")
INLINE_DOC = (
    "Keep this definition inside each referencing object instead of creating a master "
    "item. Required to adopt an object whose dimension or measure is not a library item."
)
LIBRARY_ID_DOC = (
    "Reference an existing app library item by ID instead of creating one. Every "
    "referencing object compiles with this ID, the item is never written, and the "
    "declared definition is a mirror checked against live during planning."
)


class UniqueKeySafeLoader(yaml.SafeLoader):
    """YAML SafeLoader that strictly rejects duplicate keys in mappings."""

    def __init__(self, stream: str) -> None:
        super().__init__(stream)
        self._nesting = 0

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent):
            raise YamlLoadError("YAML aliases are not supported in version 1.")
        if self._nesting >= 100:
            raise YamlLoadError("YAML nesting exceeds 100 levels.")
        self._nesting += 1
        try:
            return super().compose_node(parent, index)
        finally:
            self._nesting -= 1

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        if not isinstance(node, yaml.MappingNode):
            return super().construct_mapping(node, deep=deep)
        mapping: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, (str, int, float, bool, type(None))):
                raise YamlLoadError("YAML mapping keys must be scalar values.")
            if key in mapping:
                raise YamlLoadError(
                    f"Duplicate key {key!r} found at line {key_node.start_mark.line + 1}, "
                    f"column {key_node.start_mark.column + 1}"
                )
            value = self.construct_object(value_node, deep=deep)
            mapping[key] = value
        return mapping


def _assert_finite_numbers(obj: Any, depth: int = 0) -> None:
    """Recursively verify that no non-finite numbers (NaN, Inf) exist in parsed data."""
    if depth > 100:
        raise YamlLoadError("Specification nesting exceeds 100 levels or contains a cycle.")
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise YamlLoadError(f"Non-finite numeric value encountered: {obj}")
    elif isinstance(obj, dict):
        for k, v in obj.items():
            _assert_finite_numbers(k, depth + 1)
            _assert_finite_numbers(v, depth + 1)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _assert_finite_numbers(item, depth + 1)


def load_yaml_string(yaml_text: str) -> dict[str, Any]:
    """Parse YAML text safely, rejecting duplicate keys and nonfinite numbers."""
    loader = UniqueKeySafeLoader(yaml_text)
    try:
        data = loader.get_single_data()
    except yaml.YAMLError as exc:
        raise YamlLoadError(f"YAML parsing error: {exc}") from exc
    finally:
        loader.dispose()
    if not isinstance(data, dict):
        raise YamlLoadError(f"Top-level YAML content must be a mapping, got {type(data).__name__}")
    _assert_finite_numbers(data)
    return data


def load_yaml_file(path: Path | str) -> dict[str, Any]:
    """Read and parse YAML from file path safely."""
    target = Path(path)
    if not target.exists():
        raise FileNotFoundError(f"Specification file not found: {target}")
    try:
        content = target.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise YamlLoadError(f"File {target} is not valid UTF-8: {exc}") from exc
    return load_yaml_string(content)


def validate_identifier(name: str, context: str = "identifier") -> str:
    """Validate that name is a legal namespace-safe logical identifier."""
    if not isinstance(name, str) or not name:
        raise InvalidIdentifierError(f"Invalid {context}: must be a non-empty string, got {name!r}")
    if UUID_RE.match(name):
        raise InvalidIdentifierError(
            f"Invalid {context} {name!r}: App identifier must be a logical name, not a live Qlik app GUID."
        )
    if not IDENTIFIER_RE.fullmatch(name) or "__" in name or len(name) > 64:
        raise InvalidIdentifierError(
            f"Invalid {context} {name!r}: must match regex ^[a-zA-Z_][a-zA-Z0-9_-]*$, be at most 64 characters, and not contain reserved '__'."
        )
    return name


class StrictBaseModel(BaseModel):
    """Base model enforcing strict type checking, no unknown fields, and finite numbers."""

    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        allow_inf_nan=False,
    )


MeasureFormat = Literal["integer", "decimal", "currency", "percent", "percent_3", "datetime"]
PeriodScope = Literal["annual", "current"]
PeriodRole = Literal["current", "trend"]
SortDirection = Literal["asc", "desc", "ascending", "descending"]
DimensionSortMode = Literal["expression", "numeric", "ascii", "load_order", "frequency"]


def _unique_master_tags(values: list[str]) -> list[str]:
    if len(values) != len(set(values)) or any(tag != tag.strip() for tag in values):
        raise ValueError("Master item tags must be unique and trimmed.")
    return values


MasterTags = Annotated[
    list[
        Annotated[
            str,
            Field(
                min_length=1,
                max_length=128,
                pattern=r"^\S(?:[\s\S]*\S)?$",
                json_schema_extra={"not": {"pattern": r"\s$"}},
            ),
        ]
    ],
    Field(max_length=50, json_schema_extra={"uniqueItems": True}),
    AfterValidator(_unique_master_tags),
]


FieldDependency = Annotated[str, Field(min_length=1, pattern=r"^\S(?:.*\S)?$")]


def _unique_variable_dependencies(values: list[str]) -> list[str]:
    if len(values) != len(set(values)):
        raise ValueError("Variable dependencies must be unique.")
    return values


VariableDependencies = Annotated[
    list[Annotated[str, Field(pattern=QLIK_VARIABLE_PATTERN)]],
    Field(max_length=100, json_schema_extra={"uniqueItems": True}),
    AfterValidator(_unique_variable_dependencies),
]


class PivotStyleSpec(StrictBaseModel):
    """Documented typography, hover colors and scrollbar sizing for native pivots."""

    header_font_size: Annotated[int, Field(strict=True, ge=8, le=48)] | None = None
    header_font_color: HexColor | None = None
    content_font_size: Annotated[int, Field(strict=True, ge=8, le=48)] | None = None
    content_font_color: HexColor | None = None
    content_hover_background_color: HexColor | None = None
    content_hover_font_color: HexColor | None = None
    scrollbar_size: Literal["small", "medium", "large"] | None = None

    @model_serializer(mode="wrap")
    def serialize_style(self, handler: Any) -> dict[str, Any]:
        return {key: value for key, value in handler(self).items() if value is not None}

    @model_validator(mode="after")
    def validate_style(self) -> PivotStyleSpec:
        if not any(value is not None for value in self.__dict__.values()):
            raise ValidationError("Pivot style must declare at least one setting.")
        return self


class NumberFormatSpec(StrictBaseModel):
    """A Qlik number format declared verbatim, for formats qlix has no preset for."""

    # "U" is Qlik's unformatted/auto type; the rest are number, date, time,
    # interval, money and mixed.
    qType: Literal["F", "D", "T", "I", "R", "M", "U"] | None = None
    qnDec: int | None = Field(default=None, ge=-1, le=15)
    qUseThou: int | None = Field(default=None, ge=0, le=1)
    qFmt: str | None = Field(default=None, max_length=64)
    qDec: str | None = Field(default=None, max_length=8)
    qThou: str | None = Field(default=None, max_length=8)

    @model_validator(mode="after")
    def validate_format(self) -> NumberFormatSpec:
        if not any(value is not None for value in self.__dict__.values()):
            raise ValidationError("Number format must declare at least one setting.")
        return self

    def emit(self) -> dict[str, Any]:
        return {key: value for key, value in self.model_dump().items() if value is not None}


class PivotSortCriterionSpec(StrictBaseModel):
    """A pivot dimension's sort criterion, declared exactly as the live app stores it.

    Qlik keeps the criterion's expression as its own string, which may differ from the
    measure it ranks (an older expression survives many edits). Declaring it verbatim
    is the only faithful way to manage such an object; nothing here evaluates or
    simplifies the expression.
    """

    expression: str | None = Field(default=None, min_length=1)
    mode: Literal["auto", "numeric", "ascii", "frequency", "load_order"] | None = None
    direction: Literal["asc", "desc"] = "desc"

    @field_validator("expression")
    @classmethod
    def validate_expression(cls, value: str | None) -> str | None:
        if value is not None and (value != value.strip() or not value.strip()):
            raise ValidationError(
                "A pivot sort criterion expression must be non-blank and trimmed."
            )
        return value

    @model_validator(mode="after")
    def validate_form(self) -> PivotSortCriterionSpec:
        if (self.expression is None) == (self.mode is None):
            raise ValidationError(
                "A pivot sort criterion declares exactly one of 'expression' or 'mode'."
            )
        return self


class PivotOptionsSpec(StrictBaseModel):
    """Native pivot totals, ordering and presentation options."""

    total_dimensions: list[str] = Field(default_factory=list, max_length=40)
    total_labels: dict[str, str] = Field(default_factory=dict, max_length=40)
    column_dimension_order: list[str] | None = Field(default=None, min_length=1, max_length=40)
    sort_by_first_measure: Literal["asc", "desc"] | None = None
    totals_position: Literal["before", "after"] = "before"
    always_expanded: bool = Field(default=False, strict=True)
    indent_rows: bool = Field(default=False, strict=True)
    suppress_measure_totals: bool = Field(default=False, strict=True)
    style: PivotStyleSpec | None = None

    @model_serializer(mode="wrap")
    def serialize_pivot_options(self, handler: Any) -> dict[str, Any]:
        value = handler(self)
        if not self.total_labels:
            value.pop("total_labels", None)
        if self.style is None:
            value.pop("style", None)
        return value

    @field_validator("total_dimensions")
    @classmethod
    def unique_total_dimensions(cls, values: list[str]) -> list[str]:
        if len(values) != len(set(values)):
            raise ValidationError("Pivot total dimensions must be unique.")
        return values

    @field_validator("total_labels")
    @classmethod
    def validate_total_labels(cls, values: dict[str, str]) -> dict[str, str]:
        if any(
            not key
            or key != key.strip()
            or not label.strip()
            or label != label.strip()
            or len(label) > 120
            or any(ord(char) < 32 or ord(char) == 127 for char in label)
            for key, label in values.items()
        ):
            raise ValidationError(
                "Pivot total labels must have trimmed dimension keys and non-empty, "
                "printable labels of at most 120 characters."
            )
        return values


class DrillDownLevelSpec(StrictBaseModel):
    """One literal field and label inside a drill-down or cyclic dimension."""

    field: FieldDependency
    label: str = Field(min_length=1)

    @field_validator("field")
    @classmethod
    def literal_field(cls, value: str) -> str:
        if value.startswith("=") or value != value.strip() or any(ord(char) < 32 for char in value):
            raise ValidationError("Drill-down levels require literal fields.")
        return value


PINNED_ID_DOC = (
    "Pin the Qlik object or sheet ID instead of deriving one from the specification "
    "key. Required to manage a sheet or object that qlix did not create."
)


def validate_pinned_id(value: str | None) -> str | None:
    """Accept a Qlik generic ID for an existing sheet or object."""
    if value is None:
        return None
    return validate_library_id(value)


def validate_library_id(value: str | None) -> str | None:
    """Accept an existing Engine ID without changing its spelling."""
    if value is None:
        return None
    if ENGINE_ID_RE.fullmatch(value) is None:
        raise ValidationError(
            "Qlik object and library IDs are 3-512 ASCII letters, digits, hyphens or "
            "underscores; they cannot start with a hyphen or '__'."
        )
    return value


def effective_sheet_id(app: str, sheet_key: str, sheet: SheetSpec) -> str:
    """The Engine ID a sheet compiles to: pinned ID, else its derived logical ID."""
    return sheet.id or f"{app}__sheet__{sheet_key}"


def effective_object_id(
    app: str,
    sheet_key: str,
    sheet: SheetSpec,
    object_key: str,
    obj: ObjectSpec,
) -> str:
    """The Engine ID an object compiles to: pinned ID, else its derived logical ID."""
    return obj.id or f"{effective_sheet_id(app, sheet_key, sheet)}__obj__{object_key}"


class DimensionSpec(StrictBaseModel):
    """Specification for a field-backed, calculated, drill-down, or cyclic dimension."""

    field: str | None = Field(default=None, min_length=1)
    expression: str | None = Field(default=None, min_length=2)
    drill_down: list[DrillDownLevelSpec] | None = Field(default=None, min_length=2, max_length=10)
    cyclic: list[DrillDownLevelSpec] | None = Field(default=None, min_length=2, max_length=1000)
    # An inline member may carry Qlik's empty label, which means "use the field name".
    # An owning master needs one: it becomes the master item's title.
    label: str = Field(default="")
    label_expression: str | None = Field(default=None, min_length=1)
    color: HexColor | None = None
    description: str | None = Field(default=None, max_length=4000)
    tags: MasterTags | None = None
    library_id: str | None = Field(default=None, description=LIBRARY_ID_DOC)
    inline: bool | None = Field(default=None, strict=True, description=INLINE_DOC)
    semantic_role: Literal["period", "geography", "category", "entity"] | None = None
    sort: DimensionSortMode = "expression"
    sort_direction: SortDirection = "asc"
    field_dependencies: list[FieldDependency] | None = Field(
        default=None, json_schema_extra={"uniqueItems": True}
    )
    variable_dependencies: VariableDependencies | None = None

    @model_serializer(mode="wrap")
    def serialize_dimension(self, handler: Any) -> dict[str, Any]:
        value = handler(self)
        for key in ("color", "description", "tags"):
            if getattr(self, key) is None:
                value.pop(key, None)
        return value

    @field_validator("field")
    @classmethod
    def reject_expressions_in_field(cls, value: str | None) -> str | None:
        if value is not None and value.startswith("="):
            raise ValidationError("Use 'expression' for calculated dimensions, not 'field'.")
        return value

    @field_validator("library_id")
    @classmethod
    def validate_library_id(cls, value: str | None) -> str | None:
        return validate_library_id(value)

    @model_validator(mode="after")
    def validate_label(self) -> DimensionSpec:
        if not self.inline and not self.label:
            raise ValidationError(
                "A dimension needs a label: it becomes the master item's title. "
                "Only an inline dimension may leave it empty."
            )
        return self

    @model_validator(mode="after")
    def validate_master_form(self) -> DimensionSpec:
        if self.library_id is not None and self.inline:
            raise ValidationError("Declare 'library_id' or 'inline', not both.")
        if self.inline and any(
            value is not None for value in (self.color, self.description, self.tags)
        ):
            raise ValidationError(
                "An inline dimension has no master item: drop 'color', 'description' and 'tags'."
            )
        return self

    @model_validator(mode="after")
    def validate_definition(self) -> DimensionSpec:
        definitions = (self.field, self.expression, self.drill_down, self.cyclic)
        if sum(value is not None for value in definitions) != 1:
            raise ValidationError(
                "A dimension must define exactly one of 'field', 'expression', "
                "'drill_down', or 'cyclic'."
            )
        levels = self.drill_down if self.drill_down is not None else self.cyclic
        if levels is not None:
            fields = [level.field for level in levels]
            if len(fields) != len(set(fields)):
                raise ValidationError("Grouped-dimension fields must be unique.")
            if self.field_dependencies is not None or self.label_expression is not None:
                raise ValidationError(
                    "Grouped-dimension dependencies and labels come from their levels."
                )
        if self.expression is not None and not self.expression.startswith("="):
            raise ValidationError("A calculated dimension expression must start with '='.")
        if self.field_dependencies is None and self.expression is not None:
            raise ValidationError(
                "Calculated dimensions must declare field_dependencies (use [] when none)."
            )
        if self.field_dependencies is not None:
            if any(
                not field.strip() or field != field.strip() for field in self.field_dependencies
            ):
                raise ValidationError(
                    "Dimension field_dependencies must contain non-empty, trimmed field names."
                )
            if len(self.field_dependencies) != len(set(self.field_dependencies)):
                raise ValidationError("Dimension field_dependencies cannot contain duplicates.")
        return self

    @property
    def q_field_defs(self) -> list[str]:
        """Return the Engine qFieldDefs entries, one per grouped level when grouped."""
        levels = self.drill_down if self.drill_down is not None else self.cyclic
        return [level.field for level in levels] if levels is not None else [self.q_field_def]

    @property
    def q_field_labels(self) -> list[str]:
        """Return the Engine qFieldLabels entries, one per grouped level when grouped."""
        levels = self.drill_down if self.drill_down is not None else self.cyclic
        return [level.label for level in levels] if levels is not None else [self.label]

    @property
    def grouping(self) -> str:
        """Return the native grouping code: drill-down H, cyclic C, otherwise N."""
        if self.drill_down is not None:
            return "H"
        return "C" if self.cyclic is not None else "N"

    @property
    def q_field_def(self) -> str:
        """Return the Engine qFieldDefs entry for this dimension."""
        return self.field if self.field is not None else self.expression or ""


class PeriodSelectionPolicySpec(StrictBaseModel):
    """External inputs for latest-complete-year measure behavior and scope display."""

    role_year_dimension: str
    latest_complete_variable: str
    scope_variable: str

    @field_validator("latest_complete_variable", "scope_variable")
    @classmethod
    def validate_variable_name(cls, value: str) -> str:
        if not QLIK_VARIABLE_RE.fullmatch(value):
            raise ValidationError(
                "Qlik variable references must be simple names or dot-qualified names containing "
                "letters, digits, and underscores."
            )
        if len(value) > 64:
            raise ValidationError("Qlik variable references must be at most 64 characters.")
        return value


class MeasureSpec(StrictBaseModel):
    """Specification for a master measure."""

    expression: str = Field(min_length=1)
    # An inline member may carry Qlik's empty label; an owning master needs one.
    label: str = Field(default="")
    label_expression: str | None = Field(default=None, min_length=1)
    color: HexColor | None = None
    description: str | None = Field(default=None, max_length=4000)
    tags: MasterTags | None = None
    format: MeasureFormat
    unit: str | None = Field(default=None, min_length=1, max_length=64)
    library_id: str | None = Field(default=None, description=LIBRARY_ID_DOC)
    inline: bool | None = Field(default=None, strict=True, description=INLINE_DOC)
    number_format: NumberFormatSpec | None = Field(
        default=None,
        description=(
            "Declare the Qlik number format verbatim on the master measure and its "
            "referencing objects instead of deriving it from 'format'."
        ),
    )
    grain: str | None = Field(default=None, min_length=1, max_length=128)
    period_scope: PeriodScope = "annual"
    field_dependencies: list[FieldDependency] | None = Field(
        default=None, json_schema_extra={"uniqueItems": True}
    )
    variable_dependencies: VariableDependencies | None = None

    @field_validator("unit", "grain")
    @classmethod
    def validate_semantic_contract_text(cls, value: str | None) -> str | None:
        if value is not None and (value != value.strip() or not value.strip()):
            raise ValidationError("Measure semantic contract values must be non-empty and trimmed.")
        return value

    @field_validator("library_id")
    @classmethod
    def validate_library_id(cls, value: str | None) -> str | None:
        return validate_library_id(value)

    @model_validator(mode="after")
    def validate_label(self) -> MeasureSpec:
        if not self.inline and not self.label:
            raise ValidationError(
                "A measure needs a label: it becomes the master item's title. "
                "Only an inline measure may leave it empty."
            )
        return self

    @model_validator(mode="after")
    def validate_master_form(self) -> MeasureSpec:
        if self.library_id is not None and self.inline:
            raise ValidationError("Declare 'library_id' or 'inline', not both.")
        if self.inline and any(
            value is not None for value in (self.color, self.description, self.tags)
        ):
            raise ValidationError(
                "An inline measure has no master item: drop 'color', 'description' and 'tags'."
            )
        return self

    @model_serializer(mode="wrap")
    def serialize_measure(self, handler: Any) -> dict[str, Any]:
        value = handler(self)
        for key in ("color", "description", "tags"):
            if getattr(self, key) is None:
                value.pop(key, None)
        return value

    @field_validator("field_dependencies")
    @classmethod
    def validate_field_dependencies(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        if any(not field.strip() or field != field.strip() for field in value):
            raise ValidationError(
                "Measure field_dependencies must contain non-empty, trimmed field names."
            )
        if len(value) != len(set(value)):
            raise ValidationError("Measure field_dependencies cannot contain duplicates.")
        return value


ChartType = Literal[
    "kpi",
    "gauge",
    "bullet",
    "line",
    "bar",
    "pie",
    "histogram",
    "distribution",
    "boxplot",
    "waterfall",
    "mekko",
    "treemap",
    "combo",
    "table",
    "straight_table",
    "pivot",
    "filter",
    "listbox",
    "date_picker",
    "map",
    "scatter",
    "variable_input",
    "button",
    "text",
    "container",
    "layout_container",
]
TABLE_OBJECT_TYPES = ("table", "straight_table")
ComboSeriesType = Literal["bar", "line"]
BarGrouping = Literal["grouped", "stacked", "percent"]
BarOrientation = Literal["vertical", "horizontal"]
LineChartStyle = Literal["line", "area"]
NullMode = Literal["gap", "connect", "zero"]
VariableInputMode = Literal["slider", "buttons"]


class VariableInputOptionSpec(StrictBaseModel):
    """One selectable value for a Dashboard Bundle variable input."""

    value: str = Field(min_length=1)
    label: str = Field(min_length=1)


class SetVariableActionSpec(StrictBaseModel):
    """A native Qlik button action that assigns a fixed value to a variable."""

    variable: str
    value: str = Field(min_length=1)
    action_label: str = ""
    show_system_variables: bool = Field(default=False, strict=True)

    @field_validator("variable")
    @classmethod
    def validate_variable_name(cls, value: str) -> str:
        if not QLIK_VARIABLE_RE.fullmatch(value):
            raise ValidationError(
                "Qlik variable references must be simple names containing only letters, "
                "digits, and underscores."
            )
        return value


class ComboSeriesSpec(StrictBaseModel):
    """One explicitly assigned bar/line series and vertical axis."""

    measure: str
    type: ComboSeriesType
    axis: Literal[0, 1]

    @field_validator("axis", mode="before")
    @classmethod
    def validate_axis(cls, value: Any) -> Any:
        if type(value) is not int:
            raise ValidationError("Combo series axis must be integer 0 or 1.")
        return value


class CalculationConditionSpec(StrictBaseModel):
    """Qlik's calculation gate and user-facing message for a hypercube object."""

    expression: str = Field(min_length=1)
    message: str = Field(min_length=1)

    @field_validator("expression", "message")
    @classmethod
    def validate_nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValidationError("Calculation condition expression and message cannot be blank.")
        return value


class ChartTooltipRowSpec(StrictBaseModel):
    """A labeled chart-hover expression evaluated in the hovered dimension context."""

    label: str = Field(min_length=1)
    expression: str = Field(min_length=2, pattern=r"^=[\s\S]*\S")
    field_dependencies: list[FieldDependency]
    format: MeasureFormat | None = None

    @model_validator(mode="after")
    def validate_row(self) -> ChartTooltipRowSpec:
        if self.label != self.label.strip() or not self.label:
            raise ValidationError("Tooltip row labels must be nonblank and trimmed.")
        if len(set(self.field_dependencies)) != len(self.field_dependencies) or any(
            field != field.strip() for field in self.field_dependencies
        ):
            raise ValidationError("Tooltip row dependencies must be unique, trimmed fields.")
        return self


class ChartTooltipSpec(StrictBaseModel):
    """Native custom tooltip title, description, and extra data rows."""

    title: str | None = Field(default=None, min_length=1)
    title_expression: str | None = Field(default=None, min_length=2, pattern=r"^=[\s\S]*\S")
    description: str | None = Field(default=None, min_length=1)
    description_expression: str | None = Field(default=None, min_length=2, pattern=r"^=[\s\S]*\S")
    field_dependencies: list[FieldDependency] | None = None
    hide_basic: bool = Field(default=False, strict=True)
    rows: list[ChartTooltipRowSpec] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_content(self) -> ChartTooltipSpec:
        for name, text, expression in (
            ("title", self.title, self.title_expression),
            ("description", self.description, self.description_expression),
        ):
            if text is not None and (not text.strip() or expression is not None):
                raise ValidationError(f"Tooltip {name} requires nonblank text or one expression.")
        if (
            self.title_expression or self.description_expression
        ) and self.field_dependencies is None:
            raise ValidationError("Tooltip text expressions require explicit field_dependencies.")
        if self.field_dependencies is not None and (
            len(set(self.field_dependencies)) != len(self.field_dependencies)
            or any(field != field.strip() for field in self.field_dependencies)
        ):
            raise ValidationError("Tooltip text dependencies must be unique, trimmed fields.")
        if not any(
            (
                self.title,
                self.title_expression,
                self.description,
                self.description_expression,
                self.rows,
                self.hide_basic,
            )
        ):
            raise ValidationError("A custom tooltip requires content or hide_basic: true.")
        labels = [row.label for row in self.rows]
        if len(labels) != len(set(labels)):
            raise ValidationError("Tooltip row labels must be unique within a chart.")
        return self

    def expressions(self) -> list[tuple[str, str, list[str]]]:
        return [
            (name, expression, self.field_dependencies or [])
            for name, expression in (
                ("title_expression", self.title_expression),
                ("description_expression", self.description_expression),
            )
            if expression is not None
        ] + [
            (f"rows[{index}].expression", row.expression, row.field_dependencies)
            for index, row in enumerate(self.rows)
        ]


class ColorSpec(StrictBaseModel):
    """Fixed, expression-based, or category-mapped chart color configuration."""

    mode: Literal["single", "expression", "categories"]
    value: HexColor | None = None
    expression: str | None = Field(default=None, min_length=2)
    dimension: str | None = None
    value_colors: dict[str, HexColor] = Field(default_factory=dict, max_length=32)
    fallback_color: HexColor | None = None

    @model_validator(mode="after")
    def validate_mode(self) -> ColorSpec:
        if self.mode == "single":
            if (
                self.value is None
                or self.expression is not None
                or self.dimension is not None
                or self.value_colors
                or self.fallback_color is not None
            ):
                raise ValidationError(
                    "Single color requires value and forbids other color options."
                )
        elif self.mode == "expression":
            if (
                self.value is not None
                or not self.expression
                or not self.expression.startswith("=")
                or self.dimension is not None
                or self.value_colors
                or self.fallback_color is not None
            ):
                raise ValidationError(
                    "Expression color requires an '=' expression and forbids other color options."
                )
        elif (
            self.value is not None
            or self.expression is not None
            or not self.dimension
            or not self.value_colors
            or self.fallback_color is None
        ):
            raise ValidationError(
                "Category colors require a dimension, value_colors, and fallback_color."
            )
        if self.mode == "categories":
            assert self.dimension is not None
            validate_identifier(self.dimension, "category color dimension")
            if any(not value.strip() or value != value.strip() for value in self.value_colors):
                raise ValidationError("Category color values must be nonblank and trimmed.")
        return self

    def category_expression(self, field: str) -> str:
        """Generate a Qlik color expression from explicit category-to-color mappings."""
        if self.mode != "categories" or self.fallback_color is None:
            raise ValidationError("Category expression requires category color mode.")

        def quote(value: str) -> str:
            return "'" + value.replace("'", "''") + "'"

        labels = list(self.value_colors)
        matches = ", ".join(quote(value) for value in labels)
        colors = ", ".join(
            f"RGB({int(self.value_colors[value][1:3], 16)},"
            f"{int(self.value_colors[value][3:5], 16)},"
            f"{int(self.value_colors[value][5:7], 16)})"
            for value in labels
        )
        fallback = self.fallback_color
        fallback_rgb = (
            f"RGB({int(fallback[1:3], 16)},{int(fallback[3:5], 16)},{int(fallback[5:7], 16)})"
        )
        field_ref = f"[{field.replace(']', ']]')}]"
        return f"=Alt(Pick(Match({field_ref}, {matches}), {colors}), {fallback_rgb})"


class SheetNavigationSpec(StrictBaseModel):
    """A button's sheet target, named by the logical key it was declared with."""

    sheet: str

    @field_validator("sheet")
    @classmethod
    def validate_sheet(cls, value: str) -> str:
        return validate_identifier(value, "navigation sheet")


class RelativeSheetNavigationSpec(StrictBaseModel):
    """Navigate by the target client's accessible sheet order."""

    relative: Literal["next", "previous", "first", "last"]


class ChartShowConditionSpec(StrictBaseModel):
    """A visual show condition: the chart renders only while the expression is true.

    Distinct from ``calculation_condition``, which gates the hypercube calculation
    and can explain itself through a message. A show condition only decides whether
    the visualization is displayed.
    """

    expression: str = Field(min_length=2)
    field_dependencies: list[FieldDependency] = Field(max_length=100)

    @field_validator("expression")
    @classmethod
    def validate_expression(cls, value: str) -> str:
        if not value.startswith("=") or not value[1:].strip():
            raise ValidationError("A chart show condition must start with '=' and not be empty.")
        return value

    @model_validator(mode="after")
    def validate_dependencies(self) -> ChartShowConditionSpec:
        if len(self.field_dependencies) != len(set(self.field_dependencies)):
            raise ValidationError("Chart show condition dependencies must be unique.")
        return self


class LegendSpec(StrictBaseModel):
    """Legend display and placement for charts that render a native legend."""

    show: bool = True
    dock: Literal["auto", "right", "left", "bottom", "top"] = "auto"
    show_title: bool = True


HexColor = Annotated[str, Field(pattern=r"^#[0-9A-Fa-f]{6}$")]


def _exact_float_integer(value: Any) -> Any:
    """Reject integers that change when represented as Qlik's double values."""
    if type(value) is int:
        try:
            exact = math.isfinite(float(value)) and float(value) == value
        except OverflowError:
            exact = False
        if not exact:
            raise ValueError("Integer must be exactly representable as a double.")
    return value


FiniteNumber = Annotated[
    float, Field(strict=True, allow_inf_nan=False), BeforeValidator(_exact_float_integer)
]


class KpiBackgroundExpressionSpec(StrictBaseModel):
    """An expression-backed KPI background with explicit model dependencies."""

    expression: str = Field(min_length=2, max_length=4000)
    field_dependencies: list[FieldDependency] = Field(max_length=40)

    @model_validator(mode="after")
    def validate_expression(self) -> KpiBackgroundExpressionSpec:
        if not self.expression.startswith("=") or not self.expression[1:].strip():
            raise ValidationError("KPI background expressions must start with '=' and be nonblank.")
        if len(self.field_dependencies) != len(set(self.field_dependencies)) or any(
            field != field.strip() for field in self.field_dependencies
        ):
            raise ValidationError("KPI background field dependencies must be unique and trimmed.")
        return self


class ThresholdExpressionSpec(StrictBaseModel):
    """An expression-backed KPI limit with explicit model dependencies."""

    expression: str = Field(min_length=2, max_length=4000)
    field_dependencies: list[FieldDependency] = Field(max_length=40)

    @model_validator(mode="after")
    def validate_expression(self) -> ThresholdExpressionSpec:
        if not self.expression.startswith("=") or not self.expression[1:].strip():
            raise ValidationError("Threshold expressions must start with '=' and be nonblank.")
        if len(self.field_dependencies) != len(set(self.field_dependencies)) or any(
            field != field.strip() for field in self.field_dependencies
        ):
            raise ValidationError("Threshold field dependencies must be unique and trimmed.")
        return self


class ThresholdsSpec(StrictBaseModel):
    """Strictly increasing KPI limits and one color per resulting interval."""

    limits: list[FiniteNumber | ThresholdExpressionSpec] = Field(min_length=1, max_length=10)
    colors: list[HexColor] = Field(min_length=2, max_length=11)
    icons: list[Literal["up", "down"] | None] | None = Field(
        default=None, min_length=2, max_length=11
    )

    @model_serializer(mode="wrap")
    def serialize_thresholds(self, handler: Any) -> dict[str, Any]:
        value = handler(self)
        if self.icons is None:
            value.pop("icons", None)
        return value

    @model_validator(mode="after")
    def validate_segments(self) -> ThresholdsSpec:
        numeric = [item for item in self.limits if not isinstance(item, ThresholdExpressionSpec)]
        if any(left >= right for left, right in zip(numeric, numeric[1:], strict=False)):
            raise ValidationError("Threshold limits must be strictly increasing.")
        if len(self.colors) != len(self.limits) + 1:
            raise ValidationError("Thresholds require one more color than limits.")
        if self.icons is not None and len(self.icons) != len(self.colors):
            raise ValidationError("Threshold icons require one entry per color.")
        return self


class ReferenceLineSpec(StrictBaseModel):
    """A measure-axis reference line with a fixed or expression-defined value."""

    label: str = Field(min_length=1)
    value: FiniteNumber | None = None
    expression: str | None = Field(default=None, min_length=2)
    color: HexColor = "#666666"
    show_value: bool = Field(default=True, strict=True)
    axis: Literal["x", "y", "primary", "secondary"] | None = None
    show_condition: str | None = Field(default=None, min_length=2)
    field_dependencies: list[FieldDependency] | None = Field(default=None, max_length=40)

    @model_serializer(mode="wrap")
    def serialize_reference_line(self, handler: Any) -> dict[str, Any]:
        value = handler(self)
        if self.axis is None:
            value.pop("axis", None)
        if self.show_condition is None:
            value.pop("show_condition", None)
        if self.field_dependencies is None:
            value.pop("field_dependencies", None)
        return value

    @model_validator(mode="after")
    def validate_value(self) -> ReferenceLineSpec:
        if not self.label.strip() or self.label != self.label.strip():
            raise ValidationError("Reference line labels must be nonblank and trimmed.")
        if (self.value is None) == (self.expression is None):
            raise ValidationError("Reference lines require exactly one of value or expression.")
        if self.expression is not None and not self.expression.startswith("="):
            raise ValidationError("Reference line expressions must start with '='.")
        if self.show_condition is not None:
            if not self.show_condition.startswith("="):
                raise ValidationError("Reference line show conditions must start with '='.")
            if self.field_dependencies is None:
                raise ValidationError(
                    "Show conditions require field_dependencies; use [] for constants."
                )
        elif self.field_dependencies is not None:
            raise ValidationError("Reference line field_dependencies require a show condition.")
        if self.field_dependencies is not None and (
            len(set(self.field_dependencies)) != len(self.field_dependencies)
            or any(field != field.strip() for field in self.field_dependencies)
        ):
            raise ValidationError("Reference line field dependencies must be unique and trimmed.")
        return self


class DimensionReferenceLineSpec(StrictBaseModel):
    """A continuous numeric or discrete text dimension-axis reference."""

    label: str = Field(min_length=1)
    value: FiniteNumber | None = None
    expression: str | None = Field(default=None, min_length=2)
    text: str | None = Field(default=None, min_length=1)
    text_expression: str | None = Field(default=None, min_length=2)
    color: HexColor = "#666666"
    show_value: bool = Field(default=True, strict=True)
    show_label: bool | None = Field(default=None, strict=True)
    align: Literal["start", "center", "end"] | None = None
    colored_background: bool | None = Field(default=None, strict=True)
    line_thickness: StrictInt | None = Field(default=None, ge=1, le=100)
    line_pattern: str | None = Field(
        default=None, strict=True, pattern=r"^(?:|[1-9][0-9]?(?: [1-9][0-9]?){1,15})$"
    )
    show_condition: str | None = Field(default=None, min_length=2)
    field_dependencies: list[FieldDependency] | None = Field(default=None, max_length=40)

    @model_serializer(mode="wrap")
    def serialize_dimension_reference(self, handler: Any) -> dict[str, Any]:
        result = handler(self)
        for key in ("show_label", "align", "colored_background", "line_thickness", "line_pattern"):
            if getattr(self, key) is None:
                result.pop(key, None)
        if self.show_condition is None:
            result.pop("show_condition", None)
        if self.field_dependencies is None:
            result.pop("field_dependencies", None)
        return result

    @model_validator(mode="after")
    def validate_value(self) -> DimensionReferenceLineSpec:
        if not self.label.strip() or self.label != self.label.strip():
            raise ValidationError("Reference line labels must be nonblank and trimmed.")
        if (
            sum(
                item is not None
                for item in (self.value, self.expression, self.text, self.text_expression)
            )
            != 1
        ):
            raise ValidationError("Dimension reference lines require exactly one position.")
        if any(
            expr is not None and not expr.startswith("=")
            for expr in (self.expression, self.text_expression)
        ):
            raise ValidationError("Dimension reference expressions must start with '='.")
        if self.text is not None and self.text.startswith("="):
            raise ValidationError("Use text_expression for an expression-valued text position.")
        if self.show_condition is not None:
            if not self.show_condition.startswith("="):
                raise ValidationError("Reference line show conditions must start with '='.")
            if self.field_dependencies is None:
                raise ValidationError(
                    "Show conditions require field_dependencies; use [] for constants."
                )
        elif self.field_dependencies is not None:
            raise ValidationError("Reference line field_dependencies require a show condition.")
        if self.field_dependencies is not None and (
            len(set(self.field_dependencies)) != len(self.field_dependencies)
            or any(field != field.strip() for field in self.field_dependencies)
        ):
            raise ValidationError("Reference line field dependencies must be unique and trimmed.")
        return self


class ListboxOptionsSpec(StrictBaseModel):
    """Per-dimension display overrides for a listbox, including filter children."""

    model_config = ConfigDict(
        json_schema_extra=cast(
            Any,
            {
                "anyOf": [
                    *[
                        {"required": [name], "properties": {name: {"type": "boolean"}}}
                        for name in (
                            "search_enabled",
                            "wildcard_search",
                            "checkboxes",
                            "auto_confirm",
                            "dense",
                            "histogram",
                            "show_details",
                            "show_details_expression",
                        )
                    ],
                    *[
                        {"required": [name], "properties": {name: {"type": "string"}}}
                        for name in ("frequency", "layout", "layout_order")
                    ],
                    *[
                        {
                            "required": [name],
                            "properties": {name: {"type": "string", "minLength": 1}},
                        }
                        for name in ("title", "title_expression")
                    ],
                    {"required": ["sort_criterion"]},
                    {
                        "required": ["field_labels"],
                        "properties": {
                            "field_labels": {"type": "array", "items": {"type": "string"}}
                        },
                    },
                    {
                        "required": ["omit_field_labels"],
                        "properties": {"omit_field_labels": {"const": True}},
                    },
                    {
                        "required": ["label_expression"],
                        "properties": {"label_expression": {"type": "string", "minLength": 1}},
                    },
                    {
                        "required": ["grid_limit"],
                        "properties": {"grid_limit": {"not": {"type": "null"}}},
                    },
                ],
                "allOf": [
                    {"not": {"required": ["field_labels", "omit_field_labels"]}},
                    {"not": {"required": ["title", "title_expression"]}},
                    {
                        "if": {
                            "required": ["layout_order"],
                            "properties": {"layout_order": {"type": "string"}},
                        },
                        "then": {
                            "required": ["layout"],
                            "properties": {"layout": {"const": "grid"}},
                        },
                    },
                    {
                        "if": {
                            "required": ["histogram"],
                            "properties": {"histogram": {"const": True}},
                        },
                        "then": {
                            "required": ["frequency"],
                            "properties": {"frequency": {"enum": ["count", "percent"]}},
                        },
                    },
                    {
                        "if": {
                            "required": ["grid_limit"],
                            "properties": {"grid_limit": {"not": {"type": "null"}}},
                        },
                        "then": {
                            "required": ["layout", "layout_order"],
                            "properties": {
                                "layout": {"const": "grid"},
                                "layout_order": {"enum": ["row", "column"]},
                            },
                        },
                    },
                ],
            },
        )
    )

    search_enabled: bool | None = Field(default=None, strict=True)
    wildcard_search: bool | None = Field(default=None, strict=True)
    checkboxes: bool | None = Field(default=None, strict=True)
    auto_confirm: bool | None = Field(default=None, strict=True)
    frequency: Literal["none", "count", "percent"] | None = None
    histogram: bool | None = Field(default=None, strict=True)
    layout: Literal["single_column", "grid"] | None = None
    layout_order: Literal["row", "column"] | None = None
    grid_limit: Literal["auto"] | Annotated[int, Field(strict=True, ge=1, le=100)] | None = None
    dense: bool | None = Field(default=None, strict=True)
    #: A Qlik-built filter titles its child separately from the dimension label:
    #: either a literal string or an expression such as ``$(t.Month)``.
    title: str | None = Field(default=None, min_length=1)
    title_expression: str | None = Field(default=None, min_length=1)
    field_labels: list[str] | None = Field(default=None)
    omit_field_labels: Literal[True] | None = None
    label_expression: str | None = Field(default=None, min_length=1)
    sort_criterion: PivotSortCriterionSpec | None = None
    show_details: bool | None = Field(default=None, strict=True)
    show_details_expression: bool | None = Field(default=None, strict=True)

    @model_validator(mode="after")
    def nonempty(self) -> ListboxOptionsSpec:
        if all(
            value is None
            for value in (
                self.search_enabled,
                self.wildcard_search,
                self.checkboxes,
                self.auto_confirm,
                self.frequency,
                self.layout,
                self.layout_order,
                self.grid_limit,
                self.dense,
                self.histogram,
                self.title,
                self.title_expression,
                self.field_labels,
                self.omit_field_labels,
                self.label_expression,
                self.sort_criterion,
                self.show_details,
                self.show_details_expression,
            )
        ):
            raise ValueError("Listbox options must declare at least one setting.")
        if self.omit_field_labels is not None and self.field_labels is not None:
            raise ValueError("omit_field_labels cannot be combined with field_labels.")
        if self.layout_order is not None and self.layout != "grid":
            raise ValueError("Listbox layout_order requires grid layout.")
        if self.grid_limit is not None and (self.layout != "grid" or self.layout_order is None):
            raise ValueError("Listbox grid_limit requires grid layout and layout_order.")
        if self.title is not None and self.title_expression is not None:
            raise ValueError("A listbox title declares a literal or an expression, not both.")
        if self.histogram is True and self.frequency not in ("count", "percent"):
            raise ValueError("Listbox histogram requires count or percent frequency.")
        return self

    @model_serializer(mode="wrap")
    def serialize_options(self, handler: Any) -> dict[str, Any]:
        return {key: value for key, value in handler(self).items() if value is not None}


class LineSeriesStyleSpec(StrictBaseModel):
    """Native per-measure line styling with explicit Qlik defaults."""

    curve: Literal["linear", "monotone"] = "linear"
    thickness: int = Field(default=1, strict=True, ge=1, le=5)
    line_type: Literal["solid", "dashed"] = "solid"
    point_size: (
        Annotated[
            float,
            Field(strict=True, allow_inf_nan=False, ge=0),
            BeforeValidator(_exact_float_integer),
        ]
        | None
    ) = None

    @model_serializer(mode="wrap")
    def serialize_style(self, handler: Any) -> dict[str, Any]:
        return {key: value for key, value in handler(self).items() if value is not None}


def _validate_selection_field(value: str) -> str:
    """Refuse blank or padded field references in a selection action."""
    if not value.strip() or value != value.strip():
        raise ValidationError("Selection action fields must be non-empty and trimmed.")
    return value


class SelectValuesActionSpec(StrictBaseModel):
    """A native Qlik button action that selects fixed values in one field."""

    action: Literal["select_values"]
    field: str = Field(min_length=1)
    values: list[str] = Field(min_length=1)

    @field_validator("field")
    @classmethod
    def validate_field_name(cls, value: str) -> str:
        return _validate_selection_field(value)

    @field_validator("values")
    @classmethod
    def validate_values(cls, values: list[str]) -> list[str]:
        if any(not value or ";" in value for value in values):
            raise ValidationError(
                "Selected values must be non-empty and cannot contain semicolons."
            )
        if len(values) != len(set(values)):
            raise ValidationError("Selected values must be unique.")
        return values


class ClearFieldActionSpec(StrictBaseModel):
    """A native Qlik button action that clears selections in one field."""

    action: Literal["clear_field"]
    field: str = Field(min_length=1)

    @field_validator("field")
    @classmethod
    def validate_field_name(cls, value: str) -> str:
        return _validate_selection_field(value)


class ClearAllActionSpec(StrictBaseModel):
    """A native Qlik button action that clears unlocked selections app-wide."""

    action: Literal["clear_all"]


class AllFieldLockActionSpec(StrictBaseModel):
    """Lock or unlock selections across fields in the default state."""

    action: Literal["lock_all", "unlock_all"]


class SelectionHistoryActionSpec(StrictBaseModel):
    """Move through the current Qlik selection history."""

    action: Literal["selection_back", "selection_forward"]


class FieldSelectionActionSpec(StrictBaseModel):
    """A native selection operation scoped to a named field."""

    action: Literal[
        "select_all",
        "select_possible",
        "select_excluded",
        "select_alternative",
        "clear_all_but_field",
        "lock_field",
        "unlock_field",
    ]
    field: str = Field(min_length=1)

    @field_validator("field")
    @classmethod
    def validate_field_name(cls, value: str) -> str:
        return _validate_selection_field(value)


class FieldSearchActionSpec(StrictBaseModel):
    """Select or toggle values using a literal Qlik search pattern."""

    action: Literal["select_matching", "toggle_matching"]
    field: str = Field(min_length=1)
    search: str = Field(min_length=1, max_length=1000)

    @field_validator("field")
    @classmethod
    def validate_field_name(cls, value: str) -> str:
        return _validate_selection_field(value)

    @field_validator("search")
    @classmethod
    def validate_search(cls, value: str) -> str:
        if (
            not value.strip()
            or value != value.strip()
            or value.startswith("=")
            or "$" in value
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
        ):
            raise ValidationError("Search must be a literal, single-line Qlik search pattern.")
        return value


class ApplyBookmarkActionSpec(StrictBaseModel):
    """Apply an existing bookmark in the target app, identified by its stable ID."""

    action: Literal["apply_bookmark"]
    bookmark_id: str = Field(min_length=1)

    @field_validator("bookmark_id")
    @classmethod
    def validate_bookmark_id(cls, value: str) -> str:
        if not value.strip() or value != value.strip() or value.startswith("="):
            raise ValidationError("Bookmark IDs must be non-empty, trimmed literal IDs.")
        return value


class ReloadActionSpec(StrictBaseModel):
    """Trigger an explicit user-initiated app reload from a native button."""

    action: Literal["reload"]
    partial: bool = Field(default=False, strict=True)


ButtonActionSpec = (
    SetVariableActionSpec
    | SelectValuesActionSpec
    | ClearFieldActionSpec
    | ClearAllActionSpec
    | AllFieldLockActionSpec
    | SelectionHistoryActionSpec
    | FieldSelectionActionSpec
    | FieldSearchActionSpec
    | ApplyBookmarkActionSpec
    | ReloadActionSpec
)


class TableColumnWidthSpec(StrictBaseModel):
    """Native per-column width for a table or pivot field."""

    type: Literal["auto", "fit_to_content", "pixels", "percentage"]
    pixels: StrictInt | None = Field(default=None, ge=20, le=2000)
    percentage: StrictInt | StrictFloat | None = None

    @model_serializer(mode="wrap")
    def serialize_width(self, handler: Any) -> dict[str, Any]:
        return {key: value for key, value in handler(self).items() if value is not None}

    @model_validator(mode="after")
    def validate_width(self) -> TableColumnWidthSpec:
        if self.percentage is not None and not 0 < self.percentage <= 100:
            raise ValidationError(
                "Percentage column widths must be greater than 0 and at most 100."
            )
        if self.type == "pixels":
            if self.pixels is None or self.percentage is not None:
                raise ValidationError("Pixel column widths require only 'pixels'.")
        elif self.type == "percentage":
            if self.percentage is None or self.pixels is not None:
                raise ValidationError("Percentage column widths require only 'percentage'.")
        elif self.pixels is not None or self.percentage is not None:
            raise ValidationError("Auto and content-fit column widths take no numeric value.")
        return self


class TableLinkSpec(StrictBaseModel):
    """Render a table dimension as a link to an expression-derived URL."""

    url_expression: str = Field(min_length=2, pattern=r"^=\s*\S")
    label: str | None = Field(default=None, min_length=1, max_length=256)
    label_expression: str | None = Field(default=None, min_length=2, pattern=r"^=\s*\S")
    field_dependencies: list[FieldDependency] = Field(
        max_length=40, json_schema_extra={"uniqueItems": True}
    )

    @model_serializer(mode="wrap")
    def serialize_link(self, handler: Any) -> dict[str, Any]:
        return {key: value for key, value in handler(self).items() if value is not None}

    @model_validator(mode="after")
    def validate_link(self) -> TableLinkSpec:
        if not self.url_expression.startswith("=") or not self.url_expression[1:].strip():
            raise ValidationError("Table link URL expressions must start with '=' and be nonblank.")
        if self.label_expression is not None and (
            not self.label_expression.startswith("=") or not self.label_expression[1:].strip()
        ):
            raise ValidationError(
                "Table link label expressions must start with '=' and be nonblank."
            )
        if self.label is not None and self.label_expression is not None:
            raise ValidationError("Use either a literal or expression table link label.")
        if self.label is not None and (
            self.label.startswith("=")
            or any(ord(char) < 32 or ord(char) == 127 for char in self.label)
        ):
            raise ValidationError("Table link labels must be literal display text.")
        if len(set(self.field_dependencies)) != len(self.field_dependencies) or any(
            field != field.strip() for field in self.field_dependencies
        ):
            raise ValidationError("Table link dependencies must be unique, trimmed fields.")
        return self


class TableMiniChartSpec(StrictBaseModel):
    """One native mini-chart on a table measure column."""

    type: Literal["sparkline", "dots", "bars", "posNeg"]
    dimension_field: FieldDependency
    show_dots: bool | None = Field(default=None, strict=True)
    y_axis_scale: Literal["local", "global"] | None = None
    y_axis_position: Literal["auto", "zeroBaseline", "zeroCenter"] | None = None

    @model_serializer(mode="wrap")
    def serialize_mini_chart(self, handler: Any) -> dict[str, Any]:
        return {key: value for key, value in handler(self).items() if value is not None}

    @model_validator(mode="after")
    def validate_mini_chart(self) -> TableMiniChartSpec:
        if self.dimension_field.startswith("=") or any(
            ord(char) < 32 or ord(char) == 127 for char in self.dimension_field
        ):
            raise ValidationError("Mini-chart dimensions require a literal model field.")
        if self.show_dots is not None and self.type != "sparkline":
            raise ValidationError("show_dots is supported only for sparkline mini-charts.")
        if self.type == "posNeg" and (
            self.y_axis_scale is not None or self.y_axis_position is not None
        ):
            raise ValidationError("Positive/negative mini-charts do not have a y-axis.")
        return self


class TableColumnNumberFormatSpec(StrictBaseModel):
    """Explicit Qlik number format for one numeric column.

    The preset ``format`` covers the common cases; this block covers the rest
    (a house currency pattern, a compact date, an unthousands-ed identifier)
    without letting a blueprint hand the compiler an unvalidated ``qNumFormat``.
    """

    type: Literal["fixed", "money", "date", "timestamp"] = "fixed"
    pattern: str = Field(min_length=1, max_length=64)
    decimals: StrictInt | None = Field(default=None, ge=0, le=9)
    use_thousands: bool = False
    decimal_separator: Literal[",", "."] = ","
    thousands_separator: Literal[" ", "'", ".", ","] = " "

    @model_validator(mode="after")
    def validated_format(self) -> TableColumnNumberFormatSpec:
        if not self.pattern.strip() or self.pattern != self.pattern.strip():
            raise ValidationError("Number-format patterns must be trimmed and nonblank.")
        if any(ord(char) < 32 for char in self.pattern):
            raise ValidationError("Number-format patterns cannot contain control characters.")
        explicit = [
            name
            for name, is_set in (
                ("decimals", self.decimals is not None),
                ("use_thousands", self.use_thousands),
                ("decimal_separator", self.decimal_separator != ","),
                ("thousands_separator", self.thousands_separator != " "),
            )
            if is_set
        ]
        if self.type in ("fixed", "money"):
            if self.decimal_separator == self.thousands_separator:
                raise ValidationError("Decimal and thousands separators must differ.")
            return self
        # Date and timestamp patterns are literals: the engine ignores digit
        # settings there, so accepting them would be a silent no-op. Values, not
        # `model_fields_set`, decide this: `compile_spec` re-parses a model dump
        # that always carries the defaults.
        if explicit:
            raise ValidationError(
                "Date and timestamp formats ignore "
                + ", ".join(explicit)
                + "; declare only 'type' and 'pattern' for those."
            )
        return self


class TableColumnSpec(StrictBaseModel):
    """Styling for one dimension or measure column on a table or pivot."""

    format: MeasureFormat | None = None
    number_format: TableColumnNumberFormatSpec | None = None
    background_expression: str | None = Field(default=None, min_length=1)
    text_expression: str | None = Field(default=None, min_length=1)
    text_style_expression: str | None = Field(default=None, min_length=1)
    align: Literal["left", "center", "right"] | None = None
    width: StrictInt | None = Field(default=None, ge=20, le=2000)
    column_width: TableColumnWidthSpec | None = None
    show_condition: str | None = Field(default=None, min_length=2)
    mini_chart: TableMiniChartSpec | None = None
    link: TableLinkSpec | None = None
    total: Literal["expression", "sum_of_rows"] | None = Field(
        default=None,
        description=(
            "How the table's total row aggregates this measure column: 'expression' evaluates "
            "the measure expression in total context, 'sum_of_rows' adds the displayed rows "
            "(Qlik qBrutalSum). Omission keeps the Engine default."
        ),
    )
    field_dependencies: list[FieldDependency] | None = Field(
        default=None, max_length=40, json_schema_extra={"uniqueItems": True}
    )

    @model_serializer(mode="wrap")
    def serialize_column(self, handler: Any) -> dict[str, Any]:
        return {key: value for key, value in handler(self).items() if value is not None}

    @model_validator(mode="after")
    def meaningful_style(self) -> TableColumnSpec:
        if self.width is not None and self.column_width is not None:
            raise ValidationError("Use either legacy pixel 'width' or 'column_width', not both.")
        if self.format is not None and self.number_format is not None:
            raise ValidationError("Use either preset 'format' or 'number_format', not both.")
        if not any(
            value is not None
            for value in (
                self.format,
                self.number_format,
                self.background_expression,
                self.text_expression,
                self.text_style_expression,
                self.align,
                self.width,
                self.column_width,
                self.show_condition,
                self.mini_chart,
                self.link,
                self.total,
            )
        ):
            raise ValidationError("Column styling must define at least one option.")
        for expression in (
            self.background_expression,
            self.text_expression,
            self.text_style_expression,
        ):
            if expression is not None and not expression.strip():
                raise ValidationError("Column color expressions must be nonblank.")
        if self.show_condition is not None and (
            not self.show_condition.startswith("=") or not self.show_condition[1:].strip()
        ):
            raise ValidationError("Column show conditions must start with '=' and be nonblank.")
        if (
            self.background_expression is not None
            or self.text_expression is not None
            or self.text_style_expression is not None
            or self.show_condition is not None
        ) and self.field_dependencies is None:
            raise ValidationError(
                "Column expressions require field_dependencies; use [] for constants."
            )
        if self.field_dependencies is not None and (
            len(self.field_dependencies) != len(set(self.field_dependencies))
            or any(value != value.strip() for value in self.field_dependencies)
        ):
            raise ValidationError("Column dependencies must be unique, trimmed fields.")
        return self


class ContainerTabSpec(StrictBaseModel):
    """A labelled reference to one visualization declared on the same sheet."""

    object: str
    label: str = Field(min_length=1, max_length=120, pattern=r"\S")
    show_condition: ChartShowConditionSpec | None = None

    @field_validator("object")
    @classmethod
    def validate_object(cls, value: str) -> str:
        return validate_identifier(value, "container tab object")


class LayoutContainerItemSpec(StrictBaseModel):
    """A positioned child visualization inside a layout container.

    ``bounds`` are percentages of the container canvas: ``[x, y, width, height]``
    with the origin at the top-left corner.
    """

    object: str
    label: str = Field(min_length=1, max_length=120, pattern=r"\S")
    bounds: list[FiniteNumber] = Field(min_length=4, max_length=4)
    show_condition: ChartShowConditionSpec | None = None

    @field_validator("object")
    @classmethod
    def validate_object(cls, value: str) -> str:
        return validate_identifier(value, "layout-container child object")

    @model_validator(mode="after")
    def validate_bounds(self) -> LayoutContainerItemSpec:
        x, y, width, height = self.bounds
        if x < 0 or y < 0 or width <= 0 or height <= 0 or x + width > 100 or y + height > 100:
            raise ValidationError("Layout-container bounds must fit within its 0-100% canvas.")
        return self


class TableSortKeySpec(StrictBaseModel):
    """One column in a table's ordered sort priority list.

    The first key is the primary sort; each later key breaks the ties of the keys
    before it. ``direction`` defaults to ascending. A dimension key may set
    ``mode`` to override its master dimension's sort mode for this table.
    """

    column: str = Field(min_length=1)
    direction: SortDirection = "asc"
    mode: DimensionSortMode | None = None

    @field_validator("column")
    @classmethod
    def reject_blank_column(cls, value: str) -> str:
        if not value.strip():
            raise ValidationError("Sort key columns must be nonblank.")
        return value


#: Chart types that expose an axis (y-axis bounds, axis labels).
_AXIS_TYPES = ("line", "bar", "combo", "scatter")

#: Chart types whose definition carries a visual show condition. The wider Qlik
#: vocabulary (gauge, map, boxplot, ...) opens up as those types are compiled.
_SHOW_CONDITION_TYPES = (
    "kpi",
    "gauge",
    "bullet",
    "line",
    "bar",
    "pie",
    "histogram",
    "distribution",
    "boxplot",
    "waterfall",
    "mekko",
    "treemap",
    "combo",
    "scatter",
)

#: Chart types that render a native legend.
_LEGEND_TYPES = ("line", "bar", "pie", "combo", "scatter", "waterfall", "treemap")

#: Chart types that render measure reference lines.
_REFERENCE_LINE_TYPES = (
    "gauge",
    "histogram",
    "line",
    "bar",
    "combo",
    "scatter",
    "waterfall",
    "boxplot",
)

#: Dimension-axis reference lines.
_DIMENSION_REFERENCE_LINE_TYPES = ("line", "bar", "combo")


#: Fields that belong to one visual type (or a small set of them). The parser refuses
#: them elsewhere, and ``schema.py`` turns the same table into editor clauses, so the
#: editor cannot drift from the compiler on this family.
_BOUND_OBJECT_METADATA = frozenset(
    {
        "type",
        "field_dependencies",
        "position",
        "show_titles",
        "title",
        "title_expression",
        "subtitle",
        "subtitle_expression",
        "footnote",
        "footnote_expression",
    }
)


_DATE_PICKER_FIELDS = _BOUND_OBJECT_METADATA | {"date_field", "date_picker_mode"}
_MAP_OPTION_FIELDS = (
    "map_layers",
    "map_show_scale_bar",
    "map_scale_bar_units",
    "map_navigation",
    "map_auto_zoom_on_selection",
    "map_show_debug_info",
)
_MAP_FIELDS = _BOUND_OBJECT_METADATA | set(_MAP_OPTION_FIELDS)


_TABLE_TOTAL_FIELDS = (
    "table_totals_position",
    "table_totals_label",
    "table_totals_label_expression",
)

_SCATTER_OPTION_FIELDS = (
    "scatter_x_axis_display",
    "scatter_y_axis_display",
    "x_axis_min",
    "x_axis_max",
    "scatter_bubble_size",
    "scatter_bubble_range",
)


_OBJECT_TYPE_FIELDS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (_MAP_OPTION_FIELDS, ("map",)),
    (("date_field", "date_picker_mode"), ("date_picker",)),
    (("show_totals", "table_pagination", *_TABLE_TOTAL_FIELDS), TABLE_OBJECT_TYPES),
    (("chart_exploration", "straight_table_style"), ("straight_table",)),
    (("suppress_zero_values",), (*TABLE_OBJECT_TYPES, "pivot", "bullet")),
    (
        (
            "bullet_target",
            "bullet_target_color",
            "bullet_min",
            "bullet_max",
            "bullet_orientation",
            "bullet_common_range",
        ),
        ("bullet",),
    ),
    (("pie_as_donut", "pie_auto", "pie_label_mode"), ("pie",)),
    (("histogram_bins", "histogram_bar_color", "histogram_show_labels"), ("histogram",)),
    (("distribution_presentation",), ("distribution",)),
    (("boxplot",), ("boxplot",)),
    (("waterfall_operations",), ("waterfall",)),
    (
        (
            "gauge_type",
            "gauge_angle",
            "gauge_min",
            "gauge_max",
            "gauge_min_expression",
            "gauge_max_expression",
            "gauge_orientation",
            "gauge_show_details",
            "gauge_value_mode",
            "gauge_max_segments",
        ),
        ("gauge",),
    ),
    (
        (
            "top_n",
            "others_label",
            "others_label_expression",
            "sort_by",
            "sort_keys",
            "column_order",
        ),
        TABLE_OBJECT_TYPES,
    ),
    (
        (
            "table_horizontal_scroll",
            "table_lock_first_column",
            "table_lock_first_column_touch",
            "table_wrap_cells",
            "table_wrap_headers",
        ),
        ("table",),
    ),
    (("container_borders",), ("container",)),
    (
        (
            "container_show_tabs",
            "container_use_dropdown",
            "container_use_scroll_buttons",
            "container_show_icons",
            "container_show_details",
            "container_disable_nav_menu",
        ),
        ("container",),
    ),
    (("line_grid_spacing",), ("line",)),
    (("grid_spacing",), ("line", "bar", "scatter")),
    (
        (
            "line_show_points",
            "line_show_labels",
            "line_style",
            "line_series_styles",
            "line_stacked_area",
            "line_separate_stacking",
            "line_prefer_continuous_axis",
        ),
        ("line",),
    ),
    (("bar_show_total_labels", "bar_show_segment_labels", "grouping"), ("bar",)),
    (("scatter_labels", *_SCATTER_OPTION_FIELDS), ("scatter",)),
    (("cell_background_expression",), ("pivot",)),
    (("null_mode",), ("line", "combo")),
    (("series",), ("combo",)),
    (("orientation",), ("bar", "combo")),
    (
        (
            "x_axis_label",
            "y_axis_label",
            "y_axis_min",
            "y_axis_max",
            "dimension_axis_display",
            "measure_axis_display",
        ),
        ("line", "bar", "combo", "scatter"),
    ),
    (("legend",), _LEGEND_TYPES),
    (
        ("secondary_axis_display", "secondary_axis_min", "secondary_axis_max"),
        ("combo",),
    ),
    (("markdown",), ("text",)),
    (("show_details",), (*TABLE_OBJECT_TYPES, "pivot")),
    (("cell_type",), ("kpi",)),
    (
        ("dimension_auto_sort",),
        ("table", "straight_table", "pivot", "filter", "listbox"),
    ),
    (("pivot_sort_criterion",), ("pivot",)),
    (
        ("renderer_version",),
        ("filter", "button", "kpi", "line", "bar", "pie"),
    ),
    (("layout_behavior",), ("kpi",)),
    (("listbox_ids",), ("filter",)),
    (("layout_items",), ("layout_container",)),
    (
        (
            "kpi_text_align",
            "kpi_font_size",
            "kpi_show_measure_title",
            "kpi_link_sheet",
            "kpi_link_new_tab",
        ),
        ("kpi",),
    ),
    (("search_enabled", "wildcard_search", "listbox_options"), ("filter", "listbox")),
    (("show_labels",), ("bar", "treemap")),
    (
        ("navigation", "enable_condition", "button_label", "button_actions"),
        ("button",),
    ),
    (("pivot",), ("pivot",)),
    (
        ("calculation_condition",),
        (
            "kpi",
            "bullet",
            "histogram",
            "distribution",
            "boxplot",
            "waterfall",
            "mekko",
            "treemap",
            "line",
            "bar",
            "combo",
            "scatter",
            *TABLE_OBJECT_TYPES,
            "pivot",
        ),
    ),
    (("sort_by_measure",), ("bar", "combo", *TABLE_OBJECT_TYPES, "pivot")),
    (("show_conditions", "show_condition"), _SHOW_CONDITION_TYPES),
)


def _type_field_guard(
    field: str, allowed: tuple[str, ...], default: Any
) -> Callable[[ObjectSpec], bool]:
    """Refuse one type-specific field on a type that does not own it.

    "Declared" means the value differs from the field's own default, so a field that
    defaults to ``False`` is only refused when the author actually sets it.
    """

    def violated(spec: ObjectSpec) -> bool:
        return getattr(spec, field) != default and spec.type not in allowed

    return violated


def _type_owner_label(allowed: tuple[str, ...]) -> str:
    names = list(allowed)
    if len(names) == 1:
        return f"{names[0]} objects"
    if len(names) == 2:
        return f"{names[0]} and {names[1]} objects"
    return f"{', '.join(names[:-1])}, and {names[-1]} objects"


#: Generated from ``_OBJECT_TYPE_FIELDS`` so the parser and the editor schema cannot
#: disagree about which type owns which field. Hand-written guards above keep their
#: own wording; these only catch pairs those guards miss.
_BUTTON_FIELD_GUARDS: tuple[tuple[str, Callable[[ObjectSpec], bool]], ...] = (
    (
        "'button_label' is supported only on button objects.",
        lambda spec: spec.button_label is not None and spec.type != "button",
    ),
    (
        "Visual show conditions require a supported hypercube visualization.",
        lambda spec: spec.show_conditions is not None and spec.type not in _SHOW_CONDITION_TYPES,
    ),
    (
        "Chart show condition must resolve to one dimension or measure.",
        lambda spec: (
            spec.show_conditions is not None
            and any(
                [*spec.resolved_dimensions(), *spec.resolved_measures()].count(key) != 1
                for key in spec.show_conditions
            )
        ),
    ),
    (
        "Bar and line tooltips cannot use conditional dimensions.",
        lambda spec: (
            spec.tooltip is not None
            and spec.type in ("bar", "line")
            and bool(set(spec.show_conditions or {}) & set(spec.resolved_dimensions()))
        ),
    ),
    (
        "Pivot options require a pivot object.",
        lambda spec: spec.pivot is not None and spec.type != "pivot",
    ),
    (
        "Pivot total dimensions must be present on the object.",
        lambda spec: (
            spec.pivot is not None
            and not set(spec.pivot.total_dimensions).issubset(spec.resolved_dimensions())
        ),
    ),
    (
        "Pivot total labels must refer to dimensions with enabled subtotals.",
        lambda spec: (
            spec.pivot is not None
            and not set(spec.pivot.total_labels).issubset(spec.pivot.total_dimensions)
        ),
    ),
    (
        "Pivot column_dimension_order must list every column dimension exactly once.",
        lambda spec: (
            spec.pivot is not None
            and spec.pivot.column_dimension_order is not None
            and (
                len(spec.pivot.column_dimension_order)
                != len(set(spec.pivot.column_dimension_order))
                or set(spec.pivot.column_dimension_order) != set(spec.column_dimensions or [])
            )
        ),
    ),
    (
        "Pivot sort_by_first_measure requires every dimension to be a row dimension.",
        lambda spec: (
            spec.pivot is not None
            and spec.pivot.sort_by_first_measure is not None
            and bool(spec.column_dimensions)
        ),
    ),
    (
        "Pivot sort_by_first_measure requires at least one subtotal dimension.",
        lambda spec: (
            spec.pivot is not None
            and spec.pivot.sort_by_first_measure is not None
            and not spec.pivot.total_dimensions
        ),
    ),
    (
        "Pivot sort_by_first_measure cannot be combined with sort_by_measure.",
        lambda spec: (
            spec.pivot is not None
            and spec.pivot.sort_by_first_measure is not None
            and spec.sort_by_measure is not None
        ),
    ),
    (
        "'button_actions' is supported only on button objects.",
        lambda spec: spec.button_actions is not None and spec.type != "button",
    ),
)

_TYPE_FIELD_GUARDS: tuple[tuple[str, Callable[[ObjectSpec], bool]], ...] = (
    (
        "'chart_exploration' requires a straight_table object.",
        lambda spec: spec.chart_exploration is not None and spec.type != "straight_table",
    ),
    (
        "'show_totals' is supported only on table objects.",
        lambda spec: spec.show_totals is not None and spec.type not in TABLE_OBJECT_TYPES,
    ),
    (
        "'suppress_zero_values' is supported only on table, pivot, and bullet objects.",
        lambda spec: (
            spec.suppress_zero_values and spec.type not in (*TABLE_OBJECT_TYPES, "pivot", "bullet")
        ),
    ),
    (
        "'tabs'/'default_tab'/'container_borders' and the container_* settings are supported "
        "only on container objects.",
        lambda spec: (
            spec.type != "container"
            and (
                spec.tabs is not None
                or spec.default_tab is not None
                or spec.container_borders is not None
                or any(
                    value is not None
                    for value in (
                        spec.container_show_tabs,
                        spec.container_use_dropdown,
                        spec.container_use_scroll_buttons,
                        spec.container_show_icons,
                        spec.container_show_details,
                        spec.container_disable_nav_menu,
                    )
                )
            )
        ),
    ),
    (
        "'line_grid_spacing' requires a line object.",
        lambda spec: spec.line_grid_spacing is not None and spec.type != "line",
    ),
    (
        "'grid_spacing' requires a line, bar, or scatter object.",
        lambda spec: spec.grid_spacing is not None and spec.type not in ("line", "bar", "scatter"),
    ),
    (
        "Choose one grid spacing setting.",
        lambda spec: spec.grid_spacing is not None and spec.line_grid_spacing is not None,
    ),
    (
        "Axis display settings require a chart with axes.",
        lambda spec: (
            spec.type not in ("line", "bar", "combo", "scatter")
            and any(
                value is not None
                for value in (
                    spec.dimension_axis_display,
                    spec.measure_axis_display,
                )
            )
        ),
    ),
    (
        "'secondary_axis_display'/'secondary_axis_min'/'secondary_axis_max' require a combo chart.",
        lambda spec: (
            spec.type != "combo"
            and any(
                value is not None
                for value in (
                    spec.secondary_axis_display,
                    spec.secondary_axis_min,
                    spec.secondary_axis_max,
                )
            )
        ),
    ),
    (
        "Chart details are supported only on line and bar charts.",
        lambda spec: spec.chart_show_details is not None and spec.type not in ("line", "bar"),
    ),
    (
        "'line_show_points'/'line_show_labels' are supported only on line charts.",
        lambda spec: (
            spec.type != "line"
            and (spec.line_show_points is not None or spec.line_show_labels is not None)
        ),
    ),
    (
        "'bar_show_total_labels'/'bar_show_segment_labels' are supported only on bar charts.",
        lambda spec: (
            spec.type != "bar"
            and (spec.bar_show_total_labels is not None or spec.bar_show_segment_labels is not None)
        ),
    ),
    (
        "Custom tooltips require a bar, line, or combo chart with a dimension.",
        lambda spec: (
            spec.tooltip is not None
            and (spec.type not in ("bar", "line", "combo") or not spec.resolved_dimensions())
        ),
    ),
    (
        "'color' is supported only on kpi, line, bar, pie, combo, scatter, bullet, and treemap charts.",
        lambda spec: (
            spec.color is not None
            and spec.type
            not in ("kpi", "line", "bar", "pie", "combo", "scatter", "bullet", "treemap")
        ),
    ),
    (
        "A KPI takes only a single declared colour; use thresholds for bands.",
        lambda spec: spec.color is not None and spec.type == "kpi" and spec.color.mode != "single",
    ),
    (
        "Set either a color or thresholds, not both.",
        lambda spec: (
            spec.color is not None and spec.thresholds is not None and spec.type != "bullet"
        ),
    ),
    (
        "Bullet charts support only a fixed measure-bar color.",
        lambda spec: (
            spec.type == "bullet" and spec.color is not None and spec.color.mode != "single"
        ),
    ),
    (
        "'navigation'/'enable_condition' are supported only on button objects.",
        lambda spec: (
            (spec.navigation is not None or spec.enable_condition is not None)
            and spec.type != "button"
        ),
    ),
    (
        "'markdown' is supported only on text objects.",
        lambda spec: spec.markdown is not None and spec.type != "text",
    ),
    (
        "'layout_items' is supported only on layout_container objects.",
        lambda spec: spec.layout_items is not None and spec.type != "layout_container",
    ),
    (
        "'kpi_text_align'/'kpi_font_size'/'kpi_show_measure_title'/'kpi_background' are supported "
        "only on KPI objects.",
        lambda spec: (
            spec.type != "kpi"
            and (
                spec.kpi_text_align is not None
                or spec.kpi_font_size is not None
                or spec.kpi_show_measure_title is not None
                or spec.kpi_background is not None
            )
        ),
    ),
    (
        "The table_* presentation settings are supported only on table objects.",
        lambda spec: (
            spec.type != "table"
            and any(
                value is not None
                for value in (
                    spec.table_horizontal_scroll,
                    spec.table_lock_first_column,
                    spec.table_lock_first_column_touch,
                    spec.table_wrap_headers,
                    spec.table_wrap_cells,
                )
            )
        ),
    ),
    (
        "'kpi_link_sheet'/'kpi_link_new_tab' are supported only on KPI objects.",
        lambda spec: (
            (spec.kpi_link_sheet is not None or spec.kpi_link_new_tab is not None)
            and spec.type != "kpi"
        ),
    ),
    (
        "'search_enabled' is supported only on filter and listbox objects.",
        lambda spec: spec.search_enabled is not None and spec.type not in ("filter", "listbox"),
    ),
    (
        "'wildcard_search' is supported only on filter and listbox objects.",
        lambda spec: spec.wildcard_search is not None and spec.type not in ("filter", "listbox"),
    ),
    (
        "'listbox_options' is supported only on filter and listbox objects.",
        lambda spec: spec.listbox_options is not None and spec.type not in ("filter", "listbox"),
    ),
    (
        "'show_all_values' requires a chart, pivot, or table dimension.",
        lambda spec: (
            spec.show_all_values
            and spec.type not in ("bar", "combo", "line", "pivot", *TABLE_OBJECT_TYPES)
        ),
    ),
    (
        "'sort_by' is supported only on table objects.",
        lambda spec: spec.sort_by is not None and spec.type not in TABLE_OBJECT_TYPES,
    ),
    (
        "'sort_keys' is supported only on table objects.",
        lambda spec: spec.sort_keys is not None and spec.type not in TABLE_OBJECT_TYPES,
    ),
    (
        "'column_order' is supported only on table objects.",
        lambda spec: spec.column_order is not None and spec.type not in TABLE_OBJECT_TYPES,
    ),
    (
        "'suppress_missing' is supported only on charts with dimensions.",
        lambda spec: (
            spec.suppress_missing is not None
            and spec.type
            in (
                "histogram",
                "distribution",
                "boxplot",
                "waterfall",
                "kpi",
                "filter",
                "variable_input",
                "button",
            )
        ),
    ),
    (
        "'x_axis_label' is supported only on chart types with axes.",
        lambda spec: (
            spec.x_axis_label is not None
            and spec.type
            in (
                "kpi",
                "filter",
                "variable_input",
                "pivot",
                *TABLE_OBJECT_TYPES,
                "button",
            )
        ),
    ),
    (
        "'y_axis_label' is supported only on chart types with axes.",
        lambda spec: (
            spec.y_axis_label is not None
            and spec.type
            in (
                "kpi",
                "filter",
                "variable_input",
                "pivot",
                *TABLE_OBJECT_TYPES,
                "button",
            )
        ),
    ),
)

_AXIS_AND_CHART_FIELD_GUARDS: tuple[tuple[str, Callable[[ObjectSpec], bool]], ...] = (
    (
        "'y_axis_min'/'y_axis_max' are supported only on chart types with axes.",
        lambda spec: (
            (spec.y_axis_min is not None or spec.y_axis_max is not None)
            and spec.type not in _AXIS_TYPES
        ),
    ),
    (
        "'y_axis_min' must not exceed 'y_axis_max'.",
        lambda spec: (
            spec.y_axis_min is not None
            and spec.y_axis_max is not None
            and spec.y_axis_min > spec.y_axis_max
        ),
    ),
    (
        "'orientation' applies only to bar and combo objects.",
        lambda spec: spec.orientation is not None and spec.type not in ("bar", "combo"),
    ),
    (
        "'line_style' is supported only on line objects.",
        lambda spec: spec.line_style is not None and spec.type != "line",
    ),
    (
        "Scatter presentation settings require a scatter object.",
        lambda spec: spec.scatter_labels is not None and spec.type != "scatter",
    ),
    (
        "'line_series_styles' is supported only on line objects.",
        lambda spec: spec.line_series_styles is not None and spec.type != "line",
    ),
    (
        "Every line_series_styles key must reference a chart measure.",
        lambda spec: (
            spec.line_series_styles is not None
            and not set(spec.line_series_styles).issubset(spec.resolved_measures())
        ),
    ),
    (
        "Line presentation settings require a line object.",
        lambda spec: (
            spec.type != "line"
            and any(
                value is not None
                for value in (
                    spec.line_stacked_area,
                    spec.line_separate_stacking,
                    spec.line_prefer_continuous_axis,
                )
            )
        ),
    ),
    (
        "'line_stacked_area' requires line_style 'area'.",
        lambda spec: spec.line_stacked_area is not None and spec.line_style != "area",
    ),
    (
        "'null_mode' is supported only on line and combo objects.",
        lambda spec: spec.null_mode is not None and spec.type not in ("line", "combo"),
    ),
    (
        "'cell_background_expression' is supported only on pivot objects.",
        lambda spec: spec.cell_background_expression is not None and spec.type != "pivot",
    ),
    (
        "'grouping' is supported only on bar objects.",
        lambda spec: spec.grouping is not None and spec.type != "bar",
    ),
    (
        "'show_labels' applies only to bar and treemap objects.",
        lambda spec: spec.show_labels and spec.type not in ("bar", "treemap"),
    ),
    (
        "'sort_by_measure' is supported only on bar, combo, table, or pivot objects.",
        lambda spec: (
            spec.sort_by_measure is not None
            and spec.type not in ("bar", "combo", *TABLE_OBJECT_TYPES, "pivot")
        ),
    ),
    (
        "'series' is supported only on combo objects.",
        lambda spec: spec.series is not None and spec.type != "combo",
    ),
    (
        "'calculation_condition' requires a hypercube visualization.",
        lambda spec: spec.calculation_condition is not None and spec.type in ("filter", "listbox"),
    ),
    (
        "'show_condition' requires a chart type that compiles a visualization.",
        lambda spec: spec.show_condition is not None and spec.type not in _SHOW_CONDITION_TYPES,
    ),
    (
        "'legend' is supported only on bar, line, pie, combo, scatter, waterfall, or treemap objects.",
        lambda spec: spec.legend is not None and spec.type not in _LEGEND_TYPES,
    ),
    (
        "'period_role' applies only to objects with measures.",
        lambda spec: spec.period_role is not None and spec.type in ("filter", "listbox"),
    ),
    (
        "'period_dimension' applies only to trend objects.",
        lambda spec: spec.period_dimension is not None and spec.period_role != "trend",
    ),
    (
        "Combo objects use 'series', not 'measure'/'measures'.",
        lambda spec: (
            spec.type == "combo" and (spec.measure is not None or spec.measures is not None)
        ),
    ),
    (
        "Cannot specify both 'dimension' and 'dimensions' on an object.",
        lambda spec: spec.dimension is not None and spec.dimensions is not None,
    ),
    (
        "Cannot specify both 'measure' and 'measures' on an object.",
        lambda spec: spec.measure is not None and spec.measures is not None,
    ),
)

_SORT_EXCLUSIVITY_GUARDS: tuple[tuple[str, Callable[[ObjectSpec], bool]], ...] = (
    (
        "'sort_by' and 'sort_by_measure' are mutually exclusive.",
        lambda spec: spec.sort_by is not None and spec.sort_by_measure is not None,
    ),
    (
        "'sort_by' and 'sort_keys' are mutually exclusive.",
        lambda spec: spec.sort_by is not None and spec.sort_keys is not None,
    ),
    (
        "'sort_by_measure' and 'sort_keys' are mutually exclusive.",
        lambda spec: spec.sort_by_measure is not None and spec.sort_keys is not None,
    ),
)

_OTHERS_LABEL_GUARDS: tuple[tuple[str, Callable[[ObjectSpec], bool]], ...] = (
    (
        "'others_label' requires 'show_others'.",
        lambda spec: spec.others_label is not None and not spec.show_others,
    ),
    (
        "'others_label_expression' requires 'show_others'.",
        lambda spec: spec.others_label_expression is not None and not spec.show_others,
    ),
    (
        "Set only one of 'others_label' and 'others_label_expression'.",
        lambda spec: spec.others_label is not None and spec.others_label_expression is not None,
    ),
)


class StraightTableStyleSpec(StrictBaseModel):
    """Bounded shared header and cell styling for Qlik's native straight table."""

    _padding_token = (
        r"(?:0(?:px|em|rem|%)?|(?:[0-9]{1,2}(?:\.[0-9]{1,2})?|100(?:\.0{1,2})?)(?:px|em|rem|%))"
    )

    header_font_size: Annotated[int, Field(strict=True, ge=8, le=48)] | None = None
    header_font_color: HexColor | None = None
    content_font_size: Annotated[int, Field(strict=True, ge=8, le=48)] | None = None
    content_font_color: HexColor | None = None
    content_hover_effect: bool | None = Field(default=None, strict=True)
    content_hover_color: HexColor | None = None
    content_hover_font_color: HexColor | None = None
    content_padding: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        pattern=rf"^{_padding_token}(?: {_padding_token}){{0,3}}$",
        description=(
            "One to four nonnegative CSS padding values using 0, px, em, rem, or %; "
            "each numeric value is bounded at 100."
        ),
    )

    @model_serializer(mode="wrap")
    def serialize_style(self, handler: Any) -> dict[str, Any]:
        return {key: value for key, value in handler(self).items() if value is not None}

    @model_validator(mode="after")
    def validate_style(self) -> StraightTableStyleSpec:
        if not self.model_fields_set or not any(
            value is not None for value in self.__dict__.values()
        ):
            raise ValidationError("Straight-table style must declare at least one setting.")
        if (
            self.content_hover_color is not None or self.content_hover_font_color is not None
        ) and self.content_hover_effect is not True:
            raise ValidationError("Straight-table hover colors require content_hover_effect: true.")
        return self


_MAP_NONLITERAL_PATTERN = r"^=|\$\(|[\x00-\x1f\x7f]"


def _validate_map_field(value: str) -> str:
    if re.search(_MAP_NONLITERAL_PATTERN, value):
        raise ValidationError("Map layer fields must be literal model field names.")
    return value


MapField = Annotated[
    FieldDependency,
    AfterValidator(_validate_map_field),
    Field(json_schema_extra={"not": {"pattern": _MAP_NONLITERAL_PATTERN}}),
]


_MAP_EXPRESSION_CONTROL_PATTERN = r"[\x00-\x1f\x7f]"


class MapLayerMeasureSpec(StrictBaseModel):
    """One local map styling expression with declared source fields."""

    expression: str = Field(
        min_length=1,
        max_length=10_000,
        pattern=r"^\S(?:.*\S)?$",
        json_schema_extra={"not": {"pattern": _MAP_EXPRESSION_CONTROL_PATTERN}},
    )
    label: str = Field(
        min_length=1,
        max_length=256,
        pattern=r"^\S(?:.*\S)?$",
        json_schema_extra={"not": {"pattern": _MAP_EXPRESSION_CONTROL_PATTERN}},
    )
    field_dependencies: list[FieldDependency] = Field(json_schema_extra={"uniqueItems": True})

    @model_validator(mode="after")
    def validate_measure(self) -> MapLayerMeasureSpec:
        if any(
            re.search(_MAP_EXPRESSION_CONTROL_PATTERN, text)
            for text in (self.expression, self.label)
        ):
            raise ValidationError(
                "Map measure expressions and labels cannot contain control characters."
            )
        if len(self.field_dependencies) != len(set(self.field_dependencies)):
            raise ValidationError("Map measure field_dependencies cannot contain duplicates.")
        return self


class MapLayerSizeSpec(MapLayerMeasureSpec):
    """Point measure and optional increasing native bubble-size bounds."""

    range_bubble_sizes: list[Annotated[int, Field(strict=True, ge=1, le=100)]] | None = Field(
        default=None, min_length=2, max_length=2, json_schema_extra={"uniqueItems": True}
    )

    @model_validator(mode="after")
    def validate_range(self) -> MapLayerSizeSpec:
        if (
            self.range_bubble_sizes is not None
            and self.range_bubble_sizes[0] >= self.range_bubble_sizes[1]
        ):
            raise ValidationError("Map bubble size range must be increasing.")
        return self


class MapLayerMeasureColorSpec(MapLayerMeasureSpec):
    """Explicit measure for colouring point and area layers."""

    scheme: Literal["sg", "sc", "dg", "dc"] = "sg"
    reverse_scheme: bool = Field(default=False, strict=True)


class MapDataLayerSpec(StrictBaseModel):
    """Presentation common to local data layers."""

    location_field: MapField
    show: bool | None = Field(default=None, strict=True)
    opacity: Annotated[float, Field(strict=True, ge=0, le=1, allow_inf_nan=False)] | None = None
    include_null_values: bool | None = Field(default=None, strict=True)

    sort_expression: str | None = Field(
        default=None,
        min_length=2,
        max_length=10_000,
        pattern=r"^=\s*\S(?:.*\S)?$",
        exclude_if=lambda value: value is None,
        json_schema_extra={"not": {"type": "string", "pattern": _MAP_EXPRESSION_CONTROL_PATTERN}},
    )
    sort_field_dependencies: list[FieldDependency] | None = Field(
        default=None,
        json_schema_extra={"uniqueItems": True},
        exclude_if=lambda value: value is None,
    )
    sort_direction: Literal["asc", "desc"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def validate_layer_sort(self) -> MapDataLayerSpec:
        fields = self.sort_field_dependencies
        if self.sort_expression is None:
            if fields is not None or self.sort_direction is not None:
                raise ValidationError(
                    "Map sort dependencies and direction require sort_expression."
                )
        else:
            if re.search(_MAP_EXPRESSION_CONTROL_PATTERN, self.sort_expression):
                raise ValidationError("Map sort expressions cannot contain control characters.")
            if fields is None:
                raise ValidationError("Map sort_expression requires sort_field_dependencies.")
            if len(fields) != len(set(fields)):
                raise ValidationError("Map sort_field_dependencies cannot contain duplicates.")
        return self

    def styling_measures(self) -> list[tuple[str, MapLayerMeasureSpec]]:
        return []


class MapFixedColorLayerSpec(MapDataLayerSpec):
    """Local layer with a fixed colour available."""

    color: HexColor = "#4477AA"


class MapStyledLayerSpec(MapFixedColorLayerSpec):
    """Layers supporting optional measure-based colour."""

    color_by_measure: MapLayerMeasureColorSpec | None = None

    @model_validator(mode="after")
    def validate_color_mode(self) -> MapStyledLayerSpec:
        if self.color_by_measure is not None and "color" in self.model_fields_set:
            raise ValidationError("Choose a fixed map color or color_by_measure, not both.")
        return self

    @model_serializer(mode="wrap")
    def serialize_measure_style(self, handler: Any) -> dict[str, Any]:
        value = handler(self)
        for name in ("size_by", "color_by_measure"):
            if value.get(name) is None:
                value.pop(name, None)
        # The base model's implicit fixed color is not owned by a measure-colored layer.
        if self.color_by_measure is not None:
            value.pop("color", None)
        return value

    def styling_measures(self) -> list[tuple[str, MapLayerMeasureSpec]]:
        return (
            [("color_by_measure", self.color_by_measure)]
            if self.color_by_measure is not None
            else []
        )


class MapPointLayerSpec(MapStyledLayerSpec):
    """Points bound to an explicit pair of coordinate fields."""

    type: Literal["point"]
    latitude_field: MapField
    longitude_field: MapField
    size_by: MapLayerSizeSpec | None = None

    def styling_measures(self) -> list[tuple[str, MapLayerMeasureSpec]]:
        sizes = [("size_by", self.size_by)] if self.size_by is not None else []
        return [*sizes, *super().styling_measures()]


class MapLayerGeometryExpressionSpec(StrictBaseModel):
    """Calculated local geometry with explicit model-field dependencies."""

    expression: str = Field(
        min_length=1,
        max_length=10_000,
        pattern=r"^\S(?:.*\S)?$",
        json_schema_extra={"not": {"pattern": _MAP_EXPRESSION_CONTROL_PATTERN}},
    )
    field_dependencies: list[FieldDependency] = Field(json_schema_extra={"uniqueItems": True})

    @model_validator(mode="after")
    def validate_geometry(self) -> MapLayerGeometryExpressionSpec:
        if re.search(_MAP_EXPRESSION_CONTROL_PATTERN, self.expression):
            raise ValidationError("Map geometry expressions cannot contain control characters.")
        if len(self.field_dependencies) != len(set(self.field_dependencies)):
            raise ValidationError("Map geometry field_dependencies cannot contain duplicates.")
        return self


class MapAreaLayerSpec(MapStyledLayerSpec):
    """Areas bound to an explicit field or calculated geometry."""

    type: Literal["area"]
    geometry_field: MapField | None = None
    geometry_expression: MapLayerGeometryExpressionSpec | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )

    @model_validator(mode="after")
    def validate_area_geometry(self) -> MapAreaLayerSpec:
        if (self.geometry_field is None) == (self.geometry_expression is None):
            raise ValidationError(
                "Area layers require exactly one of geometry_field or geometry_expression."
            )
        return self


_MAP_LINE_ENDPOINT_FIELDS = (
    "end_location_field",
    "start_latitude_field",
    "start_longitude_field",
    "end_latitude_field",
    "end_longitude_field",
)


class MapLineLayerSpec(MapFixedColorLayerSpec):
    """Local routes, from geometry or a pair of fully bound coordinate endpoints."""

    type: Literal["line"]
    geometry_field: MapField | None = None
    geometry_expression: MapLayerGeometryExpressionSpec | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    end_location_field: MapField | None = None
    start_latitude_field: MapField | None = None
    start_longitude_field: MapField | None = None
    end_latitude_field: MapField | None = None
    end_longitude_field: MapField | None = None

    @model_validator(mode="after")
    def validate_line_fields(self) -> MapLineLayerSpec:
        endpoints = [getattr(self, name) for name in _MAP_LINE_ENDPOINT_FIELDS]
        if self.geometry_field is not None and self.geometry_expression is not None:
            raise ValidationError("Choose geometry_field or geometry_expression, not both.")
        if self.geometry_field is not None or self.geometry_expression is not None:
            if any(field is not None for field in endpoints):
                raise ValidationError("Choose line geometry or endpoint fields, not both.")
        else:
            if any(field is None for field in endpoints):
                raise ValidationError(
                    "Line layers require geometry_field, geometry_expression, or all five endpoint fields."
                )
            if len({self.location_field, *endpoints}) != len(endpoints) + 1:
                raise ValidationError(
                    "Line endpoint identity and coordinate fields must be distinct."
                )
        return self


class MapDensityLayerSpec(MapDataLayerSpec):
    """Density over a precomputed geo-point field, using the native ramp."""

    type: Literal["density"]


MapLayerSpec = Annotated[
    MapPointLayerSpec | MapAreaLayerSpec | MapLineLayerSpec | MapDensityLayerSpec,
    Field(discriminator="type"),
]


class BoxplotElementExpressionSpec(StrictBaseModel):
    """One custom box-plot calculation and its optional displayed name."""

    expression: str = Field(min_length=2, max_length=4000, pattern=r"^=\s*\S")
    name: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        json_schema_extra={
            "allOf": [{"pattern": r"^\S(?:.*\S)?$"}, {"not": {"pattern": r"[\x00-\x1f\x7f]"}}]
        },
    )

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str | None) -> str | None:
        if value is not None and (
            value != value.strip() or any(ord(char) < 32 or ord(char) == 127 for char in value)
        ):
            raise ValidationError("Box-plot element names must be trimmed single-line text.")
        return value


class BoxplotElementsSpec(StrictBaseModel):
    """Both whiskers and all three box values are required; outliers are optional."""

    first_whisker: BoxplotElementExpressionSpec
    box_start: BoxplotElementExpressionSpec
    box_middle: BoxplotElementExpressionSpec
    box_end: BoxplotElementExpressionSpec
    last_whisker: BoxplotElementExpressionSpec
    outliers: BoxplotElementExpressionSpec | None = None

    def configured(self) -> list[tuple[str, BoxplotElementExpressionSpec]]:
        elements = [
            ("first_whisker", self.first_whisker),
            ("box_start", self.box_start),
            ("box_middle", self.box_middle),
            ("box_end", self.box_end),
            ("last_whisker", self.last_whisker),
        ]
        if self.outliers is not None:
            elements.append(("outliers", self.outliers))
        return elements


class BoxplotOptionsSpec(StrictBaseModel):
    """Supported native box-plot calculations and presentation settings."""

    mode: Literal["tukey", "fractiles", "stdDev", "custom"] = "tukey"
    tukey: (
        Annotated[
            float,
            Field(strict=True, allow_inf_nan=False, gt=0, le=100),
            BeforeValidator(_exact_float_integer),
        ]
        | None
    ) = None
    fractiles: (
        Annotated[
            float,
            Field(strict=True, allow_inf_nan=False, ge=0, lt=0.5),
            BeforeValidator(_exact_float_integer),
        ]
        | None
    ) = None
    std_dev: StrictInt | None = Field(default=None, ge=1, le=10)
    elements: BoxplotElementsSpec | None = None
    orientation: Literal["vertical", "horizontal"] | None = None
    show_whiskers: bool | None = Field(default=None, strict=True)
    grid_spacing: Literal["auto", "none", "wide", "medium", "narrow"] | None = None

    @model_validator(mode="after")
    def validate_calculation_parameter(self) -> BoxplotOptionsSpec:
        parameters = {"tukey": self.tukey, "fractiles": self.fractiles, "stdDev": self.std_dev}
        selected = {name for name, value in parameters.items() if value is not None}
        if self.mode == "custom":
            if selected or self.elements is None:
                raise ValidationError(
                    "Custom box plots require elements and cannot declare preset parameters."
                )
        elif selected - {self.mode} or self.elements is not None:
            raise ValidationError(
                "Boxplot parameter must match its calculation mode; elements require custom mode."
            )
        return self


class DistributionPresentationSpec(StrictBaseModel):
    """Explicit native distribution plot presentation."""

    orientation: Literal["vertical", "horizontal"] = "vertical"
    components: Literal["points_box", "points", "box"] = "points_box"
    point_size: StrictInt = Field(default=100, ge=20, le=100)
    displacement: Literal["none", "jitter"] = "none"


class HistogramBinsSpec(StrictBaseModel):
    """Native binning; omit the block to keep Qlik's defaults."""

    mode: Literal["auto", "count", "size"]
    count: StrictInt | None = Field(default=None, ge=1, le=1000)
    size: StrictInt | None = Field(default=None, ge=1, le=1_000_000_000)
    offset: StrictInt | None = Field(default=None, ge=-1_000_000_000, le=1_000_000_000)
    count_distinct: bool | None = Field(default=None, strict=True)

    @model_validator(mode="after")
    def validate_mode(self) -> HistogramBinsSpec:
        if self.mode == "auto" and any(v is not None for v in (self.count, self.size, self.offset)):
            raise ValidationError("Automatic bins cannot declare count, size, or offset.")
        if self.mode == "count" and (
            self.count is None or self.size is not None or self.offset is not None
        ):
            raise ValidationError("Count bins require count and cannot declare size or offset.")
        if self.mode == "size" and (self.size is None or self.count is not None):
            raise ValidationError("Sized bins require size and cannot declare count.")
        return self


class ObjectSpec(StrictBaseModel):
    """Specification for a visualization object placed on a sheet."""

    type: ChartType
    id: str | None = Field(default=None, description=PINNED_ID_DOC)
    cell_type: Literal["auto-chart"] | None = Field(
        default=None,
        description=(
            "Preserve Qlik's stored auto-chart sheet-cell type for a KPI whose resolved "
            "visualization is still 'kpi'."
        ),
    )
    show_details: bool | None = Field(
        default=None,
        strict=True,
        description="Qlik 'show details' affordance; emitted only when declared.",
    )
    layout_behavior: Literal["relative", "responsive"] | None = Field(
        default=None,
        description=(
            "KPI layout behaviour the live object carries. Emitted only when declared, "
            "because the Engine supplies its own default."
        ),
    )
    renderer_version: str | None = Field(
        default=None,
        min_length=1,
        max_length=32,
        description=(
            "Renderer version the live object carries (for example a filter pane's "
            "'0.19.2'). Declare it to manage an object whose renderer version differs "
            "from qlix's default."
        ),
    )
    listbox_ids: dict[str, str] | None = Field(
        default=None,
        description=(
            "Live child listbox IDs for a filter pane, keyed by dimension key. A "
            "Qlik-built filter names its children with app-assigned IDs."
        ),
    )
    pivot_sort_criterion: dict[str, PivotSortCriterionSpec] | None = Field(
        default=None,
        description=(
            "Per-dimension pivot sort criterion declared verbatim, keyed by dimension "
            "key. Use when the live object ranks a dimension by an expression the "
            "measures do not reproduce."
        ),
    )
    dimension_auto_sort: dict[str, bool] | None = Field(
        default=None,
        description=(
            "Per-dimension 'autoSort' flag for this object's cube entries, keyed by "
            "dimension key. Qlik keeps a manually sorted dimension at false."
        ),
    )
    title: str | None = None
    title_expression: str | None = Field(default=None, min_length=2)
    subtitle: str | None = None
    subtitle_expression: str | None = Field(default=None, min_length=2)
    footnote: str | None = None
    footnote_expression: str | None = Field(default=None, min_length=2)
    dimension: str | None = None
    dimensions: list[str] | None = None
    row_dimensions: list[str] | None = None
    column_dimensions: list[str] | None = None
    measure: str | None = None
    measures: list[str] | None = None
    series: list[ComboSeriesSpec] | None = None
    calculation_condition: CalculationConditionSpec | None = None
    show_condition: ChartShowConditionSpec | None = None
    legend: LegendSpec | None = None
    thresholds: ThresholdsSpec | None = None
    kpi_text_align: Literal["left", "center", "right"] | None = None
    kpi_font_size: Literal["small", "medium", "large"] | None = None
    kpi_show_measure_title: bool | None = Field(default=None, strict=True)
    kpi_background: HexColor | Literal[False] | KpiBackgroundExpressionSpec | None = None
    kpi_link_sheet: str | None = Field(
        default=None,
        description="Navigation target sheet for a KPI object.",
    )
    kpi_link_new_tab: bool | None = Field(default=None, strict=True)
    markdown: str | None = Field(default=None, min_length=1, max_length=20_000)
    navigation: SheetNavigationSpec | RelativeSheetNavigationSpec | None = None
    color: ColorSpec | None = None
    pie_as_donut: bool | None = Field(
        default=None, strict=True, description="Pie-only setting; render a centre hole when true."
    )
    pie_auto: bool | None = Field(
        default=None, strict=True, description="Pie-only setting; let Qlik choose label visibility."
    )
    pie_label_mode: Literal["none", "share", "value"] | None = None
    gauge_type: Literal["radial", "bar"] | None = None
    gauge_angle: Annotated[int, Field(strict=True, ge=0, le=360)] | None = None
    gauge_min: FiniteNumber | None = None
    gauge_max: FiniteNumber | None = None
    gauge_min_expression: str | None = Field(default=None, min_length=2, max_length=4000)
    gauge_max_expression: str | None = Field(default=None, min_length=2, max_length=4000)
    gauge_orientation: Literal["horizontal", "vertical"] | None = None
    gauge_show_details: bool | None = Field(default=None, strict=True)
    gauge_value_mode: Literal["absolute", "relative"] | None = None
    gauge_max_segments: int | None = Field(default=None, strict=True, ge=1)

    bullet_target: FiniteNumber | None = None
    bullet_target_color: HexColor | None = None
    bullet_min: FiniteNumber | None = None
    bullet_max: FiniteNumber | None = None
    bullet_orientation: Literal["horizontal", "vertical"] | None = None
    bullet_common_range: bool | None = Field(default=None, strict=True)
    waterfall_operations: list[Literal["add", "subtract", "subtotal"]] | None = Field(
        default=None, min_length=1, max_length=15
    )
    distribution_presentation: DistributionPresentationSpec | None = None
    boxplot: BoxplotOptionsSpec | None = None
    date_field: (
        Annotated[
            FieldDependency,
            Field(json_schema_extra={"not": {"pattern": r"^=|\$\(|[\x00-\x1f\x7f]"}}),
        ]
        | None
    ) = None
    date_picker_mode: Literal["single", "interval"] | None = None
    map_layers: list[MapLayerSpec] | None = Field(default=None, min_length=1, max_length=20)
    map_show_scale_bar: bool | None = Field(default=None, strict=True)
    map_scale_bar_units: Literal["metric", "imperial"] | None = Field(
        default=None, description="Scale bar units; requires map_show_scale_bar: true."
    )
    map_navigation: bool | None = Field(
        default=None, strict=True, description="Show native map navigation controls."
    )
    map_auto_zoom_on_selection: bool | None = Field(
        default=None, strict=True, description="Zoom the map to selected values."
    )
    map_show_debug_info: bool | None = Field(
        default=None, strict=True, description="Show native map debug information."
    )
    histogram_bins: HistogramBinsSpec | None = None
    histogram_bar_color: HexColor | Literal[False] | None = None
    histogram_show_labels: bool | None = Field(default=None, strict=True)
    tooltip: ChartTooltipSpec | None = None
    show_titles: bool | None = Field(default=None, strict=True)
    dimension_axis_display: Literal["all", "labels", "title", "none"] | None = None
    measure_axis_display: Literal["all", "labels", "title", "none"] | None = None
    secondary_axis_display: Literal["all", "labels", "title", "none"] | None = None
    secondary_axis_min: FiniteNumber | None = None
    secondary_axis_max: FiniteNumber | None = None
    line_grid_spacing: Literal["auto", "none", "wide", "medium", "narrow"] | None = None
    grid_spacing: Literal["auto", "none", "wide", "medium", "narrow"] | None = None
    scatter_labels: Literal["all", "auto", "none"] | None = None
    scatter_x_axis_display: Literal["all", "labels", "title", "none"] | None = None
    scatter_y_axis_display: Literal["all", "labels", "title", "none"] | None = None
    x_axis_min: FiniteNumber | None = None
    x_axis_max: FiniteNumber | None = None
    scatter_bubble_size: int | None = Field(default=None, strict=True, ge=1, le=20)
    scatter_bubble_range: list[Annotated[int, Field(strict=True, ge=1, le=20)]] | None = Field(
        default=None, min_length=2, max_length=2
    )
    line_series_styles: dict[str, LineSeriesStyleSpec] | None = Field(
        default=None, min_length=1, max_length=40
    )
    chart_show_details: bool | None = Field(default=None, strict=True)
    line_show_points: bool | None = Field(default=None, strict=True)
    line_show_labels: bool | None = Field(default=None, strict=True)
    line_stacked_area: bool | None = Field(default=None, strict=True)
    line_separate_stacking: bool | None = Field(default=None, strict=True)
    line_prefer_continuous_axis: bool | None = Field(default=None, strict=True)
    bar_show_total_labels: bool | None = Field(default=None, strict=True)
    bar_show_segment_labels: bool | None = Field(default=None, strict=True)
    enable_condition: str | None = Field(default=None, min_length=2, pattern=r"^=[\s\S]*\S")
    tabs: list[ContainerTabSpec] | None = Field(default=None, min_length=1, max_length=24)
    default_tab: str | None = None
    layout_items: list[LayoutContainerItemSpec] | None = Field(
        default=None, min_length=1, max_length=24
    )
    container_borders: Literal["auto", "noBorder", "border"] | None = None
    container_show_tabs: bool | None = Field(default=None, strict=True)
    container_use_dropdown: bool | None = Field(default=None, strict=True)
    container_use_scroll_buttons: bool | None = Field(default=None, strict=True)
    container_show_icons: bool | None = Field(default=None, strict=True)
    container_show_details: bool | None = Field(default=None, strict=True)
    container_disable_nav_menu: bool | None = Field(default=None, strict=True)
    reference_lines: list[ReferenceLineSpec] | None = Field(default=None, max_length=10)
    dimension_reference_lines: list[DimensionReferenceLineSpec] | None = Field(
        default=None, max_length=10
    )
    grouping: BarGrouping | None = None
    show_labels: bool = False
    sort_by_measure: str | None = None
    line_style: LineChartStyle | None = None
    null_mode: NullMode | None = None
    period_role: PeriodRole | None = None
    period_dimension: str | None = None
    show_totals: bool | None = None
    table_totals_position: Literal["top", "bottom", "none"] | None = None
    table_totals_label: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        pattern=r"^[^\s=](?:.*\S)?$",
        json_schema_extra={"not": {"type": "string", "pattern": r"\$\(|[\x00-\x1f\x7f]"}},
    )
    table_totals_label_expression: str | None = Field(
        default=None, min_length=2, max_length=4000, pattern=r"^=\s*\S"
    )
    chart_exploration: bool | None = Field(default=None, strict=True)
    straight_table_style: StraightTableStyleSpec | None = None
    table_pagination: bool | None = Field(default=None, strict=True)
    table_horizontal_scroll: bool | None = Field(default=None, strict=True)
    table_lock_first_column: bool | None = Field(default=None, strict=True)
    table_lock_first_column_touch: bool | None = Field(default=None, strict=True)
    table_wrap_headers: bool | None = Field(default=None, strict=True)
    table_wrap_cells: bool | None = Field(default=None, strict=True)
    show_all_values: bool = False
    suppress_zero_values: bool = False
    search_enabled: bool | None = Field(
        default=None,
        description="Enables value search for listboxes nested in a filter pane.",
    )
    wildcard_search: bool | None = Field(
        default=None,
        description="Enables wildcard matching in the filter pane's listbox search.",
    )
    listbox_options: dict[str, ListboxOptionsSpec] | None = Field(
        default=None,
        description="Per-dimension listbox display overrides, keyed by dimension key.",
    )
    sort_by: str | None = None
    sort_direction: SortDirection = "desc"
    sort_keys: list[TableSortKeySpec] | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description=(
            "Ordered table sort priority list; the first key is primary and each later key "
            "breaks ties. Mutually exclusive with 'sort_by' and 'sort_by_measure'."
        ),
    )
    top_n: int | None = Field(default=None, strict=True, ge=1, le=1000)
    column_order: list[str] | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        json_schema_extra={"uniqueItems": True},
        description=(
            "Table display order: the listed columns first, in this order, then the rest in "
            "declaration order. Column keys, not labels; a partial list is enough."
        ),
    )
    show_others: bool = False
    others_label: str | None = Field(default=None, min_length=1)
    others_label_expression: str | None = Field(default=None, min_length=2)
    suppress_missing: bool | None = None
    x_axis_label: str | None = None
    y_axis_label: str | None = None
    y_axis_min: float | None = None
    y_axis_max: float | None = None
    orientation: BarOrientation | None = None
    cell_background_expression: str | None = Field(default=None, min_length=1)
    columns: dict[str, TableColumnSpec] | None = Field(
        default=None,
        max_length=40,
        description=(
            "Per-column styling for table and pivot objects, keyed by a dimension or measure "
            "declared on that object. Omission leaves the compiled columns unchanged."
        ),
    )
    variable_name: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        pattern=QLIK_VARIABLE_PATTERN,
    )
    input_mode: VariableInputMode | None = None
    min_value: float | None = None
    max_value: float | None = None
    step: float | None = None
    options: list[VariableInputOptionSpec] | None = None
    button_label: str | None = None
    button_actions: list[ButtonActionSpec] | None = None
    pivot: PivotOptionsSpec | None = None
    show_conditions: dict[str, ChartShowConditionSpec] | None = Field(default=None, max_length=40)
    field_dependencies: list[FieldDependency] | None = Field(
        default=None, max_length=40, json_schema_extra={"uniqueItems": True}
    )
    variable_dependencies: VariableDependencies | None = None
    position: list[int] | tuple[int, int, int, int] | None = Field(
        default=None,
        description="Sheet cell [col, row, width, height]; a contained chart omits it.",
    )

    @field_validator("id")
    @classmethod
    def validate_pinned_id(cls, value: str | None) -> str | None:
        return validate_pinned_id(value)

    @field_validator("renderer_version")
    @classmethod
    def validate_renderer_version(cls, value: str | None) -> str | None:
        if value is not None and value != value.strip():
            raise ValidationError("Renderer versions must be trimmed.")
        return value

    @field_validator(
        "title_expression",
        "subtitle_expression",
        "footnote_expression",
        "others_label_expression",
    )
    @classmethod
    def validate_text_expressions(cls, value: str | None) -> str | None:
        # Qlik apps differ on whether a stored qExpr keeps a leading '='; an adopted
        # object must declare the live form, so both are accepted and emitted verbatim.
        if value is not None and (not value.strip() or value != value.strip()):
            raise ValidationError("Visualization text expressions must be non-blank and trimmed.")
        return value

    @field_validator("position")
    @classmethod
    def validate_position(cls, v: Any) -> list[int] | None:
        if v is None:
            return None
        if not isinstance(v, (list, tuple)):
            raise ValidationError(
                f"Object position must be a list/tuple of 4 ints, got {type(v).__name__}"
            )
        if len(v) != 4:
            raise ValidationError(
                f"Object position must have exactly 4 elements [col, row, width, height], got {len(v)}"
            )
        result = []
        for i, val in enumerate(v):
            if isinstance(val, bool) or not isinstance(val, int):
                raise ValidationError(
                    f"Object position element at index {i} must be an integer, not {type(val).__name__}"
                )
            result.append(val)
        col, row, width, height = result
        if col < 0 or row < 0:
            raise ValidationError(
                f"Object position coordinates col and row must be non-negative: col={col}, row={row}"
            )
        if width <= 0 or height <= 0:
            raise ValidationError(
                f"Object position width and height must be positive: width={width}, height={height}"
            )
        return result

    def _validate_variable_input(self, variable_fields: tuple[Any, ...]) -> None:
        """Validate a variable_input object and its slider/button settings."""
        if self.type == "variable_input":
            if not self.variable_name or not QLIK_VARIABLE_RE.fullmatch(self.variable_name):
                raise ValidationError(
                    "Variable input requires a simple or dot-qualified variable_name using "
                    "letters, digits, and underscores."
                )
            if self.dimension or self.dimensions or self.row_dimensions or self.column_dimensions:
                raise ValidationError("Variable input cannot define dimensions.")
            if self.measure or self.measures or self.series:
                raise ValidationError("Variable input cannot define measures.")
            if self.input_mode == "slider":
                if self.min_value is None or self.max_value is None or self.step is None:
                    raise ValidationError(
                        "Slider variable input requires min_value, max_value, and step."
                    )
                if not self.min_value < self.max_value or self.step <= 0:
                    raise ValidationError("Slider bounds must increase and step must be positive.")
                if self.options is not None:
                    raise ValidationError("Slider variable input cannot define button options.")
            elif self.input_mode == "buttons":
                if not self.options:
                    raise ValidationError("Button variable input requires at least one option.")
                if any(value is not None for value in (self.min_value, self.max_value, self.step)):
                    raise ValidationError("Button variable input cannot define slider bounds.")
                option_values = [option.value for option in self.options]
                if len(option_values) != len(set(option_values)):
                    raise ValidationError("Variable input button values must be unique.")
            else:
                raise ValidationError("Variable input requires input_mode 'slider' or 'buttons'.")
        elif any(value is not None for value in variable_fields):
            raise ValidationError(
                "Variable input settings are supported only on variable_input objects."
            )

    def _validate_listbox_options(self) -> None:
        """Validate per-dimension options for filters and standalone listboxes."""
        if self.type == "listbox" and any(
            options.field_labels is not None
            or options.omit_field_labels is True
            or options.label_expression is not None
            or options.sort_criterion is not None
            or options.show_details is not None
            or options.show_details_expression is not None
            for options in (self.listbox_options or {}).values()
        ):
            raise ValidationError(
                "field_labels, omit_field_labels, label_expression, sort_criterion, "
                "show_details and show_details_expression are supported only on filter children."
            )
        for key in self.listbox_options or {}:
            if key not in self.resolved_dimensions():
                raise ValidationError(
                    f"Listbox options key '{key}' is not a dimension declared on this object."
                )

    @field_validator("listbox_ids")
    @classmethod
    def validate_listbox_ids(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        for object_id in (value or {}).values():
            validate_pinned_id(object_id)
        return value

    def _validate_listbox_ids(self) -> None:
        """Every listbox_ids key must be one of this filter's own dimensions."""
        for key in self.listbox_ids or {}:
            if key not in self.resolved_dimensions():
                raise ValidationError(f"listbox_ids key '{key}' is not a dimension on this object.")

    def _validate_pivot_sort_criterion(self) -> None:
        """Check declared pivot sort criteria against the object's own dimensions."""
        for key in self.pivot_sort_criterion or {}:
            if key not in self.resolved_dimensions():
                raise ValidationError(
                    f"pivot_sort_criterion key '{key}' is not a dimension on this object."
                )
        if (
            self.pivot_sort_criterion
            and self.pivot is not None
            and self.pivot.sort_by_first_measure is not None
        ):
            # Both write the first dimension's qSortCriterias; mixing them would emit a
            # cube whose declared criterion and measure sort disagree.
            raise ValidationError(
                "'pivot_sort_criterion' cannot be combined with 'pivot.sort_by_first_measure'."
            )

    def _validate_dimension_auto_sort(self) -> None:
        """Every dimension_auto_sort key must be one of this object's own dimensions."""
        for key in self.dimension_auto_sort or {}:
            if key not in self.resolved_dimensions():
                raise ValidationError(
                    f"dimension_auto_sort key '{key}' is not a dimension on this object."
                )

    def _validate_text_object(self) -> None:
        """A text tile carries markdown and nothing to calculate."""
        if self.type != "text":
            return
        if self.markdown is None or not self.markdown.strip():
            raise ValidationError("A text object requires nonblank markdown.")
        if self.dimension or self.dimensions or self.measure or self.measures:
            raise ValidationError("A text object does not accept dimensions or measures.")

    def _validate_type_owned_fields(self) -> None:
        """Refuse type-specific fields on a visual that does not own them."""
        for message, violated in _TYPE_FIELD_ALLOWLIST_GUARDS:
            if violated(self):
                raise ValidationError(message)

    def _validate_date_picker(self) -> None:
        if self.date_field is not None and (
            self.date_field.startswith("=")
            or "$(" in self.date_field
            or any(ord(char) < 32 or ord(char) == 127 for char in self.date_field)
        ):
            raise ValidationError("Date picker date_field must be a literal field name.")
        if self.type != "date_picker":
            return
        if self.date_field is None:
            raise ValidationError("Date picker objects require date_field.")
        unsupported = sorted(
            name
            for name in self.model_fields_set - _DATE_PICKER_FIELDS
            if getattr(self, name)
            != type(self).model_fields[name].get_default(call_default_factory=True)
        )
        if unsupported:
            raise ValidationError("Date picker does not support: " + ", ".join(unsupported))

    def _validate_map(self) -> None:
        if self.type != "map":
            return
        if not self.map_layers:
            raise ValidationError("Map objects require at least one map layer.")
        if self.map_scale_bar_units is not None and self.map_show_scale_bar is not True:
            raise ValidationError("map_scale_bar_units requires map_show_scale_bar: true.")
        unsupported = sorted(
            name
            for name in self.model_fields_set - _MAP_FIELDS
            if getattr(self, name)
            != type(self).model_fields[name].get_default(call_default_factory=True)
        )
        if unsupported:
            raise ValidationError("Map objects do not support: " + ", ".join(unsupported))

    def _validate_container_object(self) -> None:
        """Keep the two container types their child lists and nothing else."""
        if self.type == "container":
            if not self.tabs:
                raise ValidationError("A container requires at least one tab.")
            if self.default_tab is not None:
                validate_identifier(self.default_tab, "default tab object")
                if self.default_tab not in {tab.object for tab in self.tabs}:
                    raise ValidationError("'default_tab' must name one of the container's tabs.")
            if len({tab.object for tab in self.tabs}) != len(self.tabs):
                raise ValidationError("A container cannot list the same tab object twice.")
        elif self.type == "layout_container":
            if not self.layout_items:
                raise ValidationError("A layout container requires at least one child item.")
            if len({item.object for item in self.layout_items}) != len(self.layout_items):
                raise ValidationError("A layout container cannot list the same child twice.")
        else:
            return
        if self.dimension or self.dimensions or self.measure or self.measures:
            raise ValidationError("A container does not accept dimensions or measures.")

    def _validate_bar_label_grouping(self) -> None:
        """Bar total and segment labels only render on labelled stacked bars."""
        if self.type != "bar":
            return
        if not self.bar_show_total_labels and not self.bar_show_segment_labels:
            return
        if self.grouping not in ("stacked", "percent"):
            raise ValidationError(
                "Bar segment and total labels require stacked or percent grouping."
            )
        if not self.show_labels:
            raise ValidationError("Bar segment and total labels require show_labels: true.")

    @field_validator("table_totals_label")
    @classmethod
    def validate_table_totals_label(cls, value: str | None) -> str | None:
        if value is not None and (
            value != value.strip()
            or "$(" in value
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
        ):
            raise ValidationError("Table totals label must be trimmed literal text.")
        return value

    def _validate_table_totals(self) -> None:
        if self.table_totals_position is not None and self.show_totals is not None:
            raise ValidationError("Table totals position cannot be combined with show_totals.")
        if self.table_totals_label_expression is not None:
            if self.table_totals_label is not None:
                raise ValidationError("Table totals label and expression are mutually exclusive.")
            if self.field_dependencies is None:
                raise ValidationError("Table totals label expressions require field_dependencies.")
        if (self.show_totals is False or self.table_totals_position == "none") and (
            self.table_totals_label is not None or self.table_totals_label_expression is not None
        ):
            raise ValidationError("Table totals labels require visible totals.")

    def _validate_kpi_link(self) -> None:
        """Keep a KPI sheet link an identifier with a dependent new-tab flag."""
        if self.kpi_link_sheet is not None:
            validate_identifier(self.kpi_link_sheet, "KPI link sheet")
        if self.kpi_link_new_tab is not None and self.kpi_link_sheet is None:
            raise ValidationError("KPI new-tab setting requires a sheet link.")

    @model_serializer(mode="wrap")
    def serialize_optional_chart_fields(self, handler: Any) -> dict[str, Any]:
        value = handler(self)
        for name in (
            "histogram_bins",
            "histogram_bar_color",
            "histogram_show_labels",
            "distribution_presentation",
            "boxplot",
            "date_field",
            "date_picker_mode",
            *_MAP_OPTION_FIELDS,
            *_SCATTER_OPTION_FIELDS,
            *_TABLE_TOTAL_FIELDS,
            "chart_exploration",
            "straight_table_style",
            "waterfall_operations",
            "bullet_target",
            "bullet_target_color",
            "bullet_min",
            "bullet_max",
            "bullet_orientation",
            "bullet_common_range",
        ):
            if value.get(name) is None:
                value.pop(name, None)
        return value

    @field_validator("histogram_bar_color", mode="before")
    @classmethod
    def validate_histogram_color(cls, value: Any) -> Any:
        if value is not None and value is not False and not isinstance(value, str):
            raise ValidationError("Histogram color must be a hex color or false.")
        return value

    def _validate_thresholds_and_reference_lines(self) -> None:
        """Keep thresholds and reference lines on chart types that compile them."""
        if self.thresholds is not None and self.type not in ("kpi", "gauge", "bullet"):
            raise ValidationError(
                "Thresholds are supported only on KPI, gauge, and bullet objects."
            )
        if self.reference_lines is not None:
            if self.type not in _REFERENCE_LINE_TYPES:
                raise ValidationError("Reference lines require a supported chart type.")
            if self.type == "scatter" and any(
                line.axis not in ("x", "y") for line in self.reference_lines
            ):
                raise ValidationError("Scatter reference lines require an x or y axis.")
            if self.type == "combo":
                if any(
                    line.axis not in (None, "primary", "secondary") for line in self.reference_lines
                ):
                    raise ValidationError(
                        "Combo reference lines require a primary or secondary axis."
                    )
                if any(line.axis == "secondary" for line in self.reference_lines) and not any(
                    series.axis == 1 for series in self.series or []
                ):
                    raise ValidationError(
                        "Secondary reference lines require a secondary-axis series."
                    )
            elif self.type != "scatter" and any(
                line.axis is not None for line in self.reference_lines
            ):
                raise ValidationError(
                    "Reference line axis is supported only on scatter or combo charts."
                )
            labels = [line.label for line in self.reference_lines]
            if len(labels) != len(set(labels)):
                raise ValidationError("Reference line labels must be unique within a chart.")
        if self.dimension_reference_lines is not None:
            if self.type not in _DIMENSION_REFERENCE_LINE_TYPES:
                raise ValidationError(
                    "Dimension reference lines require line, bar, or combo charts."
                )
            labels = [line.label for line in self.dimension_reference_lines]
            if len(labels) != len(set(labels)):
                raise ValidationError(
                    "Dimension reference line labels must be unique within a chart."
                )

    def _validate_columns(self) -> None:
        """Keep per-column styling on the table and pivot columns that compile it."""
        if self.columns is None:
            return
        if self.type not in (*TABLE_OBJECT_TYPES, "pivot"):
            raise ValidationError("Column styling is supported only on tables and pivots.")
        column_keys = [*self.resolved_dimensions(), *self.resolved_measures()]
        for key, column in self.columns.items():
            if column_keys.count(key) != 1:
                raise ValidationError("Column styling must resolve to exactly one object column.")
            if column.width is not None and self.type == "straight_table":
                raise ValidationError(
                    "Native straight tables require column_width instead of legacy width."
                )
            if column.width is not None and self.type != "table":
                raise ValidationError(
                    "Per-column widths are supported only for straight tables; "
                    "pivot tables use one shared width."
                )
            if column.text_style_expression is not None and self.type not in TABLE_OBJECT_TYPES:
                raise ValidationError(
                    "Text-style expressions are supported only for straight tables."
                )
            if (
                column.format is not None or column.number_format is not None
            ) and key not in self.resolved_measures():
                raise ValidationError("Column number formats require a measure column.")
            if column.mini_chart is not None and (
                self.type not in TABLE_OBJECT_TYPES or key not in self.resolved_measures()
            ):
                raise ValidationError("Mini-charts require a table measure column.")
            if column.link is not None and (
                self.type not in TABLE_OBJECT_TYPES or key not in self.resolved_dimensions()
            ):
                raise ValidationError("Table links require a table dimension column.")
            if column.total is not None:
                if self.type not in TABLE_OBJECT_TYPES:
                    raise ValidationError("Total modes are supported only for straight tables.")
                if key not in self.resolved_measures():
                    raise ValidationError("Total modes require a table measure column.")
                if self.show_totals is False or self.table_totals_position == "none":
                    raise ValidationError(
                        "Total modes are inert when totals are hidden; drop one of them."
                    )

    def _validate_button_object(self) -> bool:
        """Validate a button object; True means it carries no chart data."""
        if self.type == "button":
            if not self.button_label or not self.button_label.strip():
                raise ValidationError("Button objects require a non-empty 'button_label'.")
            actions = self.button_actions or []
            if not actions and self.navigation is None:
                raise ValidationError("Button objects require actions or a navigation target.")
            if any(isinstance(action, ReloadActionSpec) for action in actions):
                if len(actions) != 1 or isinstance(self.navigation, RelativeSheetNavigationSpec):
                    raise ValidationError(
                        "A reload action must be the button's only action and cannot navigate "
                        "relative to the current sheet."
                    )
            if any(
                getattr(self, name) is not None
                for name in (
                    "dimension",
                    "dimensions",
                    "row_dimensions",
                    "column_dimensions",
                    "measure",
                    "measures",
                    "series",
                    "grouping",
                    "period_role",
                    "period_dimension",
                    "show_totals",
                    "suppress_missing",
                    "variable_name",
                    "input_mode",
                    "min_value",
                    "max_value",
                    "step",
                    "options",
                )
            ):
                raise ValidationError("Button objects cannot define chart data or variable input.")
            # Settings that only a chart, table or listbox can honour. A button that
            # declares them would compile and then quietly ignore the declaration.
            if any(
                getattr(self, name) is not None
                for name in (
                    "top_n",
                    "others_label",
                    "others_label_expression",
                    "sort_by",
                    "sort_by_measure",
                    "search_enabled",
                    "wildcard_search",
                )
            ):
                raise ValidationError(
                    "Button objects cannot declare chart, table, or listbox settings."
                )
            if any(
                getattr(self, name) not in (False, "desc")
                for name in ("show_others", "show_labels", "show_all_values", "sort_direction")
            ):
                raise ValidationError(
                    "Button objects cannot declare chart, table, or listbox settings."
                )
            return True
        return False

    def _validate_pivot_object(self, dims: list[str]) -> list[str]:
        """Validate a pivot object and resolve the row/column dimensions.

        Returns the resolved dimension list: pivots use their row and column
        dimensions, other objects their ``dimension``/``dimensions``.
        """
        if self.type == "pivot":
            if self.dimension is not None or self.dimensions is not None:
                raise ValidationError(
                    "Pivot objects use row_dimensions/column_dimensions, not dimension(s)."
                )
            rows = list(self.row_dimensions or [])
            columns = list(self.column_dimensions or [])
            if not rows:
                raise ArityError("Pivot requires at least 1 row dimension.")
            if not columns and not (
                self.pivot is not None and self.pivot.sort_by_first_measure is not None
            ):
                # Sorting by the first measure replaces the column section, so that
                # form legitimately has no column dimension.
                raise ArityError("Pivot requires at least 1 column dimension.")
            dims = [*rows, *columns]
            if len(dims) != len(set(dims)):
                raise ValidationError(f"Pivot contains duplicate dimensions: {dims}")
        else:
            if self.row_dimensions is not None or self.column_dimensions is not None:
                raise ValidationError(
                    "'row_dimensions'/'column_dimensions' are supported only on pivot objects."
                )
            if self.dimension is not None:
                dims = [self.dimension]
            elif self.dimensions is not None:
                dims = list(self.dimensions)
        return dims

    def _validate_kpi_object(self, dims: list[str], meas: list[str]) -> None:
        """Validate a kpi object against the resolved dimensions and measures."""
        if self.type == "gauge":
            if len(dims) > 0:
                raise ArityError(
                    f"Gauge visualization does not accept dimensions, found {len(dims)}: {dims}"
                )
            if len(meas) != 1:
                raise ArityError(
                    f"Gauge visualization requires exactly 1 measure, found {len(meas)}: {meas}"
                )
        if self.type == "kpi":
            if len(dims) > 0:
                raise ArityError(
                    f"KPI visualization does not accept dimensions, found {len(dims)}: {dims}"
                )
            if len(meas) != 1:
                raise ArityError(
                    f"KPI visualization requires exactly 1 measure, found {len(meas)}: {meas}"
                )
        elif self.type in ("line", "bar"):
            chart_name = "Line chart" if self.type == "line" else "Bar chart"
            if self.type == "line" and not 1 <= len(dims) <= 2:
                raise ArityError(
                    f"Line chart requires 1 or 2 dimensions, found {len(dims)}: {dims}"
                )
            if self.type == "bar" and len(dims) != 1:
                raise ArityError(
                    f"Bar chart requires exactly 1 dimension, found {len(dims)}: {dims}"
                )
            if len(meas) < 1:
                raise ArityError(f"{chart_name} requires at least 1 measure.")
            if self.type == "line" and len(dims) == 2 and len(meas) != 1:
                raise ArityError("A two-dimension line chart requires exactly 1 measure.")
            if self.type == "bar" and self.grouping in ("stacked", "percent") and len(meas) < 2:
                mode = "Stacked" if self.grouping == "stacked" else "Percent"
                raise ArityError(f"{mode} bar requires at least 2 measures.")
        elif self.type == "combo":
            if len(dims) != 1:
                raise ArityError("Combo chart requires exactly 1 dimension (x-axis).")
            if self.series is None or len(self.series) < 2:
                raise ArityError("Combo chart requires at least one bar and one line series.")
            refs = [item.measure for item in self.series]
            kinds = {item.type for item in self.series}
            if len(refs) != len(set(refs)):
                raise ValidationError("Combo chart contains duplicate series measure references.")
            if kinds != {"bar", "line"}:
                raise ArityError(
                    "Combo chart requires at least one bar series and one line series."
                )
            if len(self.series) > 15:
                raise ArityError("Combo chart supports at most 15 series.")
        elif self.type == "bullet":
            if len(dims) > 1 or len(meas) != 1:
                raise ArityError("Bullet chart requires one measure and at most one dimension.")
            if self.bullet_target_color is not None and self.bullet_target is None:
                raise ValidationError("Bullet target color requires a target value.")
            if (
                self.bullet_min is not None
                and self.bullet_max is not None
                and self.bullet_min >= self.bullet_max
            ):
                raise ValidationError("Bullet minimum must be less than its maximum.")
            if self.thresholds is not None and self.thresholds.icons is not None:
                raise ValidationError("Bullet thresholds do not support icons.")
        elif self.type == "treemap":
            if not 1 <= len(dims) <= 15 or len(set(dims)) != len(dims) or len(meas) != 1:
                raise ArityError(
                    "Treemap requires 1 to 15 distinct dimensions and exactly one measure."
                )
        elif self.type == "mekko":
            if len(dims) != 2 or len(set(dims)) != 2 or self.measure is None:
                raise ArityError(
                    "Mekko chart requires exactly 2 distinct dimensions and one 'measure'."
                )
        elif self.type == "waterfall":
            if dims or not 1 <= len(meas) <= 15:
                raise ArityError("Waterfall requires 1 to 15 ordered measures and no dimensions.")
            if self.waterfall_operations is not None and len(self.waterfall_operations) != len(
                meas
            ):
                raise ArityError("'waterfall_operations' must have one entry per ordered measure.")
        elif self.type in ("distribution", "boxplot"):
            if not 1 <= len(dims) <= 2 or len(set(dims)) != len(dims) or len(meas) != 1:
                label = "Box plot" if self.type == "boxplot" else "Distribution plot"
                raise ArityError(
                    f"{label} requires 1 or 2 distinct dimensions and exactly 1 measure."
                )
        elif self.type == "histogram":
            if len(dims) != 1 or meas:
                raise ArityError("Histogram requires exactly one dimension and no measures.")
        elif self.type == "pie":
            if len(dims) != 1:
                raise ArityError("Pie chart requires exactly 1 dimension.")
            if len(meas) != 1:
                raise ArityError("Pie chart requires exactly 1 measure.")
        elif self.type in TABLE_OBJECT_TYPES:
            if len(dims) < 1:
                raise ArityError("Table requires at least 1 dimension.")
            # Qlik renders a dimension-only table; requiring a measure here refused a
            # live app's row listing for no reason the Engine shares.
        elif self.type == "pivot":
            if len(meas) < 1:
                raise ArityError("Pivot requires at least 1 measure.")

    def _validate_gauge_options(self) -> None:
        """Keep a gauge's range, angle, orientation and segments coherent."""
        if self.thresholds is not None:
            if self.thresholds.icons is not None:
                raise ValidationError("Gauge thresholds do not support icons.")
            if any(isinstance(limit, ThresholdExpressionSpec) for limit in self.thresholds.limits):
                raise ValidationError("Gauge thresholds require literal limits.")
        if self.gauge_max_segments is not None and self.thresholds is not None:
            if self.gauge_max_segments < len(self.thresholds.colors):
                raise ValidationError(
                    "'gauge_max_segments' cannot be less than the declared threshold bands."
                )
        for name in ("gauge_min_expression", "gauge_max_expression"):
            expression = getattr(self, name)
            if expression is not None and (
                not expression.startswith("=") or not expression[1:].strip()
            ):
                raise ValidationError(f"'{name}' must start with '=' and be nonblank.")
        if self.gauge_min is not None and self.gauge_min_expression is not None:
            raise ValidationError("Set only one of 'gauge_min' and 'gauge_min_expression'.")
        if self.gauge_max is not None and self.gauge_max_expression is not None:
            raise ValidationError("Set only one of 'gauge_max' and 'gauge_max_expression'.")
        if self.gauge_angle is not None and self.gauge_type not in (None, "radial"):
            raise ValidationError("'gauge_angle' applies only to radial gauges.")
        if self.gauge_orientation is not None and self.gauge_type != "bar":
            raise ValidationError("'gauge_orientation' applies only to bar gauges.")
        if (
            self.gauge_min is not None
            and self.gauge_max is not None
            and self.gauge_min >= self.gauge_max
        ):
            raise ValidationError("'gauge_min' must be less than 'gauge_max'.")

    def _validate_sort_by_measure(
        self, available_sort_measures: list[str], dims: list[str], meas: list[str]
    ) -> None:
        """Validate sort_by_measure against the object's declared dimensions and measures."""
        if self.sort_by_measure is not None and self.sort_by_measure not in available_sort_measures:
            raise DanglingReferenceError(
                f"Object sort measure '{self.sort_by_measure}' must also be one of its measures."
            )
        elif self.type == "listbox":
            if len(dims) != 1:
                raise ArityError(f"Listbox accepts exactly 1 dimension, found {len(dims)}: {dims}")
            if len(meas) > 0:
                raise ArityError(f"Listbox does not accept measures, found {len(meas)}: {meas}")
        elif self.type == "filter":
            if len(dims) < 1:
                raise ArityError("Filter requires at least 1 dimension.")
            if len(meas) > 0:
                raise ArityError(
                    f"Filter visualization does not accept measures, found {len(meas)}: {meas}"
                )
            if len(dims) != len(set(dims)):
                raise ValidationError(
                    f"Filter visualization contains duplicate dimension references: {dims}"
                )
        elif self.type == "variable_input":
            if dims or meas:
                raise ArityError("Variable input cannot contain dimensions or measures.")
            if self.period_role is not None or self.period_dimension is not None:
                raise ValidationError("Variable input cannot define period scope.")

    def _validate_scatter_object(self, dims: list[str], meas: list[str]) -> None:
        """Validate a scatter object's axis pairing."""
        if self.type == "scatter":
            if len(dims) > 1:
                raise ArityError(
                    f"Scatter plot accepts at most 1 dimension (for coloring), found {len(dims)}."
                )
            if len(meas) not in (2, 3):
                raise ArityError(
                    f"Scatter plot requires 2 or 3 measures (x, y, optional size), found {len(meas)}."
                )
            if (
                self.x_axis_min is not None
                and self.x_axis_max is not None
                and self.x_axis_min > self.x_axis_max
            ):
                raise ValidationError("'x_axis_min' must not exceed 'x_axis_max'.")
            if self.scatter_bubble_range is not None:
                if len(meas) != 3:
                    raise ValidationError("Scatter bubble range requires a third measure.")
                if self.scatter_bubble_range[0] >= self.scatter_bubble_range[1]:
                    raise ValidationError("Scatter bubble range must increase.")

    def _validate_column_order(self, dims: list[str], meas: list[str]) -> None:
        """Validate the declared table display order against the object's columns."""
        if self.column_order is None:
            return
        columns = [*dims, *meas]
        for key in self.column_order:
            if not key.strip():
                raise ValidationError("Table column order entries must be nonblank.")
            if key not in columns:
                raise ValidationError(
                    f"Column order entry '{key}' must reference a dimension or measure on the table."
                )
            if columns.count(key) != 1:
                raise ValidationError(
                    f"Column order entry '{key}' must resolve to exactly one table column."
                )
        if len(self.column_order) != len(set(self.column_order)):
            raise ValidationError("Table column order must not repeat a column.")

    def _validate_sort_by(self, dims: list[str], meas: list[str]) -> None:
        """Validate the declared sort priority against the object's columns."""
        columns = [*dims, *meas]
        if self.sort_by is not None:
            if self.sort_by not in columns:
                raise ValidationError(
                    "'sort_by' must reference a dimension or measure on the table."
                )
            if columns.count(self.sort_by) != 1:
                raise ValidationError("'sort_by' must resolve to exactly one table column.")
        elif self.sort_by_measure is None and self.sort_keys is None:
            if self.sort_direction != "desc":
                raise ValidationError("'sort_direction' requires 'sort_by' or 'sort_by_measure'.")
        elif self.sort_keys is not None and self.sort_direction != "desc":
            raise ValidationError(
                "'sort_direction' is ambiguous with 'sort_keys'; declare 'direction' on each key."
            )
        for key in self.sort_keys or []:
            if key.column not in columns:
                raise ValidationError(
                    f"Sort key '{key.column}' must reference a dimension or measure on the table."
                )
            if key.mode is not None and key.column not in dims:
                raise ValidationError("A table sort mode can be set only on a dimension.")
            if columns.count(key.column) != 1:
                raise ValidationError(
                    f"Sort key '{key.column}' must resolve to exactly one table column."
                )
        keyed = [key.column for key in self.sort_keys or []]
        if len(keyed) != len(set(keyed)):
            raise ValidationError("'sort_keys' must not repeat a column.")

    def _validate_top_n(self, dims: list[str], meas: list[str]) -> None:
        """Validate top_n against the object's dimensions and measures."""
        if self.top_n is not None:
            if self.type not in TABLE_OBJECT_TYPES:
                raise ValidationError("'top_n' is supported only on table objects.")
            if len(dims) != 1:
                raise ValidationError("'top_n' requires exactly one table dimension.")
            priority = self.resolved_sort_keys()
            primary_column, primary_direction = priority[0] if priority else (None, "asc")
            if (
                not meas
                or primary_column != meas[0]
                or primary_direction not in ("desc", "descending")
            ):
                raise ValidationError(
                    "'top_n' requires descending sort_by on the table's first measure, "
                    "or a descending first 'sort_keys' entry for it."
                )
        elif self.show_others:
            raise ValidationError("'show_others' requires 'top_n'.")

    @model_validator(mode="after")
    def normalize_and_validate_refs(self) -> ObjectSpec:
        variable_fields = (
            self.variable_name,
            self.input_mode,
            self.min_value,
            self.max_value,
            self.step,
            self.options,
        )
        self._validate_variable_input(variable_fields)
        self._validate_listbox_options()
        self._validate_dimension_auto_sort()
        self._validate_pivot_sort_criterion()
        self._validate_listbox_ids()
        self._validate_kpi_link()
        self._validate_bar_label_grouping()
        self._validate_text_object()
        self._validate_container_object()
        self._validate_date_picker()
        self._validate_map()
        self._validate_thresholds_and_reference_lines()
        self._validate_table_totals()
        self._validate_columns()

        for message, violated in _BUTTON_FIELD_GUARDS:
            if violated(self):
                raise ValidationError(message)
        if self._validate_button_object():
            # Buttons return early, so their owned-field check happens first.
            self._validate_type_owned_fields()
            return self

        for message, violated in _TYPE_FIELD_GUARDS:
            if violated(self):
                raise ValidationError(message)

        for message, violated in _AXIS_AND_CHART_FIELD_GUARDS:
            if violated(self):
                raise ValidationError(message)

        # Normalize dimensions. Pivot axes are explicit so the compiler can preserve
        # the intended left (row) and top (column) dimensions in qNoOfLeftDims.
        dims: list[str] = []
        dims = self._validate_pivot_object(dims)

        # Normalize measures
        meas: list[str] = []
        if self.measure is not None:
            meas = [self.measure]
        elif self.measures is not None:
            meas = list(self.measures)

        # Check arity for chart types
        self._validate_kpi_object(dims, meas)

        available_sort_measures = [
            *meas,
            *[series.measure for series in self.series or []],
        ]
        self._validate_sort_by_measure(available_sort_measures, dims, meas)

        self._validate_scatter_object(dims, meas)
        if self.type == "gauge":
            self._validate_gauge_options()

        for message, violated in _SORT_EXCLUSIVITY_GUARDS:
            if violated(self):
                raise ValidationError(message)
        self._validate_sort_by(dims, meas)
        self._validate_column_order(dims, meas)

        self._validate_top_n(dims, meas)
        for message, violated in _OTHERS_LABEL_GUARDS:
            if violated(self):
                raise ValidationError(message)

        # Last, so the hand-written guards above keep their wording; this sweep closes
        # the pairs they miss and keeps the generated editor schema honest.
        self._validate_type_owned_fields()

        if len(dims) + len(meas) > 100:
            raise ArityError("Charts support at most 100 columns (dimensions plus measures).")
        return self

    def resolved_dimensions(self) -> list[str]:
        if self.type == "pivot":
            return [*(self.row_dimensions or []), *(self.column_dimensions or [])]
        if self.dimension is not None:
            return [self.dimension]
        if self.dimensions is not None:
            return list(self.dimensions)
        return []

    def resolved_measures(self) -> list[str]:
        if self.series is not None:
            return [item.measure for item in self.series]
        if self.measure is not None:
            return [self.measure]
        if self.measures is not None:
            return list(self.measures)
        return []

    def resolved_sort_keys(self) -> list[tuple[str, str]]:
        """Return the effective ordered (column, direction) sort priority list.

        ``sort_keys`` and the single-column ``sort_by``/``sort_direction`` pair
        are mutually exclusive, so at most one of them contributes here.
        """
        if self.sort_keys is not None:
            return [(key.column, key.direction) for key in self.sort_keys]
        if self.sort_by is not None:
            return [(self.sort_by, self.sort_direction)]
        return []

    def resolved_sort_modes(self) -> dict[str, DimensionSortMode]:
        """Return explicit per-dimension modes for table sort keys."""
        return {key.column: key.mode for key in self.sort_keys or [] if key.mode is not None}


_TYPE_FIELD_ALLOWLIST_GUARDS: tuple[tuple[str, Callable[[ObjectSpec], bool]], ...] = tuple(
    (
        f"'{field}' is supported only on {_type_owner_label(allowed)}.",
        _type_field_guard(
            field, allowed, ObjectSpec.model_fields[field].get_default(call_default_factory=True)
        ),
    )
    for fields, allowed in _OBJECT_TYPE_FIELDS
    for field in fields
)


class _SheetLayout(StrictBaseModel):
    extendable: bool | None = Field(default=None, strict=True)

    @model_serializer(mode="wrap")
    def serialize_layout(self, handler: Any) -> dict[str, Any]:
        value = handler(self)
        if self.extendable is None:
            value.pop("extendable", None)
        return value


class ResponsiveSheetLayout(_SheetLayout):
    mode: Literal["responsive"]
    height_percent: StrictInt = Field(ge=1)


class CustomSheetLayout(_SheetLayout):
    mode: Literal["custom"]
    width_pixels: StrictInt = Field(ge=1)
    height_pixels: StrictInt = Field(ge=1)


class SheetRowSpec(StrictBaseModel):
    height: StrictInt = Field(gt=0)
    items: list[str] = Field(min_length=1)
    spans: list[Annotated[StrictInt, Field(gt=0)]] = Field(default_factory=list, min_length=1)


class UnmanagedObjectSpec(StrictBaseModel):
    """An object on a managed sheet that qlix must preserve but never describes.

    The declaration carries identity only: no properties, no cell, no rendering. It
    exists so review can distinguish a known foreign object (extension, vendor widget)
    from one that appeared after the last review.
    """

    id: str = Field(min_length=1)
    type: str | None = Field(default=None, min_length=1)
    note: str | None = Field(default=None, max_length=400)

    @field_validator("id")
    @classmethod
    def validate_unmanaged_id(cls, value: str) -> str:
        return validate_pinned_id(value) or ""


class SheetSpec(StrictBaseModel):
    """Specification for a dashboard sheet."""

    title: str = Field(min_length=1)
    id: str | None = Field(default=None, description=PINNED_ID_DOC)
    title_expression: str | None = Field(default=None, min_length=2)
    description_expression: str | None = Field(default=None, min_length=2)
    show_condition: str | None = Field(default=None, min_length=2, pattern=r"^=")
    field_dependencies: list[FieldDependency] | None = Field(
        default=None, max_length=100, json_schema_extra={"uniqueItems": True}
    )
    description: str | None = None
    rank: StrictInt | None = Field(
        default=None,
        description="Optional integer Qlik sheet rank; lower ranks appear earlier in navigation.",
    )
    order: int | None = Field(default=None, ge=0)
    grid: list[int] | tuple[int, int]
    objects: dict[str, ObjectSpec]
    unmanaged: list[UnmanagedObjectSpec] = Field(default_factory=list, max_length=1000)
    rows: list[SheetRowSpec] = Field(default_factory=list, min_length=1, exclude=True)
    variable_dependencies: VariableDependencies | None = None
    scope_object: str | None = None
    mobile_layout: Literal["list", "grid"] | None = None
    grid_resolution: Literal["small", "medium", "large"] | None = None
    layout: (
        Annotated[ResponsiveSheetLayout | CustomSheetLayout, Field(discriminator="mode")] | None
    ) = None

    @model_serializer(mode="wrap")
    def serialize_sheet(self, handler: Any) -> dict[str, Any]:
        value = handler(self)
        for key in ("mobile_layout", "grid_resolution", "layout"):
            if getattr(self, key) is None:
                value.pop(key, None)
        return value

    @field_validator("id")
    @classmethod
    def validate_pinned_id(cls, value: str | None) -> str | None:
        return validate_pinned_id(value)

    @model_validator(mode="after")
    def validate_unmanaged_declarations(self) -> SheetSpec:
        seen: set[str] = set()
        for entry in self.unmanaged:
            if entry.id in seen:
                raise ValidationError(f"Unmanaged object {entry.id!r} is declared twice.")
            seen.add(entry.id)
        if self.id is not None and self.id in seen:
            raise ValidationError("A sheet cannot declare itself as an unmanaged object.")
        declared = {obj.id for obj in self.objects.values() if obj.id is not None}
        overlap = seen & declared
        if overlap:
            raise ValidationError(
                "These IDs are both declared and unmanaged: " + ", ".join(sorted(overlap))
            )
        return self

    @field_validator("grid")
    @classmethod
    def validate_grid(cls, v: Any) -> list[int]:
        if not isinstance(v, (list, tuple)):
            raise ValidationError(
                f"Grid must be a list/tuple of [columns, rows], got {type(v).__name__}"
            )
        if len(v) != 2:
            raise ValidationError(
                f"Grid must have exactly 2 elements [columns, rows], got {len(v)}"
            )
        result = []
        for i, val in enumerate(v):
            if isinstance(val, bool) or not isinstance(val, int):
                raise ValidationError(
                    f"Grid element at index {i} must be an integer, not {type(val).__name__}"
                )
            if not 1 <= val <= 1000:
                raise ValidationError(f"Grid dimensions must be integers from 1 to 1000, got {val}")
            result.append(val)
        return result

    @field_validator("title_expression", "description_expression", "show_condition")
    @classmethod
    def require_expression_marker(cls, value: str | None) -> str | None:
        """A sheet expression is a Qlik expression, so it must start with '='."""
        if value is not None and (not value.startswith("=") or not value[1:].strip()):
            raise ValidationError("Sheet text expressions must start with '=' and not be empty.")
        return value

    @field_validator("field_dependencies")
    @classmethod
    def validate_field_dependencies(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and (
            len(value) != len(set(value)) or any(field != field.strip() for field in value)
        ):
            raise ValidationError("Sheet field_dependencies must be unique, trimmed field names.")
        return value

    @model_validator(mode="after")
    def validate_condition_dependencies(self) -> SheetSpec:
        if self.field_dependencies is not None and self.show_condition is None:
            raise ValidationError("Sheet field_dependencies require a show_condition.")
        return self

    def resolved_objects(self) -> list[tuple[str, ObjectSpec]]:
        """Return list of (object_logical_key, ObjectSpec)."""
        for key in self.objects:
            validate_identifier(key, f"object key {key!r}")
        return list(self.objects.items())

    def container_parents(self) -> dict[str, str]:
        """Map every contained child object key to the container that owns it."""
        parents: dict[str, str] = {}
        for key, obj in self.objects.items():
            for reference in [
                *(tab.object for tab in obj.tabs or []),
                *(item.object for item in obj.layout_items or []),
            ]:
                parents[reference] = key
        return parents

    @model_validator(mode="after")
    def validate_containers(self) -> SheetSpec:
        """Keep container children on the same sheet, non-nested and singly owned."""
        parents: dict[str, str] = {}
        for key, obj in self.objects.items():
            references = [tab.object for tab in obj.tabs or []]
            references.extend(item.object for item in obj.layout_items or [])
            for reference in references:
                if reference not in self.objects:
                    raise DanglingReferenceError(
                        f"Container '{key}' references undefined object '{reference}'."
                    )
                if self.objects[reference].type in ("container", "layout_container"):
                    raise ValidationError(
                        "Nested or self-referencing containers are not supported."
                    )
                if reference in parents:
                    raise ValidationError("A chart can belong to only one container.")
                if reference == key:
                    raise ValidationError("A container cannot contain itself.")
                parents[reference] = key
        for key, obj in self.objects.items():
            if key not in parents:
                continue
            if obj.type == "straight_table" and obj.chart_exploration:
                raise ValidationError("Chart exploration is not supported inside containers.")
            if obj.position is not None:
                raise ValidationError("Container child charts must omit 'position'.")
            if obj.show_condition is not None:
                raise ValidationError(
                    "Objects inside containers must declare show_condition on the parent item."
                )
        return self

    @model_validator(mode="after")
    def resolve_rows(self) -> SheetSpec:
        """Lower authoring rows to sheet cells; retain declaration order and container layout."""
        if not self.rows:
            return self
        parents = self.container_parents()
        cols, height = self.grid
        positions = {}
        top = 0
        for index, row in enumerate(self.rows):
            where = f"rows[{index}]"
            count = len(row.items)
            if count > cols:
                raise ValueError(f"{where}: {count} items exceed grid width {cols}")
            if top + row.height > height:
                raise ValueError(f"{where}: bottom {top + row.height} exceeds grid height {height}")
            widths = row.spans
            if widths:
                if len(widths) != count or sum(widths) != cols:
                    raise ValueError(f"{where}: spans must give {count} widths totaling {cols}")
            else:
                width, remainder = divmod(cols, count)
                widths = [width + (i < remainder) for i in range(count)]
            left = 0
            for key, width in zip(row.items, widths, strict=True):
                if key not in self.objects:
                    raise ValueError(f"{where}: unknown object '{key}'")
                if key in parents:
                    raise ValueError(f"{where}: '{key}' is a child of '{parents[key]}'")
                if key in positions:
                    raise ValueError(f"{where}: duplicate object '{key}'")
                positions[key] = [left, top, width, row.height]
                left += width
            top += row.height
        for key, obj in self.objects.items():
            if "position" in obj.model_fields_set:
                raise ValueError(f"rows cannot be combined with 'position' on '{key}'")
            if key not in positions and key not in parents:
                raise ValueError(f"rows missing root object '{key}'")
        self.objects = {
            key: obj.model_copy(update={"position": positions[key]}) if key in positions else obj
            for key, obj in self.objects.items()
        }
        self.rows = []
        return self


class FrontendSpec(StrictBaseModel):
    """Top-level declarative Qlik frontend specification."""

    version: Literal[1, "1"]
    app: str
    dimensions: dict[str, DimensionSpec]
    selection_policy: PeriodSelectionPolicySpec | None = None
    measures: dict[str, MeasureSpec]
    sheets: dict[str, SheetSpec]
    retire_sheets: list[str] = Field(
        default_factory=list,
        max_length=1000,
        description=(
            "Explicit previously-owned sheet IDs to destroy with the separate frontend_retire "
            "capability. Absence from sheets still conflicts."
        ),
    )

    @field_validator("retire_sheets")
    @classmethod
    def validate_retire_sheets(cls, values: list[str]) -> list[str]:
        if len(values) != len(set(values)):
            raise ValidationError("retire_sheets IDs must be unique.")
        for value in values:
            validate_library_id(value)
        return values

    @field_validator("version", mode="before")
    @classmethod
    def validate_version(cls, v: Any) -> str:
        if isinstance(v, bool) or type(v) not in (int, str) or v not in (1, "1"):
            raise UnsupportedVersionError(
                f"Unsupported specification version: {v!r}. Supported version is '1'."
            )
        return "1"

    @field_validator("app")
    @classmethod
    def validate_app_name(cls, v: str) -> str:
        return validate_identifier(v, "app name")

    def _validate_keys_and_sheet_order(self) -> list[tuple[str, SheetSpec]]:
        """Validate the declared logical keys and the all-or-nothing sheet order."""
        # Validate dimension logical keys
        for dim_key in self.dimensions:
            validate_identifier(dim_key, "dimension key")

        # Validate measure logical keys
        for meas_key in self.measures:
            validate_identifier(meas_key, "measure key")

        for sheet_key in self.sheets:
            validate_identifier(sheet_key, "sheet key")
        sheet_entries = list(self.sheets.items())
        sheet_orders = [sheet.order for _, sheet in sheet_entries]
        if any(order is not None for order in sheet_orders):
            if any(order is None for order in sheet_orders):
                raise ValidationError("Declare 'order' for every sheet or none of them.")
            if len(sheet_orders) != len(set(sheet_orders)):
                raise ValidationError("Sheet 'order' values must be unique.")
        return sheet_entries

    def _validate_pinned_ids(self, sheet_entries: list[tuple[str, SheetSpec]]) -> None:
        """Check effective IDs after explicit IDs and derived IDs share a namespace."""
        seen: dict[str, str] = {}

        def add(object_id: str, where: str) -> None:
            if object_id in seen:
                raise ValidationError(
                    f"Qlik ID {object_id!r} is declared twice: {seen[object_id]} and {where}."
                )
            seen[object_id] = where

        references: set[str] = set()
        for kind, masters in (("dim", self.dimensions), ("meas", self.measures)):
            for key, master in masters.items():
                if master.library_id is not None:
                    references.add(master.library_id)
                elif not master.inline:
                    add(f"{self.app}__{kind}__{key}", f"{kind}.{key}")
        for reference in sorted(references):
            add(reference, "referenced library item")
        for sheet_key, sheet in sheet_entries:
            sheet_id = effective_sheet_id(self.app, sheet_key, sheet)
            where = f"sheets.{sheet_key}"
            add(sheet_id, where)
            for obj_key, obj in sheet.resolved_objects():
                obj_id = effective_object_id(self.app, sheet_key, sheet, obj_key, obj)
                location = f"{where}.objects.{obj_key}"
                add(obj_id, location)
                if obj.type == "filter":
                    for field_key in obj.resolved_dimensions():
                        child_id = (obj.listbox_ids or {}).get(field_key)
                        add(child_id or f"{obj_id}__field__{field_key}", f"{location}.{field_key}")
            for entry in sheet.unmanaged:
                add(entry.id, f"{where}.unmanaged")
        for index, sheet_id in enumerate(self.retire_sheets):
            add(sheet_id, f"retire_sheets[{index}]")

    def _validate_selection_policy(self) -> None:
        """Check the selection policy against the declared dimensions and sheets."""
        if self.selection_policy is None:
            if any(measure.period_scope == "current" for measure in self.measures.values()):
                raise ValidationError("Current-period measures require 'selection_policy'.")
            if any(sheet.scope_object is not None for sheet in self.sheets.values()):
                raise ValidationError("'scope_object' requires 'selection_policy'.")
        else:
            if self.selection_policy.role_year_dimension not in self.dimensions:
                raise DanglingReferenceError(
                    "Selection policy references undefined role-year dimension "
                    f"'{self.selection_policy.role_year_dimension}'."
                )
            if self.dimensions[self.selection_policy.role_year_dimension].field is None:
                raise ValidationError(
                    "The selection policy role-year dimension must be field-backed."
                )
            if self.dimensions[self.selection_policy.role_year_dimension].semantic_role not in (
                None,
                "period",
            ):
                raise ValidationError(
                    "The selection policy role-year dimension must have role 'period'."
                )
            if not any(sheet.scope_object is not None for sheet in self.sheets.values()):
                raise ValidationError(
                    "A selection policy requires at least one sheet 'scope_object'."
                )

    def _validate_measure_period_scopes(self) -> None:
        """Require the role-year token exactly on current-period measures."""
        for measure_key, measure in self.measures.items():
            has_token = ROLE_YEAR_SET_TOKEN in measure.expression
            if measure.period_scope == "current" and not has_token:
                raise ValidationError(
                    f"Current-period measure '{measure_key}' must include "
                    f"'{ROLE_YEAR_SET_TOKEN}' in its expression."
                )
            if measure.period_scope == "annual" and has_token:
                raise ValidationError(
                    f"Annual measure '{measure_key}' cannot include '{ROLE_YEAR_SET_TOKEN}'."
                )

    def _validate_variable_controls(self, sheet_entries: list[tuple[str, SheetSpec]]) -> None:
        """Keep slider/button controls and the actions that drive them consistent.

        A set-variable action writes a literal into a variable a variable input owns, so a
        value the control cannot represent (outside its bounds, off its step, or absent
        from its options) would leave the dashboard in a state the control cannot show.
        """
        contracts: dict[str, tuple[tuple[Any, ...], str]] = {}
        set_actions: list[tuple[str, str, str]] = []
        for sheet_key, sheet in sheet_entries:
            for obj_key, obj in sheet.resolved_objects():
                location = f"sheets.{sheet_key}.objects.{obj_key}"
                if obj.type == "variable_input" and obj.variable_name is not None:
                    contract = (
                        obj.input_mode,
                        obj.min_value,
                        obj.max_value,
                        obj.step,
                        tuple((option.value, option.label) for option in (obj.options or [])),
                    )
                    previous = contracts.get(obj.variable_name)
                    if previous is not None and previous[0] != contract:
                        raise ValidationError(
                            f"Variable inputs for '{obj.variable_name}' must use the same mode, "
                            f"bounds, step, and options; conflicting controls at "
                            f"{previous[1]} and {location}."
                        )
                    contracts[obj.variable_name] = (contract, location)
                for action_index, action in enumerate(obj.button_actions or []):
                    if isinstance(action, SetVariableActionSpec):
                        set_actions.append(
                            (
                                action.variable,
                                action.value,
                                f"{location}.button_actions[{action_index}]",
                            )
                        )
        for variable, value, location in set_actions:
            entry = contracts.get(variable)
            if entry is None:
                continue
            contract, input_location = entry
            mode, min_value, max_value, step, options = contract
            if mode == "buttons":
                allowed = {option_value for option_value, _ in options}
                if value not in allowed:
                    raise ValidationError(
                        f"Set-variable action at {location} assigns a value outside the "
                        f"options for '{variable}' controlled at {input_location}."
                    )
                continue
            try:
                numeric_value = Decimal(value)
                lower_bound = Decimal(str(min_value))
                upper_bound = Decimal(str(max_value))
                increment = Decimal(str(step))
            except (InvalidOperation, TypeError, ValueError) as error:
                raise ValidationError(
                    f"Set-variable action at {location} must assign a numeric value compatible "
                    f"with the slider for '{variable}' at {input_location}."
                ) from error
            if not numeric_value.is_finite() or not lower_bound <= numeric_value <= upper_bound:
                raise ValidationError(
                    f"Set-variable action at {location} assigns a value outside the slider "
                    f"bounds for '{variable}' controlled at {input_location}."
                )
            if (numeric_value - lower_bound) % increment != 0:
                raise ValidationError(
                    f"Set-variable action at {location} assigns a value that does not match "
                    f"the slider step for '{variable}' controlled at {input_location}."
                )

    def _validate_sheet_scope_object(self, sheet_key: str, sheet: SheetSpec) -> None:
        """Check one sheet's scope_object against its objects and subtitle rules."""
        if self.selection_policy is not None:
            if sheet.scope_object is not None and sheet.scope_object not in sheet.objects:
                raise DanglingReferenceError(
                    f"Sheet '{sheet_key}' scope_object '{sheet.scope_object}' is undefined."
                )
            if sheet.scope_object is not None:
                scope_subject = f"Scope object '{sheet.scope_object}' on sheet '{sheet_key}'"
                scope_object = sheet.objects[sheet.scope_object]
                # The compiler writes the scope line into the object's subtitle, so a
                # declared subtitle, a subtitle expression, or hidden titles would
                # silently discard it.
                if scope_object.subtitle is not None:
                    raise ValidationError(f"{scope_subject} cannot also define a static subtitle.")
                if scope_object.subtitle_expression is not None:
                    raise ValidationError(
                        f"{scope_subject} cannot also define a subtitle expression."
                    )
                if scope_object.show_titles is False:
                    raise ValidationError(f"{scope_subject} must display its titles.")
        elif sheet.scope_object is not None:
            raise ValidationError("'scope_object' requires 'selection_policy'.")

    def _validate_object_references(self, obj: ObjectSpec, obj_key: str, sheet_key: str) -> None:
        """Check that an object's resolved dimensions and measures are declared."""
        # Check dimension references
        for d_ref in obj.resolved_dimensions():
            if d_ref not in self.dimensions:
                raise DanglingReferenceError(
                    f"Object '{obj_key}' on sheet '{sheet_key}' references undefined dimension '{d_ref}'. "
                    f"Available dimensions: {sorted(self.dimensions.keys())}"
                )
        for d_ref, options in (obj.listbox_options or {}).items():
            labels = options.field_labels
            if labels and len(labels) != len(self.dimensions[d_ref].q_field_defs):
                raise ValidationError(
                    f"Listbox field_labels for dimension '{d_ref}' must match its field count."
                )

        if obj.type == "histogram" and self.dimensions[obj.resolved_dimensions()[0]].field is None:
            raise ValidationError(
                f"Histogram '{obj_key}' on sheet '{sheet_key}' requires a field-backed "
                "dimension (not calculated or grouped)."
            )

        if obj.type == "boxplot" and any(
            self.dimensions[key].field is None for key in obj.resolved_dimensions()
        ):
            raise ValidationError(
                "Box plot dimensions must be literal fields, not grouped or calculated."
            )
        if obj.type == "distribution" and any(
            self.dimensions[key].field is None and self.dimensions[key].drill_down is None
            for key in obj.resolved_dimensions()
        ):
            raise ValidationError(
                f"Distribution plot '{obj_key}' on sheet '{sheet_key}': dimensions must use "
                "literal fields or field-backed drill-down; calculated and cyclic dimensions "
                "are unsupported."
            )

        if obj.color is not None and obj.color.mode == "categories":
            color_dimension = obj.color.dimension
            if color_dimension is None or color_dimension not in obj.resolved_dimensions():
                raise ValidationError(
                    f"Object '{obj_key}' on sheet '{sheet_key}' colors by a dimension it "
                    "does not declare."
                )
            if self.dimensions[color_dimension].field is None:
                raise ValidationError(
                    f"Object '{obj_key}' on sheet '{sheet_key}' requires a literal field "
                    "dimension for category colors."
                )
        if (
            isinstance(obj.navigation, SheetNavigationSpec)
            and obj.navigation.sheet not in self.sheets
        ):
            raise DanglingReferenceError(
                f"Button '{obj_key}' on sheet '{sheet_key}' references an undefined "
                f"navigation sheet '{obj.navigation.sheet}'."
            )
        if obj.kpi_link_sheet is not None and obj.kpi_link_sheet not in self.sheets:
            raise DanglingReferenceError(
                f"KPI '{obj_key}' on sheet '{sheet_key}' references an undefined link sheet."
            )

        # Check measure references
        for m_ref in obj.resolved_measures():
            if m_ref not in self.measures:
                raise DanglingReferenceError(
                    f"Object '{obj_key}' on sheet '{sheet_key}' references undefined measure '{m_ref}'. "
                    f"Available measures: {sorted(self.measures.keys())}"
                )

    def _validate_pivot_measure_sort_dimensions(
        self, obj: ObjectSpec, obj_key: str, sheet_key: str
    ) -> None:
        """Refuse a Y-value sort over calculated dimensions, which the Engine cannot rank."""
        if obj.pivot is None or obj.pivot.sort_by_first_measure is None:
            return
        if any(
            self.dimensions[dim_ref].expression is not None for dim_ref in obj.resolved_dimensions()
        ):
            raise ValidationError(
                f"Object '{obj_key}' on sheet '{sheet_key}': Pivot sort_by_first_measure "
                "does not support calculated dimensions."
            )

    def _validate_object_period_role(self, obj: ObjectSpec, obj_key: str, sheet_key: str) -> None:
        """Check an object's period_role against the selection policy and its measures."""
        if self.selection_policy is not None and obj.resolved_measures():
            if obj.period_role is None:
                raise ValidationError(
                    f"Object '{obj_key}' on sheet '{sheet_key}' requires "
                    "'period_role' when selection_policy is set."
                )
            expected_scope = "current" if obj.period_role == "current" else "annual"
            if any(
                self.measures[m_ref].period_scope != expected_scope
                for m_ref in obj.resolved_measures()
            ):
                raise ValidationError(
                    f"Object '{obj_key}' on sheet '{sheet_key}' has measures that do not "
                    f"match period_role '{obj.period_role}'."
                )
            has_role_year_dimension = (
                self.selection_policy.role_year_dimension in obj.resolved_dimensions()
            )
            if obj.period_role == "trend":
                if obj.period_dimension is None:
                    raise ValidationError(
                        f"Trend object '{obj_key}' on sheet '{sheet_key}' requires "
                        "'period_dimension'."
                    )
                if obj.period_dimension not in self.dimensions:
                    raise DanglingReferenceError(
                        f"Trend object '{obj_key}' on sheet '{sheet_key}' references "
                        f"undefined period_dimension '{obj.period_dimension}'."
                    )
                if obj.period_dimension not in obj.resolved_dimensions():
                    raise ValidationError(
                        f"Trend object '{obj_key}' on sheet '{sheet_key}' must include "
                        f"period_dimension '{obj.period_dimension}' in its dimensions."
                    )
                if self.dimensions[obj.period_dimension].semantic_role not in (None, "period"):
                    raise ValidationError(
                        f"Trend object '{obj_key}' period_dimension must have role 'period'."
                    )
            if obj.period_role == "current" and has_role_year_dimension:
                raise ValidationError(
                    f"Current-period object '{obj_key}' on sheet '{sheet_key}' cannot "
                    "include the role-year dimension; use annual trend measures."
                )
        elif obj.period_role is not None:
            raise ValidationError(
                f"Object '{obj_key}' on sheet '{sheet_key}' uses 'period_role' "
                "without 'selection_policy'."
            )

    def _validate_object_geometry(
        self,
        obj: ObjectSpec,
        obj_key: str,
        sheet_key: str,
        grid_cols: int,
        grid_rows: int,
        placed_cells: list[tuple[str, int, int, int, int]],
    ) -> None:
        """Check one object's bounds, then its overlap with the sheet's placed cells."""
        if obj.position is None:
            raise ValidationError(f"Object '{obj_key}' on sheet '{sheet_key}' requires 'position'.")
        # Bounds check
        col, row, width, height = (
            obj.position[0],
            obj.position[1],
            obj.position[2],
            obj.position[3],
        )
        if col + width > grid_cols or row + height > grid_rows:
            raise OutOfBoundsCellError(
                f"Object '{obj_key}' on sheet '{sheet_key}' exceeds grid boundaries. "
                f"Position [col={col}, row={row}, width={width}, height={height}] "
                f"exceeds grid [columns={grid_cols}, rows={grid_rows}]."
            )

        # Overlap check
        for other_key, o_col, o_row, o_w, o_h in placed_cells:
            # Check if rectangles intersect
            intersect_x = max(col, o_col) < min(col + width, o_col + o_w)
            intersect_y = max(row, o_row) < min(row + height, o_row + o_h)
            if intersect_x and intersect_y:
                raise OverlappingCellsError(
                    f"Objects '{other_key}' and '{obj_key}' on sheet '{sheet_key}' overlap: "
                    f"'{other_key}' at [{o_col}, {o_row}, {o_w}, {o_h}] and "
                    f"'{obj_key}' at [{col}, {row}, width={width}, height={height}]."
                )
        placed_cells.append((obj_key, col, row, width, height))

    @model_validator(mode="after")
    def validate_references_and_geometry(self) -> FrontendSpec:
        sheet_entries = self._validate_keys_and_sheet_order()
        self._validate_pinned_ids(sheet_entries)
        self._validate_selection_policy()
        self._validate_measure_period_scopes()
        self._validate_variable_controls(sheet_entries)

        for sheet_key, sheet in sheet_entries:
            self._validate_sheet_scope_object(sheet_key, sheet)

            grid_cols, grid_rows = sheet.grid[0], sheet.grid[1]
            placed_cells: list[tuple[str, int, int, int, int]] = []

            for obj_key, obj in sheet.resolved_objects():
                self._validate_object_references(obj, obj_key, sheet_key)
                self._validate_pivot_measure_sort_dimensions(obj, obj_key, sheet_key)
                self._validate_object_period_role(obj, obj_key, sheet_key)
                # A contained chart renders inside its container, so its sheet
                # position is not a placed cell: the container occupies it.
                if obj_key in sheet.container_parents():
                    continue
                self._validate_object_geometry(
                    obj, obj_key, sheet_key, grid_cols, grid_rows, placed_cells
                )

        return self

    def resolved_sheets(self) -> list[tuple[str, SheetSpec]]:
        """Return sheets as ordered list of (sheet_logical_key, SheetSpec)."""
        items = list(self.sheets.items())
        if any(sheet.order is not None for _, sheet in items):
            return sorted(items, key=lambda item: item[1].order or 0)
        return items


def parse_spec(spec_input: dict[str, Any] | str | Path) -> FrontendSpec:
    """Parse, strictly validate, and return a FrontendSpec from dict, YAML string, or file Path."""
    if isinstance(spec_input, Path):
        data = load_yaml_file(spec_input)
    elif isinstance(spec_input, str):
        data = load_yaml_string(spec_input)
    elif isinstance(spec_input, dict):
        _assert_finite_numbers(spec_input)
        data = spec_input
    else:
        raise ValidationError(f"Invalid specification input type: {type(spec_input).__name__}")

    try:
        return FrontendSpec.model_validate(data)
    except PydanticValidationError as exc:
        raise ValidationError(f"Specification validation error: {exc}") from exc
