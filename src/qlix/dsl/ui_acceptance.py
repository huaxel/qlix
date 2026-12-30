"""Typed browser acceptance suites, bound offline to a frontend specification.

A suite is a checkpoint list a human would otherwise run by hand: click a button,
reload, then assert that a KPI reads the expected text or that a table shows the
expected row. ``compile_ui_acceptance`` resolves every declared sheet and object
key against the specification, so a suite can never name an object the
specification does not define. It never connects to Qlik and never evaluates an
expression; the resulting manifest contains ids and expected values only.

The manifest is consumed by ``frontend_ui_acceptance.mjs``, which
drives a real client. Keep the two in step: a manifest that compiles and is then
rejected by the runner fails live for the wrong reason.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlsplit

from pydantic import ConfigDict, Field, field_validator, model_serializer, model_validator

from .spec import (
    TABLE_OBJECT_TYPES,
    FrontendSpec,
    ObjectSpec,
    StrictBaseModel,
    ValidationError,
    effective_object_id,
    effective_sheet_id,
    load_yaml_file,
    validate_identifier,
)

CONTAINER_OBJECT_TYPES = ("container",)


def _edge_whitespace(value: str) -> bool:
    """Whether the edge characters are ones the runner's ``trim()`` would remove.

    Python's ``str.strip`` and JavaScript's ``String.prototype.trim`` disagree: JS also
    trims U+FEFF, so text accepted here would be rejected by
    ``frontend_ui_acceptance.mjs`` only after compiling. Refuse the union at
    compile time; the compiler being stricter than the runner is safe, the reverse is not.
    """
    if not value:
        return False
    return value[0].isspace() or value[-1].isspace() or "\ufeff" in (value[0], value[-1])


class UiButtonExpectation(StrictBaseModel):
    object: str
    enabled: bool = Field(strict=True)


class UiValueExpectation(StrictBaseModel):
    object: str
    text: str = Field(min_length=1, max_length=200)
    changed: bool = Field(default=False, strict=True)

    @model_serializer(mode="wrap")
    def serialize_value(self, handler: Any) -> dict[str, Any]:
        value = handler(self)
        if not self.changed:
            value.pop("changed", None)
        return value

    @field_validator("text")
    @classmethod
    def no_outer_whitespace(cls, value: str) -> str:
        if _edge_whitespace(value):
            raise ValueError("KPI expected text must not have outer whitespace.")
        return value


class UiColorExpectation(StrictBaseModel):
    object: str
    part: Literal["kpi_value", "kpi_title", "button_background"] = "kpi_value"
    color: str = Field(min_length=7, max_length=7, pattern=r"^#[0-9a-fA-F]{6}$")


class UiTabSelection(StrictBaseModel):
    """One tab of one container: the container object key and the tab's child key."""

    container: str
    object: str


class UiTabRowExpectation(StrictBaseModel):
    """Whether a container's native tab strip is rendered."""

    container: str
    visible: bool = Field(strict=True)


class UiObjectVisibilityExpectation(StrictBaseModel):
    """Whether a conditionally displayed layout-container child is rendered."""

    object: str
    visible: bool = Field(strict=True)


class UiTextExpectation(StrictBaseModel):
    object: str
    text: str = Field(min_length=1, max_length=200, pattern=r"\S")


class UiTableHeaderExpectation(StrictBaseModel):
    object: str
    text: str = Field(min_length=1, max_length=200, pattern=r"\S")
    visible: bool = Field(strict=True)

    @field_validator("text")
    @classmethod
    def trimmed_header(cls, value: str) -> str:
        if _edge_whitespace(value):
            raise ValueError("Table header text must be trimmed.")
        return value


class UiTableRowExpectation(StrictBaseModel):
    object: str
    cells: list[str] = Field(
        min_length=1, max_length=40, description="Use an empty string for a blank displayed cell."
    )
    before_cells: list[str] | None = Field(default=None, min_length=1, max_length=40)
    visible: bool = Field(default=True, strict=True)

    @field_validator("cells", "before_cells")
    @classmethod
    def trimmed_cells(cls, values: list[str] | None) -> list[str] | None:
        if values is not None and (
            not any(values) or any(len(value) > 200 or _edge_whitespace(value) for value in values)
        ):
            raise ValueError(
                "Table cells must be trimmed and bounded, with a nonblank cell per row."
            )
        return values

    @model_validator(mode="after")
    def distinct_rows(self) -> UiTableRowExpectation:
        if self.before_cells == self.cells:
            raise ValueError("Table row order requires distinct row values.")
        if self.before_cells is not None and not self.visible:
            raise ValueError("Table row order requires a visible row.")
        return self

    @model_serializer(mode="wrap")
    def serialize_row(self, handler: Any) -> dict[str, Any]:
        value = handler(self)
        if self.before_cells is None:
            value.pop("before_cells", None)
        return value


class UiStep(StrictBaseModel):
    model_config = ConfigDict(
        json_schema_extra=cast(
            Any,
            {
                "allOf": [
                    {
                        "anyOf": [
                            *[
                                {
                                    "required": [name],
                                    "properties": {name: {"type": "array", "minItems": 1}},
                                }
                                for name in (
                                    "buttons",
                                    "values",
                                    "colors",
                                    "texts",
                                    "table_headers",
                                    "table_rows",
                                    "hidden_tabs",
                                    "tab_rows",
                                    "visibility",
                                )
                            ],
                            {
                                "required": ["select_tab"],
                                "properties": {"select_tab": {"type": "object"}},
                            },
                            {
                                "required": ["expect_tab"],
                                "properties": {"expect_tab": {"type": "object"}},
                            },
                            {
                                "required": ["click_kpi_link"],
                                "properties": {"click_kpi_link": {"type": "string"}},
                            },
                            {
                                "required": ["expect_sheet"],
                                "properties": {"expect_sheet": {"type": "string"}},
                            },
                            {
                                "required": ["reload"],
                                "properties": {"reload": {"const": True}},
                            },
                        ]
                    },
                    {
                        "not": {
                            "required": ["click", "reload"],
                            "properties": {
                                "click": {"type": "string"},
                                "reload": {"const": True},
                            },
                        }
                    },
                    {
                        "not": {
                            "required": ["click_kpi_link", "click"],
                            "properties": {
                                "click_kpi_link": {"type": "string"},
                                "click": {"type": "string"},
                            },
                        }
                    },
                    {
                        "not": {
                            "required": ["click_kpi_link", "reload"],
                            "properties": {
                                "click_kpi_link": {"type": "string"},
                                "reload": {"const": True},
                            },
                        }
                    },
                    {
                        "not": {
                            "required": ["click", "select_tab"],
                            "properties": {
                                "click": {"type": "string"},
                                "select_tab": {"type": "object"},
                            },
                        }
                    },
                    {
                        "not": {
                            "required": ["reload", "select_tab"],
                            "properties": {
                                "reload": {"const": True},
                                "select_tab": {"type": "object"},
                            },
                        }
                    },
                    {
                        "if": {
                            "required": ["click_kpi_link"],
                            "properties": {"click_kpi_link": {"type": "string"}},
                        },
                        "then": {
                            "required": ["expect_sheet"],
                            "properties": {"expect_sheet": {"type": "string"}},
                        },
                    },
                    {
                        "if": {
                            "required": ["click_enabled"],
                            "properties": {"click_enabled": {"const": False}},
                        },
                        "then": {
                            "required": ["click", "values"],
                            "properties": {
                                "click": {"type": "string"},
                                "values": {"type": "array", "minItems": 1},
                            },
                        },
                    },
                    {
                        "if": {
                            "required": ["values"],
                            "properties": {
                                "values": {
                                    "type": "array",
                                    "contains": {
                                        "required": ["changed"],
                                        "properties": {"changed": {"const": True}},
                                    },
                                }
                            },
                        },
                        "then": {
                            "required": ["click"],
                            "properties": {
                                "click": {"type": "string"},
                                "click_enabled": {"const": True},
                            },
                        },
                    },
                ]
            },
        )
    )
    name: str
    sheet: str
    click: str | None = None
    click_kpi_link: str | None = None
    click_enabled: bool = Field(default=True, strict=True)
    reload: bool = Field(default=False, strict=True)
    select_tab: UiTabSelection | None = None
    expect_tab: UiTabSelection | None = None
    expect_sheet: str | None = None
    buttons: list[UiButtonExpectation] = Field(default_factory=list, max_length=20)
    values: list[UiValueExpectation] = Field(default_factory=list, max_length=20)
    colors: list[UiColorExpectation] = Field(default_factory=list, max_length=20)
    texts: list[UiTextExpectation] = Field(default_factory=list, max_length=20)
    hidden_tabs: list[UiTabSelection] = Field(default_factory=list, max_length=12)
    tab_rows: list[UiTabRowExpectation] = Field(default_factory=list, max_length=20)
    visibility: list[UiObjectVisibilityExpectation] = Field(default_factory=list, max_length=20)
    table_headers: list[UiTableHeaderExpectation] = Field(default_factory=list, max_length=20)
    table_rows: list[UiTableRowExpectation] = Field(default_factory=list, max_length=20)

    @model_serializer(mode="wrap")
    def serialize_step(self, handler: Any) -> dict[str, Any]:
        value = handler(self)
        if self.click_kpi_link is None:
            value.pop("click_kpi_link", None)
        if self.select_tab is None:
            value.pop("select_tab", None)
        if self.expect_tab is None:
            value.pop("expect_tab", None)
        if not self.hidden_tabs:
            value.pop("hidden_tabs", None)
        if not self.tab_rows:
            value.pop("tab_rows", None)
        if not self.visibility:
            value.pop("visibility", None)
        if not self.table_headers:
            value.pop("table_headers", None)
        if not self.table_rows:
            value.pop("table_rows", None)
        return value

    @model_validator(mode="after")
    def meaningful_step(self) -> UiStep:
        validate_identifier(self.name, "UI step")
        for checks in (self.buttons, self.values, self.texts):
            objects = [check.object for check in checks]
            if len(objects) != len(set(objects)):
                raise ValueError("A UI checkpoint cannot repeat an assertion target.")
        color_targets = [(check.object, check.part) for check in self.colors]
        if len(color_targets) != len(set(color_targets)):
            raise ValueError("A UI checkpoint cannot repeat a color target.")
        header_targets = [(item.object, item.text) for item in self.table_headers]
        if len(header_targets) != len(set(header_targets)):
            raise ValueError("A UI checkpoint cannot repeat a table header target.")
        if {item.object for item in self.table_headers} - {
            item.object for item in self.table_headers if item.visible
        }:
            raise ValueError("Each table header check requires a visible anchor header.")
        row_targets = [(item.object, tuple(item.cells)) for item in self.table_rows]
        if len(row_targets) != len(set(row_targets)):
            raise ValueError("A UI checkpoint cannot repeat a table row target.")
        hidden_targets = [(tab.container, tab.object) for tab in self.hidden_tabs]
        if len(hidden_targets) != len(set(hidden_targets)):
            raise ValueError("A UI checkpoint cannot repeat a hidden tab target.")
        if len({row.container for row in self.tab_rows}) != len(self.tab_rows):
            raise ValueError("A UI checkpoint cannot repeat a tab-row target.")
        visibility_targets = [item.object for item in self.visibility]
        if len(visibility_targets) != len(set(visibility_targets)):
            raise ValueError("A UI checkpoint cannot repeat an object visibility target.")
        active = self.expect_tab or self.select_tab
        if active is not None and any(
            row.container == active.container and not row.visible for row in self.tab_rows
        ):
            raise ValueError("An active tab requires its tab row to be visible.")
        # Keep this anchor set identical to frontend_ui_acceptance.mjs; a manifest that
        # compiles and is then rejected by the runner fails live for the wrong reason.
        if any(not item.visible for item in self.table_rows) and not (
            self.buttons
            or self.colors
            or self.values
            or self.texts
            or any(item.visible for item in self.table_headers)
            or any(item.visible for item in self.table_rows)
            or any(tab.visible for tab in self.tab_rows)
            or any(item.visible for item in self.visibility)
        ):
            raise ValueError(
                "A hidden table row check requires a visible assertion on the same sheet."
            )
        if self.reload and self.expect_sheet not in (None, self.sheet):
            raise ValueError("A reload stays on its own sheet; it cannot expect another one.")
        if self.click_kpi_link is not None and self.expect_sheet in (None, self.sheet):
            raise ValueError("KPI link acceptance requires its declared destination sheet.")
        if self.select_tab is not None:
            if self.expect_sheet not in (None, self.sheet):
                raise ValueError("Tab selection must remain on the same sheet.")
            if self.expect_tab is not None and self.expect_tab != self.select_tab:
                raise ValueError("A tab action must expect the selected tab.")
        if (
            sum(
                (
                    self.click is not None,
                    self.click_kpi_link is not None,
                    self.reload,
                    self.select_tab is not None,
                )
            )
            > 1
        ):
            raise ValueError("A step may perform only one click, KPI link, tab, or reload action.")
        if not self.click_enabled and self.click is None:
            raise ValueError("click_enabled requires a click target.")
        if not (
            self.buttons
            or self.values
            or self.colors
            or self.expect_sheet
            or self.texts
            or self.table_headers
            or self.table_rows
            or self.hidden_tabs
            or self.tab_rows
            or self.visibility
            or self.select_tab
            or self.expect_tab
            or self.click_kpi_link
        ):
            raise ValueError("A UI step requires a rendered assertion or expected navigation.")
        if self.click is not None and not self.click_enabled and not self.values:
            raise ValueError("Disabled clicks require a rendered value assertion for side effects.")
        if not self.click_enabled and self.expect_sheet not in (None, self.sheet):
            raise ValueError("Disabled clicks must remain on their source sheet.")
        if any(item.changed for item in self.values) and (
            self.click is None
            or not self.click_enabled
            or self.expect_sheet not in (None, self.sheet)
        ):
            raise ValueError("Changed value checks require an enabled click on the same sheet.")
        return self


class UiSuite(StrictBaseModel):
    version: int = Field(strict=True, ge=1, le=1)
    start_sheet: str
    steps: list[UiStep] = Field(min_length=1, max_length=100)
    cleanup: list[UiStep] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def unique_names(self) -> UiSuite:
        names = [step.name for step in [*self.steps, *self.cleanup]]
        if len(names) != len(set(names)):
            raise ValueError("UI step names must be unique, including cleanup.")
        return self


def load_ui_acceptance(path: Path) -> UiSuite:
    return UiSuite.model_validate(load_yaml_file(path))


def _hash(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def compile_ui_acceptance(
    spec: FrontendSpec,
    suite: UiSuite,
    base_url: str,
    app_id: str,
) -> dict[str, Any]:
    """Resolve only declared sheet/object keys; never connect or evaluate expressions."""
    try:
        if not isinstance(base_url, str) or not base_url.startswith("https://"):
            raise ValueError
        url = urlsplit(base_url)
        port = url.port
    except ValueError:
        raise ValidationError("UI acceptance requires a plain HTTPS Qlik base URL.") from None
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or url.password is not None
        or url.query
        or url.fragment
        or re.search(r"[\s\\%]", base_url)
        or any(unicodedata.category(char) in {"Cc", "Cf"} for char in base_url)
        or (port is not None and not 1 <= port <= 65535)
        or any(part in (".", "..") for part in url.path.split("/"))
    ):
        raise ValidationError("UI acceptance requires a plain HTTPS Qlik base URL.")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", app_id):
        raise ValidationError("Invalid physical app ID.")
    base_url = base_url.rstrip("/")

    def sheet(key: str) -> str:
        if key not in spec.sheets:
            raise ValidationError("UI acceptance references an undefined sheet.")
        return effective_sheet_id(spec.app, key, spec.sheets[key])

    def object_id(sheet_key: str, key: str) -> str:
        if sheet_key not in spec.sheets:
            raise ValidationError("UI acceptance references an undefined sheet.")
        sheet_spec = spec.sheets[sheet_key]
        objects = dict(sheet_spec.resolved_objects())
        if key not in objects:
            raise ValidationError("UI acceptance references an undefined object.")
        return effective_object_id(spec.app, sheet_key, sheet_spec, key, objects[key])

    def obj(
        sheet_key: str, key: str, required_type: str | tuple[str, ...]
    ) -> tuple[ObjectSpec, str]:
        sheet(sheet_key)
        objects = dict(spec.sheets[sheet_key].resolved_objects())
        allowed_types = (required_type,) if isinstance(required_type, str) else required_type
        if key not in objects or objects[key].type not in allowed_types:
            raise ValidationError("UI acceptance target is missing or has the wrong object type.")
        return objects[key], object_id(sheet_key, key)

    def tab_selection(sheet_key: str, selection: UiTabSelection) -> dict[str, Any]:
        container, container_id = obj(sheet_key, selection.container, CONTAINER_OBJECT_TYPES)
        tabs = container.tabs or []
        selected = next((tab for tab in tabs if tab.object == selection.object), None)
        if selected is None:
            raise ValidationError("UI acceptance tab is not a child of its container.")
        if sum(tab.label == selected.label for tab in tabs) != 1:
            raise ValidationError("UI acceptance tab label is ambiguous.")
        return {
            "id": container_id,
            "label": selected.label,
            "activeId": object_id(sheet_key, selected.object),
            "inactiveIds": [
                object_id(sheet_key, tab.object) for tab in tabs if tab.object != selected.object
            ],
        }

    def compile_step(step: UiStep) -> dict[str, Any]:
        target = step.expect_sheet or step.sheet
        active = step.expect_tab or step.select_tab
        result: dict[str, Any] = {
            "name": step.name,
            "sheet": sheet(step.sheet),
            "expectSheet": sheet(target),
            "reload": step.reload,
            "click": None,
            "buttons": [],
            "values": [],
            "colors": [],
            "texts": [],
            "hiddenTabs": [tab_selection(target, tab) for tab in step.hidden_tabs],
            "selectTab": tab_selection(step.sheet, step.select_tab) if step.select_tab else None,
            "expectTab": tab_selection(target, active) if active is not None else None,
        }
        if active is not None and active in step.hidden_tabs:
            raise ValidationError("A tab cannot be both active and hidden in the same checkpoint.")
        if step.visibility:
            result["objectVisibility"] = []
            parents = spec.sheets[target].container_parents()
            for expectation in step.visibility:
                parent_key = parents.get(expectation.object)
                if parent_key is None:
                    raise ValidationError(
                        "UI object visibility checks require a layout-container child."
                    )
                parent = spec.sheets[target].objects[parent_key]
                if parent.type != "layout_container" or not any(
                    item.object == expectation.object and item.show_condition is not None
                    for item in parent.layout_items or []
                ):
                    raise ValidationError(
                        "UI object visibility checks require a conditional layout-container child."
                    )
                child = spec.sheets[target].objects[expectation.object]
                _, key = obj(target, expectation.object, child.type)
                result["objectVisibility"].append({"id": key, "visible": expectation.visible})
        if step.tab_rows:
            result["tabRows"] = []
            for tab_row in step.tab_rows:
                _, key = obj(target, tab_row.container, CONTAINER_OBJECT_TYPES)
                result["tabRows"].append({"id": key, "visible": tab_row.visible})
        target_objects = [
            (key, item)
            for key, item in spec.sheets[target].resolved_objects()
            if item.position is not None
        ]
        if not target_objects:
            raise ValidationError("UI acceptance requires a rendered object on the target sheet.")
        result["readyObject"] = effective_object_id(
            spec.app,
            target,
            spec.sheets[target],
            target_objects[0][0],
            target_objects[0][1],
        )
        if step.click is not None:
            button, key = obj(step.sheet, step.click, "button")
            result["click"] = {
                "id": key,
                "label": button.button_label,
                "enabled": step.click_enabled,
            }
        if step.click_kpi_link is not None:
            kpi, key = obj(step.sheet, step.click_kpi_link, "kpi")
            if kpi.kpi_link_sheet is None or kpi.kpi_link_sheet != target:
                raise ValidationError(
                    "KPI link acceptance must target the KPI's declared destination sheet."
                )
            if kpi.kpi_link_new_tab is not False:
                raise ValidationError("KPI link acceptance requires explicit same-tab navigation.")
            result["clickKpiLink"] = {
                "id": key,
                "targetSheet": sheet(target),
                "openInNewTab": False,
            }
        for check in step.buttons:
            button, key = obj(target, check.object, "button")
            result["buttons"].append(
                {"id": key, "label": button.button_label, "enabled": check.enabled}
            )
        for value_check in step.values:
            _, key = obj(target, value_check.object, "kpi")
            result["values"].append(
                {
                    "id": key,
                    "text": value_check.text,
                    **({"changed": True} if value_check.changed else {}),
                }
            )
        for text_check in step.texts:
            if text_check.object not in spec.sheets[target].objects:
                raise ValidationError("UI text assertion references an undefined object.")
            result["texts"].append(
                {
                    "id": object_id(target, text_check.object),
                    "text": text_check.text,
                }
            )
        if step.table_headers:
            result["tableHeaders"] = []
            for header in step.table_headers:
                _, key = obj(target, header.object, TABLE_OBJECT_TYPES)
                result["tableHeaders"].append(
                    {"id": key, "text": header.text, "visible": header.visible}
                )
        if step.table_rows:
            result["tableRows"] = []
            for table_row in step.table_rows:
                _, key = obj(target, table_row.object, TABLE_OBJECT_TYPES)
                result["tableRows"].append(
                    {
                        "id": key,
                        "cells": table_row.cells,
                        "visible": table_row.visible,
                        **(
                            {"beforeCells": table_row.before_cells}
                            if table_row.before_cells is not None
                            else {}
                        ),
                    }
                )
        for color_check in step.colors:
            is_button = color_check.part == "button_background"
            item, key = obj(target, color_check.object, "button" if is_button else "kpi")
            if color_check.part == "kpi_title" and not (
                item.title_expression or (item.title or "").strip()
            ):
                raise ValidationError("KPI title color acceptance requires a visible KPI title.")
            result["colors"].append(
                {
                    "id": key,
                    "part": color_check.part,
                    "color": color_check.color.upper(),
                    "label": item.button_label if is_button else None,
                }
            )
        return result

    # Validate the declared sequence, including the cleanup entry sheet.
    start = sheet(suite.start_sheet)
    sequences = []
    for steps in (suite.steps, suite.cleanup):
        current = start
        compiled = []
        for step in steps:
            item = compile_step(step)
            if item["sheet"] != current:
                raise ValidationError("UI step source sheet differs from the previous checkpoint.")
            current = item["expectSheet"]
            compiled.append(item)
        sequences.append(compiled)
    return {
        "schemaVersion": 1,
        "baseUrl": base_url,
        "appId": app_id,
        "logicalApp": spec.app,
        "specHash": _hash(spec.model_dump()),
        "suiteHash": _hash(suite.model_dump()),
        "startSheet": start,
        "steps": sequences[0],
        "cleanup": sequences[1],
        "sheetObjects": {
            effective_sheet_id(spec.app, key, sheet): [
                effective_object_id(spec.app, key, sheet, obj_key, obj)
                for obj_key, obj in sheet.resolved_objects()
            ]
            for key, sheet in spec.sheets.items()
        },
    }
