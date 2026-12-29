"""Fake-Engine tests; no authentication, Qlik hosts, hypercube reads or estate."""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from qlix.app_adopt import compare
from qlix.dsl.planner import (
    _list_member_identity,
    _merge_target,
    _same_property_value,
    matches_reviewed_write,
    ownership_baseline,
    plan_frontend,
)
from qlix.dsl.runtime import (
    ApplyError,
    PreflightError,
    apply_frontend,
    capture_live,
    inspection_documents,
)
from qlix.dsl.spec import parse_spec

APP = "00000000-0000-0000-0000-000000000001"


@pytest.fixture
def inputs():
    spec = parse_spec(
        {
            "version": 1,
            "app": "sample",
            "dimensions": {},
            "measures": {
                "count": {"expression": "Sum(Count)", "label": "Nombre", "format": "integer"}
            },
            "sheets": {
                "overview": {
                    "title": "Vue",
                    "grid": [24, 12],
                    "objects": {
                        "count": {"type": "kpi", "measure": "count", "position": [0, 0, 6, 3]}
                    },
                }
            },
        }
    )
    snapshot = {
        "appId": APP,
        "sheets": [],
        "libraryObjects": [],
        "modelFields": ["Count", "FixtureCategory", "FixtureYear"],
    }
    library = {"appId": APP, "masterLibraryComplete": True, "masters": {}}
    plan = plan_frontend(spec, snapshot, app_id=APP, library_snapshot=library)
    return spec, snapshot, library, plan


class FakeHandle:
    def __init__(self, doc, key):
        self.doc, self.id = doc, key

    async def resolved_id(self):
        return self.id

    async def get_properties(self):
        return copy.deepcopy(self.doc.props[self.id])

    async def get_child_infos(self):
        return [
            copy.deepcopy(self.doc.props[key]["qInfo"])
            for key, parent in sorted(self.doc.parents.items())
            if parent == self.id
        ]

    async def get_layout(self):
        return {
            "qInfo": copy.deepcopy(self.doc.props[self.id]["qInfo"]),
            "qHyperCube": {
                "qError": {"qErrorCode": self.doc.layout_error},
                "qDataPages": [{"qMatrix": [[{"qText": "NEVER_JOURNAL_THIS"}]]}],
            },
        }

    async def set_properties(self, properties):
        self.doc.before_write(self.id)
        if self.doc.fail_write:
            raise RuntimeError("Simulated mutation failure")
        self.doc.props[self.id] = self.doc.normalized(properties)
        if self.doc.drop_value:
            self.doc.props[self.id]["title"] = "wrong"

    async def create_child(self, properties, parent_properties=None):
        key = self.doc.create(properties)
        self.doc.parents[key] = self.id
        if parent_properties is not None:
            self.doc.props[self.id] = self.doc.normalized(parent_properties)
        self.doc.child_parent_updates.append(parent_properties)
        if self.doc.remove_child_after_next_capture == "on-create":
            self.doc.remove_child_after_next_capture = ("delayed", key)
        return key


class FakeFieldList:
    def __init__(self, fields):
        self.fields = fields

    async def get_layout(self):
        return {"qFieldList": {"qItems": [{"qName": field} for field in self.fields]}}


class FakeDocument:
    app_id = APP

    def __init__(self):
        self.props = {}
        self.parents = {}
        self.records = []
        self.calls = []
        self.saves = 0
        self.layout_error = 0
        self.fail_write = False
        self.fail_save = False
        self.drop_value = False
        self.substitute = False
        self.change_after_save = False
        self.destroyed = []
        self.fail_destroy = False
        self.normalize = True
        self.drift_on_next_inventory_after_sheet = False
        self.child_parent_updates = []
        self.remove_child_after_next_capture = None
        self.model_fields = ["Count", "FixtureCategory", "FixtureYear"]

    def checkpoint(self, record):
        self.records.append(copy.deepcopy(record))

    def before_write(self, key):
        assert self.records and self.records[-1]["status"] == "mutating"
        attempt = self.records[-1]["attempts"][-1]
        assert attempt["status"] == "attempted"
        if attempt["action"] == "retire":
            assert attempt["targets"] and attempt["targets"][-1] == key
        else:
            assert attempt["id"] == key
        self.calls.append(key)

    def normalized(self, properties):
        value = copy.deepcopy(properties)
        if self.normalize:
            for item in value.get("qHyperCubeDef", {}).get("qMeasures", []):
                item["engineDefault"] = {"auto": True}
        return value

    def create(self, properties):
        key = properties["qInfo"]["qId"]
        self.before_write(key)
        if self.fail_write:
            raise RuntimeError("Simulated creation failure")
        if self.substitute:
            key += "-unexpected"
        value = self.normalized(properties)
        value["qInfo"]["qId"] = key
        self.props[key] = value
        return key

    async def list_objects(self):
        if (
            isinstance(self.remove_child_after_next_capture, tuple)
            and self.remove_child_after_next_capture[0] == "delayed"
        ):
            self.remove_child_after_next_capture = self.remove_child_after_next_capture[1]
        elif self.remove_child_after_next_capture not in (None, "on-create"):
            key = self.remove_child_after_next_capture
            self.remove_child_after_next_capture = None
            self.props.pop(key, None)
            self.parents.pop(key, None)
        if self.drift_on_next_inventory_after_sheet == "ready":
            self.props["concurrent"] = {"qInfo": {"qId": "concurrent", "qType": "story"}}
            self.drift_on_next_inventory_after_sheet = False
        result = [
            {"qInfo": copy.deepcopy(props["qInfo"])}
            for key, props in sorted(self.props.items())
            if props["qInfo"]["qType"] not in {"dimension", "measure"}
        ]
        if self.drift_on_next_inventory_after_sheet is True and any(
            item["qInfo"]["qType"] == "sheet" for item in result
        ):
            self.drift_on_next_inventory_after_sheet = "ready"
        return result

    async def list_master_ids(self):
        return {
            kind: sorted(
                key for key, props in self.props.items() if props["qInfo"]["qType"] == kind
            )
            for kind in ("dimension", "measure", "masterobject")
        }

    async def get_object(self, key):
        return FakeHandle(self, key)

    async def get_measure(self, key):
        return FakeHandle(self, key)

    async def get_dimension(self, key):
        return FakeHandle(self, key)

    async def create_session_object(self, properties):
        assert properties["qInfo"]["qType"] == "QlikCtlFieldInventory"
        assert getattr(self, "field_object", None) is None
        self.field_object = FakeFieldList(self.model_fields)
        return self.field_object

    async def destroy_session_object(self, handle):
        assert handle is self.field_object
        self.field_object = None

    async def create_object(self, properties):
        return FakeHandle(self, self.create(properties))

    async def create_library_dimension(self, properties):
        return self.create(properties)

    async def create_library_measure(self, properties):
        return self.create(properties)

    async def destroy_object(self, object_id):
        self.before_write(object_id)
        if self.fail_destroy:
            raise RuntimeError("Simulated retirement failure")
        self.destroyed.append(object_id)
        pending = [object_id]
        while pending:
            current = pending.pop()
            if current not in self.props:
                continue
            pending.extend(key for key, parent in list(self.parents.items()) if parent == current)
            self.props.pop(current, None)
            self.parents.pop(current, None)
        return {}

    async def do_save(self):
        assert self.records[-1]["status"] == "pending-save"
        assert self.records[-1]["saveAttempted"] is True
        self.saves += 1
        if self.fail_save:
            raise RuntimeError("Simulated save failure")
        if self.change_after_save:
            self.props[next(iter(self.props))]["manual-change"] = True


def run_apply(doc, inputs, *, baseline=None, checkpoint=None, reviewed=None, confirm=None, **hooks):
    spec, snapshot, library, plan = inputs
    return asyncio.run(
        apply_frontend(
            doc,
            spec,
            snapshot,
            app_id=APP,
            reviewed_plan=reviewed or plan,
            confirm_plan=confirm or plan["planHash"],
            checkpoint=checkpoint or doc.checkpoint,
            baseline=baseline,
            library_snapshot=library,
            **hooks,
        )
    )


def saved_inputs(doc, spec, baseline):
    snapshot = {
        "appId": APP,
        "sheets": [],
        "libraryObjects": [],
        "modelFields": list(doc.model_fields),
    }
    masters = {}
    for key, props in doc.props.items():
        kind = props["qInfo"]["qType"]
        if kind in {"measure", "dimension"}:
            item = {"id": key, "type": kind, "properties": copy.deepcopy(props)}
            snapshot["libraryObjects"].append(item)
            masters[key] = {"type": kind, "properties": copy.deepcopy(props)}
        elif kind == "sheet":
            snapshot["sheets"].append(
                {
                    "id": key,
                    "properties": copy.deepcopy(props),
                    "visualizations": [
                        {
                            "id": child,
                            "type": doc.props[child]["qInfo"]["qType"],
                            "properties": copy.deepcopy(doc.props[child]),
                        }
                        for child in sorted(doc.parents)
                        if doc.parents[child] == key
                    ],
                }
            )
    library = {"appId": APP, "masterLibraryComplete": True, "masters": masters}
    plan = plan_frontend(spec, snapshot, app_id=APP, library_snapshot=library, baseline=baseline)
    return spec, snapshot, library, plan


def test_apply_touches_only_bounded_objects_per_entity():
    objects = {
        f"kpi{i}": {"type": "kpi", "measure": "count", "position": [0, i, 4, 1]} for i in range(10)
    }
    spec = parse_spec(
        {
            "version": 1,
            "app": "sample",
            "dimensions": {},
            "measures": {
                "count": {"expression": "Sum(Count)", "label": "Nombre", "format": "integer"}
            },
            "sheets": {"overview": {"title": "Vue", "grid": [24, 50], "objects": objects}},
        }
    )
    doc = FakeDocument()
    reads = 0
    read_object = doc.get_object

    async def counting_get_object(key):
        nonlocal reads
        reads += 1
        return await read_object(key)

    doc.get_object = counting_get_object
    snapshot = {
        "appId": APP,
        "sheets": [],
        "libraryObjects": [],
        "modelFields": list(doc.model_fields),
    }
    library = {"appId": APP, "masterLibraryComplete": True, "masters": {}}
    plan = plan_frontend(spec, snapshot, app_id=APP, library_snapshot=library)
    assert run_apply(doc, (spec, snapshot, library, plan))["status"] == "verified"
    # Full-state capture per entity was quadratic (about 230 get_object reads for 10 entities);
    # incremental verification stays linear here.
    assert reads < 160


def test_creates_in_dependency_order_and_records_verified_baseline(inputs):
    doc = FakeDocument()
    result = run_apply(doc, inputs)
    assert doc.calls == [
        "sample__meas__count",
        "sample__sheet__overview",
        "sample__sheet__overview__obj__count",
    ]
    assert doc.saves == 1 and result["saved"] is True and result["status"] == "verified"
    assert result["backup"]["objects"] == {} and result["backup"]["masters"] == {}
    assert all(item["status"] == "verified" for item in result["attempts"])
    assert "observedProperties" in result["baseline"]
    assert "NEVER_JOURNAL_THIS" not in json.dumps(result)
    assert doc.props["sample__sheet__overview"]["cells"][0]["name"] in doc.props
    assert len(doc.child_parent_updates) == 1
    assert doc.child_parent_updates[0]["cells"][0]["name"] == (
        "sample__sheet__overview__obj__count"
    )


def test_browser_numeric_representation_preserves_title_only_review(inputs):
    doc = FakeDocument()
    baseline = run_apply(doc, inputs)["baseline"]
    sheet_id = "sample__sheet__overview"
    bounds = doc.props[sheet_id]["cells"][0]["bounds"]
    assert type(bounds["x"]) is float
    # JavaScript JSON.stringify emits integral numbers without a fractional part.
    for key, value in bounds.items():
        if isinstance(value, float) and value.is_integer():
            bounds[key] = int(value)
    unchanged = saved_inputs(doc, inputs[0], baseline)[3]
    assert unchanged["summary"] == {"create": 0, "update": 0, "retire": 0, "noop": 3, "conflict": 0}

    edited = inputs[0].model_dump()
    edited["sheets"]["overview"]["title"] = "Reviewed title"
    changed = saved_inputs(doc, parse_spec(edited), baseline)
    update = next(row for row in changed[3]["entities"] if row["id"] == sheet_id)
    assert update["action"] == "update"
    assert [change["path"] for change in update["changes"]] == ["/qMetaDef/title"]
    assert type(update["properties"]["cells"][0]["bounds"]["x"]) is int
    assert run_apply(doc, changed, baseline=baseline)["saved"] is True


@given(st.integers(min_value=-(2**53), max_value=2**53))
@example(2**53)
@example(0)
def test_exact_browser_number_comparison_keeps_array_and_type_boundaries(value):
    expected = [{"bounds": [float(value), None]}]
    assert _same_property_value(expected, [{"bounds": [value, None]}])
    assert not _same_property_value(expected, [{"bounds": [value + 1, None]}])
    assert not _same_property_value(expected, [{"bounds": [None, value]}])
    assert not _same_property_value(expected, [{"bounds": [str(value), None]}])
    assert not _same_property_value(expected, [{"bounds": [value, None], "extra": True}])


@pytest.mark.parametrize("drift", [True, False, "0", 0.000001, None])
def test_browser_numeric_comparison_does_not_hide_cell_drift(inputs, drift):
    doc = FakeDocument()
    baseline = run_apply(doc, inputs)["baseline"]
    sheet_id = "sample__sheet__overview"
    doc.props[sheet_id]["cells"][0]["bounds"]["x"] = drift
    plan = saved_inputs(doc, inputs[0], baseline)[3]
    sheet = next(row for row in plan["entities"] if row["id"] == sheet_id)
    assert plan["status"] == "conflicts"
    assert sheet["action"] == "conflict"
    assert [entry["path"] for entry in sheet["drift"]] == ["/cells"]


def test_saved_normalization_is_idempotent_and_noop_does_not_save(inputs):
    doc = FakeDocument()
    result = run_apply(doc, inputs)
    baseline = result["baseline"]
    second = saved_inputs(doc, inputs[0], baseline)
    assert second[3]["summary"]["noop"] == 3
    assert second[3]["status"] == "reviewable"
    old_calls = list(doc.calls)
    second_result = run_apply(doc, second, baseline=baseline)
    assert doc.calls == old_calls and doc.saves == 1
    assert second_result["saved"] is False


def test_target_check_follows_update_handle_lookup_and_save_hook_runs_only_for_save(inputs):
    doc = FakeDocument()
    baseline = run_apply(doc, inputs)["baseline"]
    spec = parse_spec(inputs[0].model_dump())
    spec.sheets["overview"].title = "Reviewed sheet title"
    changed = saved_inputs(doc, spec, baseline)
    assert changed[3]["summary"]["update"] == 1
    events = []
    lookup, before_write, do_save = doc.get_object, doc.before_write, doc.do_save

    async def get_object(key):
        events.append("lookup")
        return await lookup(key)

    def send_update(key):
        events.append("update")
        before_write(key)

    async def save():
        events.append("save")
        await do_save()

    async def verify():
        events.append("check")

    async def before_save():
        events.append("save hook")

    doc.get_object, doc.before_write, doc.do_save = get_object, send_update, save
    hooks = {"verify_target": verify, "before_save": before_save}
    result = run_apply(doc, changed, baseline=baseline, **hooks)
    assert (
        result["saved"]
        and events.count("update") == events.count("save hook") == events.count("save") == 1
    )
    i, j = events.index("update"), events.index("save")
    assert events[i - 2 : i] == ["lookup", "check"]
    assert events[j - 2 : j] == ["save hook", "check"]
    events.clear()
    replay = run_apply(
        doc, saved_inputs(doc, spec, result["baseline"]), baseline=result["baseline"], **hooks
    )
    assert not replay["saved"] and events.count("check") == 1
    assert not {"save hook", "save", "update"}.intersection(events)


def test_intended_update_preserves_unmanaged_properties(inputs):
    doc = FakeDocument()
    baseline = run_apply(doc, inputs)["baseline"]
    doc.props["sample__meas__count"]["unmanaged-color"] = "blue"
    spec = parse_spec(inputs[0].model_dump())
    spec.measures["count"].expression = "Sum(NewCount)"
    changed = saved_inputs(doc, spec, baseline)
    result = run_apply(doc, changed, baseline=baseline)
    assert result["saved"] is True
    assert doc.props["sample__meas__count"]["unmanaged-color"] == "blue"
    assert doc.props["sample__meas__count"]["qMeasure"]["qDef"] == "Sum(NewCount)"


@pytest.mark.parametrize("which", ["hash", "plan", "app"])
def test_confirmation_and_bound_app_fail_before_any_write(inputs, which):
    doc = FakeDocument()
    reviewed = copy.deepcopy(inputs[3])
    kwargs = {}
    if which == "hash":
        kwargs["confirm"] = "wrong"
    elif which == "plan":
        reviewed["entities"][0]["properties"]["qMeasure"]["qDef"] = "tampered"
        kwargs["reviewed"] = reviewed
    else:
        doc.app_id = "other-app"
    with pytest.raises(ApplyError):
        run_apply(doc, inputs, **kwargs)
    assert not doc.calls and not doc.records


def test_hidden_global_collision_fails_before_backup(inputs):
    doc = FakeDocument()
    doc.props["sample__meas__count"] = {"qInfo": {"qId": "sample__meas__count", "qType": "story"}}
    with pytest.raises(ApplyError, match="already exists"):
        run_apply(doc, inputs)
    assert not doc.calls and not doc.records


def test_unmanaged_dangling_reference_cannot_be_bound_by_master_create(inputs):
    doc = FakeDocument()
    doc.props["story"] = {
        "qInfo": {"qId": "story", "qType": "story"},
        "custom": {"qLibraryId": "sample__meas__count"},
    }
    with pytest.raises(ApplyError, match="unmanaged reference"):
        run_apply(doc, inputs)
    assert not doc.calls


def test_live_drift_in_unmanaged_property_of_managed_entity_blocks_apply(inputs):
    doc = FakeDocument()
    baseline = run_apply(doc, inputs)["baseline"]
    reviewed = saved_inputs(doc, inputs[0], baseline)
    doc.props["sample__meas__count"]["unmanaged"] = "new-live-edit"
    before = len(doc.calls)
    with pytest.raises(ApplyError, match="drifted"):
        run_apply(doc, reviewed, baseline=baseline)
    assert len(doc.calls) == before


def test_preflight_error_keeps_public_reason_and_local_detail(inputs):
    doc = FakeDocument()
    baseline = run_apply(doc, inputs)["baseline"]
    reviewed = saved_inputs(doc, inputs[0], baseline)
    doc.model_fields = ["DifferentField"]
    with pytest.raises(PreflightError) as caught:
        run_apply(doc, reviewed, baseline=baseline)
    assert "No persistent write attempted." in caught.value.public_reason
    assert "field inventory differs" not in caught.value.public_reason
    assert str(caught.value).startswith(caught.value.public_reason)
    assert "field inventory differs" in str(caught.value)


@pytest.mark.parametrize("wrong_mirror", [None, "dimension", "measure"])
def test_apply_checks_live_reference_even_without_reviewed_library(wrong_mirror):
    from test_dsl_adoption import MEAS_ID, _live_library, _spec

    doc = FakeDocument()
    fields = ("Country",) if wrong_mirror == "dimension" else ("Region",)
    masters = _live_library(fields)["masters"]
    if wrong_mirror == "measure":
        masters[MEAS_ID]["properties"]["qMeasure"]["qDef"] = "Count(Amount)"
    doc.props = {key: copy.deepcopy(item["properties"]) for key, item in masters.items()}
    doc.model_fields = ["Amount", "Country", "Region"]
    spec = parse_spec(_spec())
    snapshot, _ = inspection_documents(asyncio.run(capture_live(doc)), APP)
    reviewed = plan_frontend(spec, snapshot, app_id=APP)
    assert reviewed["status"] == "reviewable"  # Partial evidence is allowed for preview.
    inputs = (spec, snapshot, None, reviewed)
    if wrong_mirror is None:
        assert run_apply(doc, inputs)["saved"]
        assert all(doc.props[key] == item["properties"] for key, item in masters.items())
    else:
        with pytest.raises(PreflightError, match="No persistent write attempted"):
            run_apply(doc, inputs)
        assert not doc.records and not doc.calls and doc.saves == 0


def test_field_inventory_drift_during_first_write_is_not_accepted(inputs, monkeypatch):
    doc = FakeDocument()
    create = doc.create_library_measure

    async def create_while_fields_change(props):
        key = await create(props)
        doc.model_fields.remove("Count")
        return key

    monkeypatch.setattr(doc, "create_library_measure", create_while_fields_change)
    with pytest.raises(ApplyError, match="field inventory"):
        run_apply(doc, inputs)
    assert len(doc.calls) == 1 and doc.saves == 0
    assert doc.records[-1]["status"] == "failed"
    assert doc.records[-1]["attempts"][-1]["status"] == "attempted"


def test_live_field_inventory_drift_blocks_apply_before_mutation(inputs):
    doc = FakeDocument()
    baseline = run_apply(doc, inputs)["baseline"]
    reviewed = saved_inputs(doc, inputs[0], baseline)
    doc.model_fields = ["DifferentField"]
    before = len(doc.calls)
    with pytest.raises(ApplyError, match="field inventory differs"):
        run_apply(doc, reviewed, baseline=baseline)
    assert len(doc.calls) == before and doc.saves == 1


def test_hidden_children_and_wrong_parent_are_detected(inputs):
    doc = FakeDocument()
    baseline = run_apply(doc, inputs)["baseline"]
    reviewed = saved_inputs(doc, inputs[0], baseline)
    doc.props["hidden"] = {"qInfo": {"qId": "hidden", "qType": "text"}}
    doc.parents["hidden"] = "sample__sheet__overview"
    with pytest.raises(ApplyError, match="hidden/non-cell"):
        run_apply(doc, reviewed, baseline=baseline)
    del doc.props["hidden"], doc.parents["hidden"]
    doc.parents["sample__sheet__overview__obj__count"] = "other"
    with pytest.raises(ApplyError, match="hidden/non-cell|parent"):
        run_apply(doc, reviewed, baseline=baseline)


def test_failed_backup_prevents_mutations(inputs):
    doc = FakeDocument()

    def fail(record):
        raise OSError("disk unavailable")

    with pytest.raises(OSError):
        run_apply(doc, inputs, checkpoint=fail)
    assert not doc.calls


@pytest.mark.parametrize("phase", ["prepared", "mutating", "pending-save"])
def test_drift_during_checkpoint_is_not_silently_overwritten(inputs, phase):
    doc = FakeDocument()

    def checkpoint(record):
        doc.checkpoint(record)
        if record["status"] == phase:
            doc.props["concurrent"] = {"qInfo": {"qId": "concurrent", "qType": "story"}}

    with pytest.raises(ApplyError, match="changed"):
        run_apply(doc, inputs, checkpoint=checkpoint)
    assert doc.saves == 0
    if phase != "pending-save":
        assert not doc.calls
    if phase == "mutating":
        assert doc.records[-1]["status"] == "failed"
        assert "/objects/concurrent" in doc.records[-1]["errorMessage"]
        assert "new-live-edit" not in doc.records[-1]["errorMessage"]


def test_inventory_drift_after_sheet_creation_is_path_journaled(inputs):
    doc = FakeDocument()
    doc.drift_on_next_inventory_after_sheet = True

    with pytest.raises(ApplyError, match="changed between reviewed mutations"):
        run_apply(doc, inputs)

    record = doc.records[-1]
    assert record["status"] == "failed"
    assert record["attempts"][-1]["kind"] == "sheet"
    assert record["attempts"][-1]["status"] == "verified"
    assert "/objects/concurrent" in record["errorMessage"]
    assert "expected missing, actual dict[1 keys]" in record["errorMessage"]
    assert "qInfo" not in record["errorMessage"]
    assert doc.saves == 0


def test_disappearing_child_is_shape_journaled_and_stops_before_save(inputs):
    doc = FakeDocument()
    doc.remove_child_after_next_capture = "on-create"
    data = inputs[0].model_dump()
    data["sheets"]["overview"]["objects"]["second"] = {
        "type": "kpi",
        "measure": "count",
        "position": [6, 0, 6, 3],
    }
    spec = parse_spec(data)
    plan = plan_frontend(spec, inputs[1], app_id=APP, library_snapshot=inputs[2])
    two_child_inputs = (spec, inputs[1], inputs[2], plan)

    with pytest.raises(ApplyError, match="changed between reviewed mutations"):
        run_apply(doc, two_child_inputs)

    record = doc.records[-1]
    assert record["status"] == "failed"
    assert record["attempts"][-1]["kind"] == "object"
    assert record["attempts"][-1]["status"] == "verified"
    assert "expected dict[" in record["errorMessage"]
    assert "actual missing" in record["errorMessage"]
    assert "qDef" not in record["errorMessage"]
    assert doc.saves == 0


@pytest.mark.parametrize("failure", ["mutation", "layout", "save", "post-save", "substituted-id"])
def test_partial_failure_is_journaled_without_automatic_rollback(inputs, failure):
    doc = FakeDocument()
    if failure == "mutation":
        doc.fail_write = True
    elif failure == "layout":
        doc.layout_error = 99
    elif failure == "save":
        doc.fail_save = True
    elif failure == "post-save":
        doc.change_after_save = True
    else:
        doc.substitute = True
    with pytest.raises((ApplyError, RuntimeError)):
        run_apply(doc, inputs)
    record = doc.records[-1]
    assert record["status"] == "failed" and "rollback" in record["recovery"]
    assert "baseline" not in record
    assert record["saved"] is (failure == "post-save")
    if failure == "mutation":
        assert record["attempts"][0]["status"] == "attempted"
    assert record["saveAttempted"] is (failure in {"save", "post-save"})
    outcome = {"save": "Save outcome unknown.", "post-save": "Save acknowledged."}
    assert record["recovery"].startswith(
        outcome.get(failure, "No save was sent; object changes may remain.")
    )
    if failure == "substituted-id":
        assert record["attempts"][0]["actualId"].endswith("-unexpected")
    if failure in {"mutation", "layout", "substituted-id"}:
        assert doc.saves == 0


def test_recovery_journal_failure_after_mutation_does_not_claim_success(inputs):
    doc = FakeDocument()

    def checkpoint(record):
        doc.checkpoint(record)
        if any(item["status"] == "verified" for item in record["attempts"]):
            raise OSError("disk full")

    with pytest.raises(ApplyError, match="journal"):
        run_apply(doc, inputs, checkpoint=checkpoint)
    assert doc.props and doc.saves == 0


def test_corrupt_graph_cycles_are_refused():
    doc = FakeDocument()
    doc.props = {key: {"qInfo": {"qId": key, "qType": "text"}} for key in ("a", "b")}
    doc.parents = {"a": "b", "b": "a"}
    with pytest.raises(ApplyError, match="Cycle"):
        asyncio.run(capture_live(doc))


def test_observed_baseline_cannot_widen_dictionary_ownership(inputs):
    doc = FakeDocument()
    baseline = run_apply(doc, inputs)["baseline"]
    baseline["observedProperties"]["sample__meas__count"]["manual-ownership"] = True
    with pytest.raises(Exception, match="widens dictionary ownership"):
        saved_inputs(doc, inputs[0], baseline)


def test_array_merge_preserves_defaults_by_member_identity():
    previous = [
        {"qLibraryId": "dimension-a", "qDef": {"qFieldDefs": ["A"]}},
        {"qLibraryId": "dimension-b", "qDef": {"qFieldDefs": ["B"]}},
    ]
    current = copy.deepcopy(previous)
    for item in current:
        item["engineDefault"] = {"auto": True}
    desired = copy.deepcopy(previous)
    desired[0]["show"] = False

    merged, conflicts = _merge_target(desired, current, previous)
    assert conflicts == []
    assert merged[0]["engineDefault"] == {"auto": True}
    assert merged[0]["show"] is False

    conflicting_current = copy.deepcopy(current)
    conflicting_current[0]["show"] = True
    conflicting_desired = copy.deepcopy(desired)
    conflicting_desired[0]["show"] = False
    _, conflicts = _merge_target(
        conflicting_desired,
        conflicting_current,
        previous,
        previous_observed=conflicting_current,
    )
    assert conflicts and conflicts[0]["path"].endswith("/show")

    previously_owned = copy.deepcopy(previous)
    previously_owned[0]["show"] = True
    current_with_owned = copy.deepcopy(previously_owned)
    current_with_owned[0]["engineDefault"] = {"auto": True}
    reduced = copy.deepcopy(previous)
    merged, conflicts = _merge_target(
        reduced,
        current_with_owned,
        previously_owned,
        previous_observed=current_with_owned,
    )
    assert conflicts == []
    assert "show" not in merged[0]
    assert merged[0]["engineDefault"] == {"auto": True}

    drifted_current = copy.deepcopy(current_with_owned)
    drifted_current[0]["show"] = False
    merged, conflicts = _merge_target(
        reduced,
        drifted_current,
        previously_owned,
        previous_observed=current_with_owned,
    )
    assert conflicts and conflicts[0]["path"].endswith("/show")
    assert merged[0]["show"] is False

    reordered, conflicts = _merge_target(list(reversed(desired)), current, previous)
    assert conflicts == []
    assert [item["qLibraryId"] for item in reordered] == ["dimension-b", "dimension-a"]
    assert all(item["engineDefault"] == {"auto": True} for item in reordered)
    assert reordered[1]["show"] is False


@pytest.mark.parametrize(
    ("edit", "kept"),
    [
        (lambda d, m, o: m["sales"].update(expression="Sum(Sales) * 2"), [True, True]),
        (
            lambda d, m, o: (
                m.update(avg=m["sales"] | {"expression": "Avg(Sales)", "label": "Avg"}),
                o.update(measures=["sales", "cost", "avg"]),
            ),
            [True, True, False],
        ),
        (
            lambda d, m, o: (
                m.update(avg=m["sales"] | {"expression": "Avg(Sales)", "label": "Avg"}),
                o.update(measures=["avg", "sales", "cost"]),
            ),
            [False, True, True],
        ),
        (lambda d, m, o: o.update(measures=["cost", "sales"]), [True, True]),
        (lambda d, m, o: o.update(measures=["cost"]), [True]),
    ],
    ids=["formula", "add", "insert-first", "reorder", "remove"],
)
def test_editing_adopted_columns_keeps_settings_adoption_did_not_declare(inline_table, edit, kept):
    doc, spec, snapshot, library = inline_table
    data = spec.model_dump(mode="json")
    data["measures"]["cost"] = data["measures"]["sales"] | {
        "expression": "Sum(Cost)",
        "label": "Cost",
    }
    table = data["sheets"]["main"]["objects"]["sales_table"]
    del table["measure"]
    table["measures"] = ["sales", "cost"]
    doc.model_fields = snapshot["modelFields"] = ["Cost", "Region", "Sales"]
    doc.normalize = False
    spec = parse_spec(data)
    plan = plan_frontend(spec, snapshot, app_id=APP, library_snapshot=library)
    run_apply(doc, (spec, snapshot, library, plan))
    table_id = next(key for key, value in doc.props.items() if "qHyperCubeDef" in value)
    for index, measure in enumerate(doc.props[table_id]["qHyperCubeDef"]["qMeasures"]):
        measure["qDef"]["quarantine"] = {"column": index}

    live = asyncio.run(capture_live(doc))
    rows, matched = compare(spec, live, APP)
    assert {row["status"] for row in rows} == {"matches"}
    baseline = ownership_baseline(spec, APP, matched, strict_arrays=True)
    snapshot, library = inspection_documents(live, APP)
    edit(data["dimensions"], data["measures"], table)
    edited = parse_spec(data)
    plan = plan_frontend(edited, snapshot, app_id=APP, library_snapshot=library, baseline=baseline)
    assert plan["summary"]["conflict"] == 0
    result = run_apply(doc, (edited, snapshot, library, plan), baseline=baseline)

    measures = doc.props[table_id]["qHyperCubeDef"]["qMeasures"]
    assert len({item["qDef"]["cId"] for item in measures}) == len(measures)
    assert ["quarantine" in item["qDef"] for item in measures] == kept
    for item in measures:
        if "quarantine" in item["qDef"]:
            original = 1 if item["qDef"]["qDef"] == "Sum(Cost)" else 0
            assert item["qDef"]["quarantine"] == {"column": original}
    snapshot, library = inspection_documents(asyncio.run(capture_live(doc)), APP)
    replay = plan_frontend(
        edited, snapshot, app_id=APP, library_snapshot=library, baseline=result["baseline"]
    )
    assert replay["summary"]["noop"] == len(replay["entities"])


@given(
    old=st.lists(st.sampled_from("abcdef"), unique=True, max_size=6),
    new=st.lists(st.sampled_from("abcdefgh"), unique=True, max_size=8),
    kind=st.sampled_from(["library", "dimension", "measure"]),
)
def test_column_edits_keep_each_columns_own_settings(old, new, kind):
    def member(name, index):
        # Position-derived client IDs, as the compiler emits them.
        definition = {"cId": f"c{index}", "label": name}
        if kind == "library":
            return {"qLibraryId": name, "qDef": definition}
        source = {"qFieldDefs": [name]} if kind == "dimension" else {"qDef": name}
        return {"qDef": definition | source}

    previous = [member(name, index) for index, name in enumerate(old)]
    current = [item | {"undeclared": name} for item, name in zip(previous, old, strict=True)]
    desired = [member(name, index) for index, name in enumerate(new)]
    inputs = copy.deepcopy((desired, current, previous))

    merged, conflicts = _merge_target(desired, current, previous, previous_observed=current)

    assert conflicts == []
    assert (desired, current, previous) == inputs
    assert [item["qDef"]["label"] for item in merged] == new
    assert len({item["qDef"]["cId"] for item in merged}) == len(new)
    for index, (name, item) in enumerate(zip(new, merged, strict=True)):
        if name in old:
            assert item["undeclared"] == name
        elif kind == "measure" and len(old) == len(new) and old[index] not in new:
            assert item["undeclared"] == old[index]  # an edited formula in the same slot
        else:
            assert "undeclared" not in item
    again, conflicts = _merge_target(desired, merged, desired, previous_observed=merged)
    assert (again, conflicts) == (merged, [])


def test_a_removed_setting_is_verified_when_columns_also_move():
    before = [{"qLibraryId": "a", "show": True}, {"qLibraryId": "b"}]
    for desired in (
        [{"qLibraryId": "b"}, {"qLibraryId": "a"}],
        [{"qLibraryId": "a"}],
        [{"qLibraryId": "new"}, {"qLibraryId": "a"}, {"qLibraryId": "b"}],
    ):
        assert matches_reviewed_write(desired, desired, before=before)
        retained = [
            item | ({"show": True} if item["qLibraryId"] == "a" else {}) for item in desired
        ]
        assert not matches_reviewed_write(desired, retained, before=before)
        # A default the Engine adds to a new or untouched column is still accepted.
        added = [item | ({"auto": 1} if item["qLibraryId"] != "a" else {}) for item in desired]
        assert matches_reviewed_write(desired, added, before=before)


def test_a_replaced_field_or_master_inherits_no_settings():
    for old, new in [
        ({"qLibraryId": "a"}, {"qLibraryId": "b"}),
        ({"qDef": {"qFieldDefs": ["A"]}}, {"qDef": {"qFieldDefs": ["B"]}}),
    ]:
        merged, conflicts = _merge_target([new], [old | {"qTotalLabel": "A total"}], [old])
        assert (merged, conflicts) == ([new], [])


def test_retiring_nested_array_member_setting_preserves_unowned_leaves():
    previous = [
        {
            "qLibraryId": "measure-a",
            "qDef": {
                "textAlign": {"auto": False, "align": "right"},
                "columnWidth": {"type": "pixels", "width": 160},
            },
        }
    ]
    observed = copy.deepcopy(previous)
    observed[0]["qDef"]["textAlign"]["engineDefault"] = "untouched"
    desired = [{"qLibraryId": "measure-a", "qDef": {}}]

    merged, conflicts = _merge_target(desired, observed, previous, previous_observed=observed)

    assert conflicts == []
    assert merged == [
        {"qLibraryId": "measure-a", "qDef": {"textAlign": {"engineDefault": "untouched"}}}
    ]


@pytest.mark.parametrize(
    "member",
    [
        {"qLibraryId": "dimension-a"},
        {"qInfo": {"qId": "child-a"}},
        {"actionType": "setVariable", "variable": "vYear"},
        {"qDef": {"qFieldDefs": ["Year"]}},
        {"qDef": {"qDef": "Sum(Amount)"}},
    ],
)
def test_array_merge_recognizes_supported_member_identities(member):
    assert _list_member_identity(member) is not None
    previous = [copy.deepcopy(member)]
    current = [copy.deepcopy(member) | {"engineDefault": {"auto": True}}]
    desired = [copy.deepcopy(member) | {"reviewed": True}]

    merged, conflicts = _merge_target(desired, current, previous, previous_observed=current)
    assert conflicts == []
    assert merged[0]["engineDefault"] == {"auto": True}
    assert merged[0]["reviewed"] is True


def test_unidentified_list_members_are_kept_until_the_list_itself_changes():
    cases = [
        [{"unknown": "a"}],
        [{"qLibraryId": "same"}, {"qLibraryId": "same"}],
    ]
    for previous in cases:
        current = [item | {"engineDefault": True} for item in previous]
        merged, conflicts = _merge_target(previous, current, previous, previous_observed=current)
        assert (merged, conflicts) == (current, [])

        desired = [item | {"edited": True} for item in previous]
        merged, conflicts = _merge_target(desired, current, previous, previous_observed=current)
        assert (merged, conflicts) == (desired, [])


def test_relabelling_a_column_keeps_its_undeclared_sort_tiebreaker(inline_table):
    doc, spec, snapshot, library = inline_table
    doc.normalize = False
    plan = plan_frontend(spec, snapshot, app_id=APP, library_snapshot=library)
    run_apply(doc, (spec, snapshot, library, plan))
    table = next(value for value in doc.props.values() if "qHyperCubeDef" in value)
    criterion = table["qHyperCubeDef"]["qDimensions"][0]["qDef"]["qSortCriterias"][0]
    assert "qSortByAscii" not in criterion
    criterion["qSortByAscii"] = -1

    live = asyncio.run(capture_live(doc))
    rows, matched = compare(spec, live, APP)
    assert {row["status"] for row in rows} == {"matches"}
    baseline = ownership_baseline(spec, APP, matched, strict_arrays=True)
    snapshot, library = inspection_documents(live, APP)
    data = spec.model_dump(mode="json")
    data["dimensions"]["region"]["label"] = "Area"
    edited = parse_spec(data)
    plan = plan_frontend(edited, snapshot, app_id=APP, library_snapshot=library, baseline=baseline)
    run_apply(doc, (edited, snapshot, library, plan), baseline=baseline)

    table = next(value for value in doc.props.values() if "qHyperCubeDef" in value)
    definition = table["qHyperCubeDef"]["qDimensions"][0]["qDef"]
    assert definition["qFieldLabels"] == ["Area"]
    assert definition["qSortCriterias"][0]["qSortByAscii"] == -1


@pytest.fixture
def inline_table():
    spec = parse_spec(
        {
            "version": 1,
            "app": "sample",
            "dimensions": {"region": {"field": "Region", "label": "Region", "inline": True}},
            "measures": {
                "sales": {
                    "expression": "Sum(Sales)",
                    "label": "Sales",
                    "format": "integer",
                    "inline": True,
                }
            },
            "sheets": {
                "main": {
                    "title": "Main",
                    "grid": [24, 12],
                    "objects": {
                        "sales_table": {
                            "type": "table",
                            "dimension": "region",
                            "measure": "sales",
                            "position": [0, 0, 24, 12],
                        }
                    },
                }
            },
        }
    )
    doc = FakeDocument()
    doc.model_fields = ["Region", "Sales"]
    snapshot = {
        "appId": APP,
        "sheets": [],
        "libraryObjects": [],
        "modelFields": list(doc.model_fields),
    }
    library = {"appId": APP, "masterLibraryComplete": True, "masters": {}}
    return doc, spec, snapshot, library


@pytest.mark.parametrize(
    ("show_others", "readback", "accepted"),
    [(True, "omitted", True), (True, True, False), (True, None, False), (False, "omitted", False)],
)
def test_top_n_suppression_readback(inline_table, monkeypatch, show_others, readback, accepted):
    doc, spec, snapshot, library = inline_table
    data = spec.model_dump(mode="json")
    data["sheets"]["main"]["objects"]["sales_table"].update(
        type="straight_table", top_n=2, show_others=show_others, sort_by="sales"
    )
    spec = parse_spec(data)
    normalize = doc.normalized

    def engine_readback(properties):
        result = normalize(properties)
        if properties["qInfo"]["qType"] == "sn-table":
            spec = result["qHyperCubeDef"]["qDimensions"][0]["qOtherTotalSpec"]
            assert spec["qSuppressOther"] is (not show_others)
            if readback == "omitted":
                del spec["qSuppressOther"]
            else:
                spec["qSuppressOther"] = readback
        return result

    monkeypatch.setattr(doc, "normalized", engine_readback)
    initial = (
        spec,
        snapshot,
        library,
        plan_frontend(spec, snapshot, app_id=APP, library_snapshot=library),
    )
    if not accepted:
        with pytest.raises(ApplyError, match="did not retain intended properties"):
            run_apply(doc, initial)
        assert doc.saves == 0
        return

    applied = run_apply(doc, initial)
    baseline = applied["baseline"]
    props = baseline["observedProperties"]["sample__sheet__main__obj__sales_table"]
    assert "qSuppressOther" not in props["qHyperCubeDef"]["qDimensions"][0]["qOtherTotalSpec"]
    replay = saved_inputs(doc, spec, baseline)
    assert all(row["action"] == "noop" for row in replay[3]["entities"])
    assert doc.saves == 1


def test_first_claim_of_conflicting_array_member_value_is_a_plan_conflict(inline_table):
    doc, spec, snapshot, library = inline_table
    initial = (
        spec,
        snapshot,
        library,
        plan_frontend(spec, snapshot, app_id=APP, library_snapshot=library),
    )
    baseline = run_apply(doc, initial)["baseline"]
    object_id = "sample__sheet__main__obj__sales_table"
    measure = doc.props[object_id]["qHyperCubeDef"]["qMeasures"][0]
    measure["qDef"]["qBrutalSum"] = False
    baseline["observedProperties"][object_id]["qHyperCubeDef"]["qMeasures"][0]["qDef"][
        "qBrutalSum"
    ] = False

    edited = spec.model_dump(mode="json")
    edited["sheets"]["main"]["objects"]["sales_table"]["columns"] = {
        "sales": {"total": "sum_of_rows"}
    }
    next_spec = parse_spec(edited)
    plan = saved_inputs(doc, next_spec, baseline)[3]
    object_row = next(row for row in plan["entities"] if row["id"] == object_id)
    assert object_row["action"] == "conflict"
    assert any(item["path"].endswith("/qBrutalSum") for item in object_row["collisions"])


@pytest.mark.parametrize("retains_alignment", [False, True])
def test_apply_verifies_column_setting_removal(inline_table, monkeypatch, retains_alignment):
    doc, spec, snapshot, library = inline_table
    object_id = "sample__sheet__main__obj__sales_table"

    def alignment(properties):
        return properties["qHyperCubeDef"]["qMeasures"][0]["qDef"]["textAlign"]

    normalize = doc.normalized

    def normalize_alignment(properties):
        result = normalize(properties)
        if result["qInfo"]["qId"] == object_id:
            settings = alignment(result)
            settings["engineDefault"] = "untouched"
            if "align" not in settings:
                settings["post_update_default"] = True
            if retains_alignment:
                settings.setdefault("align", "right")
        return result

    monkeypatch.setattr(doc, "normalized", normalize_alignment)
    with_alignment = spec.model_dump(mode="json")
    with_alignment["sheets"]["main"]["objects"]["sales_table"]["columns"] = {
        "sales": {"align": "right"}
    }
    initial_spec = parse_spec(with_alignment)
    initial = (
        initial_spec,
        snapshot,
        library,
        plan_frontend(initial_spec, snapshot, app_id=APP, library_snapshot=library),
    )
    baseline = run_apply(doc, initial)["baseline"]
    assert alignment(doc.props[object_id]) == {
        "auto": False,
        "align": "right",
        "engineDefault": "untouched",
    }
    changed = saved_inputs(doc, spec, baseline)
    update = next(row for row in changed[3]["entities"] if row["id"] == object_id)
    assert update["action"] == "update"
    assert alignment(update["properties"]) == {"engineDefault": "untouched"}

    if retains_alignment:
        with pytest.raises(ApplyError, match="did not retain intended properties"):
            run_apply(doc, changed, baseline=baseline)
        assert doc.saves == 1
        assert doc.records[-1]["status"] == "failed"
        assert doc.records[-1]["saveAttempted"] is False
    else:
        applied = run_apply(doc, changed, baseline=baseline)
        assert applied["saved"] is True
        assert alignment(doc.props[object_id]) == {
            "engineDefault": "untouched",
            "post_update_default": True,
        }
        assert saved_inputs(doc, spec, applied["baseline"])[3]["summary"] == {
            "create": 0,
            "update": 0,
            "retire": 0,
            "noop": 2,
            "conflict": 0,
        }


def test_additive_normalization_is_not_permission_to_change_declared_values(inputs):
    doc = FakeDocument()
    baseline = run_apply(doc, inputs)["baseline"]
    chart = "sample__sheet__overview__obj__count"
    baseline["observedProperties"][chart]["qHyperCubeDef"]["qMeasures"][0]["qLibraryId"] = "wrong"
    with pytest.raises(Exception, match="do not match declared"):
        saved_inputs(doc, inputs[0], baseline)


def test_cli_dry_run_is_offline_and_apply_requires_hash(inputs, tmp_path, monkeypatch):
    from qlix import frontend_apply as tool
    from qlix.cli import main

    paths = {}
    for key, value in zip(
        ("spec", "snapshot", "library", "plan"), (inputs[0].model_dump(), *inputs[1:]), strict=True
    ):
        paths[key] = tmp_path / (key + ".json")
        paths[key].write_text(json.dumps(value), encoding="utf-8")
    arguments = [
        str(paths["spec"]),
        "--snapshot",
        str(paths["snapshot"]),
        "--app",
        APP,
        "--library",
        str(paths["library"]),
        "--review-plan",
        str(paths["plan"]),
        "--artifacts-dir",
        str(tmp_path / "artifacts"),
    ]

    def forbidden(*args, **kwargs):
        raise AssertionError("dry-run opened a live session")

    monkeypatch.setattr(tool, "engine_session", forbidden)
    monkeypatch.setattr(tool.broker, "ask", forbidden)
    assert main(["dsl", "apply"] + arguments) == 0
    assert not (tmp_path / "artifacts").exists()
    assert main(["dsl", "apply"] + arguments + ["--apply"]) == 1
    assert main(["dsl", "apply"] + arguments + ["--apply", "--confirm-plan", "wrong"]) == 1
    assert not (tmp_path / "artifacts").exists()


@pytest.mark.parametrize("brokered", [False, True])
@pytest.mark.parametrize("acknowledged", [True, False], ids=["acknowledged", "unknown"])
def test_cli_durable_artifacts_and_verified_baseline(
    inputs, tmp_path, monkeypatch, capsys, brokered, acknowledged
):
    from unittest.mock import AsyncMock

    from qlix import frontend_apply as tool
    from qlix.cli import main
    from qlix.engine.client import Document

    doc = FakeDocument()

    async def execute(args, spec, snapshot, reviewed, baseline, library, journal):
        # Use the real journaling callback and real guarded runtime, fake Engine only.
        doc.checkpoint = journal.checkpoint
        return await apply_frontend(
            doc,
            spec,
            snapshot,
            app_id=APP,
            reviewed_plan=reviewed,
            confirm_plan=args.confirm_plan,
            checkpoint=journal.checkpoint,
            baseline=baseline,
            library_snapshot=library,
        )

    if brokered:

        def ask(connection, *, timeout, **req):
            assert connection == "work" and req["op"] == "apply_frontend"
            endpoint = "https://example.invalid/proxy"
            with pytest.raises(ValueError, match="endpoint"):
                tool.prepare_brokered_apply(
                    {**req, "endpoint": "https://wrong.invalid"}, endpoint, APP
                )
            with pytest.raises(ValueError, match="exact conflict-free"):
                tool.prepare_brokered_apply({**req, "confirm": "wrong"}, endpoint, APP)
            prepared = tool.prepare_brokered_apply(req, endpoint, APP)
            doc.checkpoint = prepared.journal.checkpoint
            return asyncio.run(tool.brokered_apply(doc, prepared))

        monkeypatch.setattr(tool.broker, "ask", ask)
    else:
        monkeypatch.setattr(tool, "execute", execute)

    # Fake write assertion normally inspects memory journals; real callback persists instead.
    def before_write(key):
        runs = list((tmp_path / "artifacts").iterdir())
        record = json.loads((runs[0] / "journal.json").read_text())
        assert record["attempts"][-1]["id"] == key
        assert (runs[0] / "backup.json").exists()
        doc.calls.append(key)

    doc.before_write = before_write

    session = AsyncMock()
    session.rpc.return_value = {} if acknowledged else {"diagnostic": "PRIVATE_SAVE_REPLY"}
    doc.do_save = Document(session, 7, APP).do_save
    paths = {}
    for key, value in zip(
        ("spec", "snapshot", "library", "plan"), (inputs[0].model_dump(), *inputs[1:]), strict=True
    ):
        paths[key] = tmp_path / (key + ".json")
        paths[key].write_text(json.dumps(value), encoding="utf-8")
    code = main(
        [
            "dsl",
            "apply",
            str(paths["spec"]),
            "--snapshot",
            str(paths["snapshot"]),
            "--app",
            APP,
            "--library",
            str(paths["library"]),
            "--review-plan",
            str(paths["plan"]),
            "--artifacts-dir",
            str(tmp_path / "artifacts"),
            "--apply",
            "--base-url",
            "https://example.invalid/proxy",
            "--confirm-plan",
            inputs[3]["planHash"],
            *(["--connection", "work"] if brokered else []),
        ]
    )
    session.rpc.assert_awaited_once_with(7, "DoSave", [], None)
    run = next((tmp_path / "artifacts").iterdir())
    assert run.stat().st_mode & 0o777 == 0o700
    for name in ("backup.json", "journal.json"):
        assert (run / name).stat().st_mode & 0o777 == 0o600
    journal = (run / "journal.json").read_text()
    record = json.loads(journal)
    output = capsys.readouterr()
    assert "PRIVATE_SAVE_REPLY" not in journal + output.out + output.err
    assert record["saveAttempted"] is True
    if not acknowledged:
        assert code == 1 and not output.out
        assert record["status"] == "failed" and record["saved"] is False
        assert "unknown" in record["recovery"]
        assert "baseline" not in record and not (run / "baseline.json").exists()
    else:
        assert code == 0 and record["status"] == "verified" and record["saved"] is True
        assert (run / "baseline.json").stat().st_mode & 0o777 == 0o600
        assert "observedProperties" in json.loads((run / "baseline.json").read_text())


def test_engine_ignoring_update_is_detected_before_save(inputs):
    doc = FakeDocument()
    baseline = run_apply(doc, inputs)["baseline"]
    spec = parse_spec(inputs[0].model_dump())
    spec.sheets["overview"].objects["count"].title = "Reviewed title"
    changed = saved_inputs(doc, spec, baseline)
    doc.drop_value = True
    with pytest.raises(ApplyError, match="did not retain"):
        run_apply(doc, changed, baseline=baseline)
    assert doc.saves == 1
    assert doc.records[-1]["status"] == "failed"


def test_failed_observed_baseline_id_set_is_rejected(inputs):
    doc = FakeDocument()
    baseline = run_apply(doc, inputs)["baseline"]
    baseline["observedProperties"].pop(next(iter(baseline["observedProperties"])))
    with pytest.raises(Exception, match="IDs differ"):
        saved_inputs(doc, inputs[0], baseline)


def test_wrong_layout_type_is_refused_before_save(inputs, monkeypatch):
    original = FakeHandle.get_layout

    async def mismatched(handle):
        layout = await original(handle)
        if handle.id.endswith("__obj__count"):
            layout["qInfo"]["qType"] = "table"
        return layout

    monkeypatch.setattr(FakeHandle, "get_layout", mismatched)
    doc = FakeDocument()
    with pytest.raises(ApplyError, match="layout identity"):
        run_apply(doc, inputs)
    assert doc.saves == 0


def test_single_state_inspection_is_complete_and_independent(inputs):
    from qlix.dsl.runtime import inspection_documents

    doc = FakeDocument()
    baseline = run_apply(doc, inputs)["baseline"]
    state = asyncio.run(capture_live(doc))
    snapshot, library = inspection_documents(state, APP)
    assert len(snapshot["sheets"]) == 1
    assert (
        snapshot["modelFields"]
        == state["modelFields"]
        == [
            "Count",
            "FixtureCategory",
            "FixtureYear",
        ]
    )
    assert library["masterLibraryComplete"] is True
    plan = plan_frontend(
        inputs[0], snapshot, app_id=APP, baseline=baseline, library_snapshot=library
    )
    assert plan["summary"]["noop"] == 3
    snapshot["libraryObjects"][0]["properties"]["new"] = True
    assert "new" not in next(iter(library["masters"].values()))["properties"]
    assert "new" not in next(iter(state["masters"].values()))
    state["objects"]["sample__sheet__overview"]["cells"][0]["name"] = "missing"
    with pytest.raises(ApplyError, match="missing visualization"):
        inspection_documents(state, APP)


def test_inspection_reports_the_expected_and_observed_visualization_parent(inputs):
    from qlix.dsl.runtime import inspection_documents

    doc = FakeDocument()
    baseline = run_apply(doc, inputs)["baseline"]
    state = asyncio.run(capture_live(doc))
    sheet = next(
        key for key, value in state["objects"].items() if value["qInfo"]["qType"] == "sheet"
    )
    cell_id = state["objects"][sheet]["cells"][0]["name"]
    state["parents"][cell_id] = "unexpected-parent"
    state["children"][sheet].remove(cell_id)
    state["objects"][cell_id]["qInfo"]["qType"] = "unexpected-type"

    snapshot, library = inspection_documents(state, APP)
    assert snapshot["inspectionConflicts"] == [
        {
            "objectId": cell_id,
            "declaredCellSheetId": sheet,
            "observedEngineParentId": "unexpected-parent",
            "declaredCellType": "kpi",
            "observedEngineType": "unexpected-type",
        }
    ]
    plan = plan_frontend(
        inputs[0], snapshot, app_id=APP, baseline=baseline, library_snapshot=library
    )
    assert plan["status"] == "conflicts"
    assert plan["inspectionConflicts"] == snapshot["inspectionConflicts"]
    assert not any(entity["action"] in {"create", "update"} for entity in plan["entities"])


def test_inspection_normalizes_engine_cell_type_aliases(inputs):
    from qlix.dsl.runtime import inspection_documents

    doc = FakeDocument()
    run_apply(doc, inputs)
    state = asyncio.run(capture_live(doc))
    sheet = next(value for value in state["objects"].values() if value["qInfo"]["qType"] == "sheet")
    sheet["cells"][0]["type"] = "K-P_I"
    snapshot, _ = inspection_documents(state, APP)
    assert "inspectionConflicts" not in snapshot


def test_empty_master_inventory_cannot_hide_known_references(inputs):
    doc = FakeDocument()
    run_apply(doc, inputs)

    async def empty():
        return {"dimension": [], "measure": []}

    doc.list_master_ids = empty
    with pytest.raises(ApplyError, match="Master inventory omits"):
        asyncio.run(capture_live(doc))


def test_master_object_listing_must_match_the_persistent_inventory(inputs):
    """The Engine lists master visualizations beside masters (0dc70d74e)."""
    doc = FakeDocument()
    run_apply(doc, inputs)
    doc.props["mviz"] = {"qInfo": {"qId": "mviz", "qType": "masterobject"}}
    state = asyncio.run(capture_live(doc))
    assert state["objects"]["mviz"]["qInfo"]["qType"] == "masterobject"
    assert "mviz" not in state["masters"]

    async def listed_but_absent():
        return {"dimension": [], "measure": [], "masterobject": ["ghost"]}

    doc.list_master_ids = listed_but_absent
    with pytest.raises(ApplyError, match="Master object outside the persistent inventory"):
        asyncio.run(capture_live(doc))

    async def unknown_kind():
        return {"dimension": [], "measure": [], "bookmark": []}

    doc.list_master_ids = unknown_kind
    with pytest.raises(ApplyError, match="Incomplete master inventory"):
        asyncio.run(capture_live(doc))


def test_verified_post_state_can_drive_offline_noop_replay(inputs):
    from qlix.dsl.runtime import inspection_documents

    doc = FakeDocument()
    result = run_apply(doc, inputs)
    snapshot, library = inspection_documents(result["post"], APP)
    replay = plan_frontend(
        inputs[0], snapshot, app_id=APP, baseline=result["baseline"], library_snapshot=library
    )
    assert replay["summary"] == {"create": 0, "update": 0, "retire": 0, "noop": 3, "conflict": 0}
    assert "NEVER_JOURNAL_THIS" not in json.dumps(result["post"])


def test_checked_in_dashboard_pilot_round_trips_and_protects_unmanaged_sheet():
    doc = FakeDocument()
    unmanaged = {
        "qInfo": {"qId": "other-sheet", "qType": "sheet"},
        "qMetaDef": {"title": "Outside the pilot"},
        "cells": [],
    }
    doc.props["other-sheet"] = copy.deepcopy(unmanaged)
    doc.model_fields = ["SmokeStep", "SmokeValue"]
    spec = parse_spec(Path(__file__).resolve().parents[1] / "examples/bi-as-code.yaml")

    def plan_from_current(spec, baseline=None):
        snapshot, library = inspection_documents(asyncio.run(capture_live(doc)), APP)
        plan = plan_frontend(
            spec, snapshot, app_id=APP, library_snapshot=library, baseline=baseline
        )
        return spec, snapshot, library, plan

    initial = plan_from_current(spec)
    assert initial[3]["summary"] == {
        "create": 3,
        "update": 0,
        "retire": 0,
        "noop": 0,
        "conflict": 0,
    }
    baseline = run_apply(doc, initial)["baseline"]

    edited = spec.model_dump(mode="json")
    edited["sheets"]["pilot"]["title"] = "Reviewed pilot title"
    next_spec = parse_spec(edited)
    update = plan_from_current(next_spec, baseline)
    assert update[3]["summary"] == {"create": 0, "update": 1, "retire": 0, "noop": 2, "conflict": 0}
    baseline = run_apply(doc, update, baseline=baseline)["baseline"]
    measure_entry = doc.props["bi_as_code_pilot__sheet__pilot__obj__total"]["qHyperCubeDef"][
        "qMeasures"
    ][0]
    assert measure_entry["engineDefault"] == {"auto": True}

    replay = plan_from_current(next_spec, baseline)
    assert replay[3]["summary"] == {"create": 0, "update": 0, "retire": 0, "noop": 3, "conflict": 0}
    assert not run_apply(doc, replay, baseline=baseline)["saved"]
    assert doc.saves == 2
    assert doc.props["other-sheet"] == unmanaged
    assert "other-sheet" not in doc.calls

    doc.props["bi_as_code_pilot__sheet__pilot"]["qMetaDef"]["title"] = "Manual edit"
    assert plan_from_current(next_spec, baseline)[3]["status"] == "conflicts"


def test_cancellation_during_save_is_journaled_as_failed(inputs):
    doc = FakeDocument()

    async def cancelled_save():
        raise asyncio.CancelledError

    doc.do_save = cancelled_save
    with pytest.raises(asyncio.CancelledError):
        run_apply(doc, inputs)
    record = doc.records[-1]
    assert record["status"] == "failed" and record["errorType"] == "CancelledError"
    assert "rollback" in record["recovery"]


@pytest.mark.parametrize(
    "drift",
    [
        None,
        "before_apply",
        "inventory_script",
        "during_intent",
        "between_writes",
        "before_save",
        "after_save",
        "reopen_fields",
    ],
)
async def test_pem_frontend_review_and_apply_reuses_runtime(tmp_path, monkeypatch, drift):
    from contextlib import asynccontextmanager
    from hashlib import sha256
    from types import SimpleNamespace
    from uuid import UUID

    from qlix import app_frontend
    from qlix.direct_config import DirectProfile
    from qlix.engine import certificate
    from qlix.policy import ResolvedTarget

    monkeypatch.setenv("QLIX_RUNTIME_DIR", str(tmp_path / "runtime"))
    doc = FakeDocument()
    doc.handle = 7
    doc.model_fields = ["SmokeStep", "SmokeValue"]
    spec = parse_spec(Path(__file__).resolve().parents[1] / "examples/bi-as-code.yaml")
    script = "LET x = 1;"
    digest = sha256(script.encode()).hexdigest()
    endpoint = "wss://engine.invalid:4747"
    target = ResolvedTarget(
        name="smoke",
        transport="direct",
        connection="work",
        app_id=UUID(APP),
        capabilities=frozenset({"read", "frontend_apply"}),
        policy_path=tmp_path / "policy.toml",
        direct=DirectProfile(endpoint, tmp_path, "TEST", "user"),
    )
    opened = []

    async def open_doc(app):
        assert app == APP
        return doc

    inventory_seen = False
    list_objects = doc.list_objects

    async def inventory():
        nonlocal inventory_seen
        if len(opened) == 2:
            inventory_seen = True
        return await list_objects()

    doc.list_objects = inventory

    async def get_script(session, handle):
        if drift == "inventory_script" and inventory_seen:
            return "// PRIVATE_OTHER_SCRIPT"
        return script

    async def app_layout():
        latest = doc.records[-1] if doc.records else {}
        changed = (
            (drift == "before_apply" and len(opened) > 1)
            or (drift == "during_intent" and any(r["status"] == "mutating" for r in doc.records))
            or (drift == "between_writes" and bool(doc.calls))
            or (drift == "before_save" and latest.get("status") == "pending-save")
            or (drift == "after_save" and doc.saves > 0)
        )
        return {"qLastReloadTime": "changed" if changed else "reviewed"}

    @asynccontextmanager
    async def session(base, directory, *, app, **kwargs):
        assert (base, directory, str(app)) == (endpoint, tmp_path, APP)
        opened.append(str(app))
        if drift == "reopen_fields" and len(opened) == 3:
            doc.model_fields.remove("SmokeValue")
        yield SimpleNamespace(open_doc=open_doc)

    real_checkpoint = app_frontend.RecoveryJournal.checkpoint

    def checkpoint(journal, record):
        real_checkpoint(journal, record)
        doc.checkpoint(record)

    monkeypatch.setattr(certificate, "certificate_session", session)
    monkeypatch.setattr(app_frontend, "get_script", get_script)
    monkeypatch.setattr(app_frontend.RecoveryJournal, "checkpoint", checkpoint)
    doc.get_app_layout = app_layout
    review = await app_frontend._plan(target, spec, digest, None)
    assert review["plan"]["summary"]["create"] == 3
    assert not doc.calls and not doc.saves
    with pytest.raises(app_frontend.ReviewError):
        app_frontend._verify(spec, target, digest, review, "wrong")
    with pytest.raises(app_frontend.ReviewError):
        app_frontend._verify(
            spec, target, digest, {**review, "lastReloadTime": "edited"}, review["reviewHash"]
        )
    with pytest.raises(app_frontend.ReviewError):
        app_frontend._verify(
            spec,
            target,
            digest,
            {**review, "target": {"appId": APP, "endpoint": "wss://other.invalid:4747"}},
            review["reviewHash"],
        )
    app_frontend._verify(spec, target, digest, review, review["reviewHash"])
    messages = []
    if drift is not None:
        with pytest.raises(app_frontend.ReviewError):
            await app_frontend._apply(target, spec, review, tmp_path, progress=messages.append)
        assert "Reopen check passed; ownership baseline written" not in messages
        saved = drift in {"after_save", "reopen_fields"}
        assert doc.saves == int(saved)
        assert not (tmp_path / "baseline.json").exists()
        if saved:
            journal = json.loads((tmp_path / "journal.json").read_bytes())
            assert journal["status"] == "reopen-unverified" and journal["saved"]
            assert "baseline" not in journal
        if drift in {"before_apply", "inventory_script"}:
            assert not doc.calls and not doc.records
            assert not (tmp_path / "backup.json").exists()
        if drift in {"during_intent", "between_writes", "before_save"}:
            journal = json.loads((tmp_path / "journal.json").read_bytes())
            assert journal["status"] == "failed" and journal["saveAttempted"] is False
            assert journal["recovery"].startswith(
                "No persistent write was sent"
                if drift == "during_intent"
                else "No save was sent; object changes may remain."
            )
            if drift == "before_save":
                assert doc.calls and all(a["status"] == "verified" for a in journal["attempts"])
            else:
                expected_sent = int(drift == "between_writes")
                assert len(doc.calls) == expected_sent
                assert [a["status"] for a in journal["attempts"]] == [
                    "verified"
                ] * expected_sent + ["not-sent"]
    else:
        result = await app_frontend._apply(target, spec, review, tmp_path, progress=messages.append)
        assert result["saved"] and result["status"] == "verified"
        assert "Recovery backup ready; planned entities: 3 to create, 0 to update" in messages
        writes = [msg for msg in messages if msg.startswith("Write ")]
        attempts = doc.records[-1]["attempts"]
        assert writes == [
            f"Write {i} passed readback ({a['action']} {a['kind']})"
            for i, a in enumerate(attempts, 1)
        ]
        assert messages[-1] == "Reopen check passed; ownership baseline written"
        assert opened == [APP, APP, APP]  # Plan, write, then reopen.
        baseline = json.loads((tmp_path / "baseline.json").read_text())
        journal = json.loads((tmp_path / "journal.json").read_bytes())
        assert journal["status"] == "verified" and journal["baseline"] == baseline
        assert doc.records[-2]["status"] == "reopen-unverified"
        replay = await app_frontend._plan(target, spec, digest, baseline)
        assert replay["plan"]["summary"] == {
            "create": 0,
            "update": 0,
            "retire": 0,
            "noop": 3,
            "conflict": 0,
        }
        unchanged = tmp_path / "unchanged"
        unchanged.mkdir()
        sent = list(doc.calls)
        result = await app_frontend._apply(target, spec, replay, unchanged)
        assert result["status"] == "verified" and not result["saved"]
        assert json.loads((unchanged / "baseline.json").read_bytes()) == baseline
        assert doc.calls == sent and doc.saves == 1


@pytest.mark.parametrize(
    "scenario,expected,frontend",
    [
        ("script_change", "needs_review", "deferred"),
        ("create", "needs_review", "reviewable"),
        ("missing_field", "blocked", "missing_fields"),
        ("missing_reload_marker", "blocked", "no_reload_marker"),
        ("first_reload", "needs_review", "deferred"),
        ("conflict", "blocked", "conflicts"),
        ("reload_during_capture", None, None),
    ],
)
async def test_combined_read_only_plan_respects_reload_boundary(
    tmp_path, monkeypatch, scenario, expected, frontend
):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from uuid import UUID

    from qlix import app_plan
    from qlix.artifacts import durable_json
    from qlix.direct_config import DirectProfile
    from qlix.policy import ResolvedTarget

    doc = FakeDocument()
    doc.handle = 7
    doc.model_fields = [] if scenario == "missing_field" else ["SmokeValue"]
    if scenario == "conflict":
        key = "bi_as_code_pilot__sheet__pilot"
        doc.props[key] = {"qInfo": {"qId": key, "qType": "sheet"}, "cells": []}
    target = ResolvedTarget(
        name="smoke",
        transport="direct",
        connection="work",
        app_id=UUID(APP),
        capabilities=frozenset({"read"}),
        policy_path=tmp_path / "policy.toml",
        direct=DirectProfile("wss://engine.invalid:4747", tmp_path, "TEST", "user"),
    )
    bootstrap = "blank" if scenario == "first_reload" else None
    if bootstrap is not None:
        directory = tmp_path / "policy.toml.creation"
        directory.mkdir(mode=0o700)
        durable_json(
            directory / "blank.json",
            {
                "kind": "qlix/app-creation",
                "schemaVersion": 1,
                "target": "blank",
                "endpoint": "wss://engine.invalid:4747",
                "appId": APP,
                "status": "acknowledged",
            },
        )
    script = "LET x = 1;"
    sheet = (Path(__file__).resolve().parents[1] / "examples/bi-as-code.yaml").read_bytes()
    observations = 0
    model_reads = 0

    async def open_doc(app):
        assert app == APP
        return doc

    async def get_script(session, handle):
        assert handle == 7
        return "old" if scenario == "script_change" else script

    async def app_layout():
        nonlocal observations
        observations += 1
        return {
            "qLastReloadTime": (
                None
                if scenario in {"missing_reload_marker", "first_reload"}
                else "changed"
                if scenario == "reload_during_capture" and observations > 1
                else "reviewed"
            ),
            "qHasData": False,
            "qIsOpenedWithoutData": False,
        }

    async def tables_and_keys():
        return {"qtr": [], "qk": []}

    async def capture(document, *, progress):
        nonlocal model_reads
        model_reads += 1
        return await capture_live(document, progress=progress)

    @asynccontextmanager
    async def session(selected, operation):
        assert selected is target and operation == "read"
        yield SimpleNamespace(open_doc=open_doc)

    monkeypatch.setattr(app_plan, "open_direct_session", session)
    monkeypatch.setattr(app_plan, "get_script", get_script)
    monkeypatch.setattr(app_plan, "capture_live", capture)
    doc.get_app_layout = app_layout
    doc.get_tables_and_keys = tables_and_keys
    if expected is None:
        with pytest.raises(app_plan.ReviewError, match="changed while planning"):
            await app_plan.plan_app(target, script.encode(), sheet, None)
    else:
        plan = await app_plan.plan_app(
            target, script.encode(), sheet, None, first_reload_from=bootstrap
        )
        assert plan["status"] == expected
        assert plan["phases"]["frontend"] == frontend
        assert plan["phases"]["reload"] == (
            "after_script_save"
            if scenario == "script_change"
            else "first_reload"
            if bootstrap
            else "unverified"
        )
        assert model_reads == (
            0 if scenario in {"script_change", "missing_reload_marker", "first_reload"} else 1
        )
        assert (plan["frontendReview"] is not None) == (scenario in {"create", "conflict"})
    assert not doc.calls and not doc.saves


@pytest.mark.parametrize("include_variables", [False, True])
@pytest.mark.parametrize("include_bookmarks", [False, True])
def test_qlikfile_export_is_private_repeatable_and_never_mutates(
    tmp_path, monkeypatch, capsys, include_variables, include_bookmarks
):
    import stat
    import subprocess
    import sys
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from uuid import UUID

    from qlix import app_export
    from qlix.cli import main
    from qlix.direct_config import DirectProfile
    from qlix.policy import ResolvedTarget

    doc = FakeDocument()
    doc.handle = 7
    doc.props["other-sheet"] = {
        "qInfo": {"qId": "other-sheet", "qType": "sheet"},
        "qMetaDef": {"title": "Private sheet title"},
        "cells": [],
    }
    doc.props["z-fixture-community"] = {
        "qInfo": {"qId": "z-fixture-community", "qType": "sheet"},
        "qMetaDef": {"title": "Second private sheet title"},
        "cells": [],
    }
    # Persistent generics that capture selection state or chart data.
    doc.props["savedBk"] = {
        "qInfo": {"qId": "savedBk", "qType": "bookmark"},
        "qBookmark": {"qStateData": [{"qFieldItems": ["selected secret"]}]},
    }
    doc.props["savedSnap"] = {
        "qInfo": {"qId": "savedSnap", "qType": "snapshot"},
        "qData": "captured secret",
    }
    endpoint = "wss://engine.invalid:4747"
    target = ResolvedTarget(
        name="smoke",
        transport="direct",
        connection="work",
        app_id=UUID(APP),
        capabilities=frozenset({"read"}),
        policy_path=tmp_path / "policy.toml",
        direct=DirectProfile(endpoint, tmp_path, "TEST", "user"),
    )
    opens = []

    async def open_doc(app):
        assert app == APP
        return doc

    reads = []

    async def rpc(handle, method, params):
        reads.append(method)
        assert handle == 7
        if method == "GetBookmarks":
            assert params == [{"qTypes": ["bookmark"], "qIncludePatches": False}]
            return {
                "qList": [
                    {
                        "qInfo": {"qId": "zBk", "qType": "bookmark"},
                        "qMeta": {"title": "Pilot", "owner": "not exported"},
                        "qData": {"selections": ["not exported"]},
                    },
                    {"qInfo": {"qId": "aBk", "qType": "bookmark"}},
                ]
            }
        assert method == "GetVariables"
        assert params == [
            {
                "qType": "variable",
                "qShowReserved": False,
                "qShowConfig": False,
                "qShowSession": False,
            }
        ]
        return {
            "qList": [
                {
                    "qName": "zVar",
                    "qDefinition": "=Sum(Value)",
                    "qIsScriptCreated": True,
                    "qText": "not exported",
                },
                {"qName": "aVar", "qDefinition": ""},
                {"qName": "Reserved", "qIsReserved": True},
            ]
        }

    @asynccontextmanager
    async def session(selected, operation):
        assert selected is target and operation == "read"
        opens.append(operation)
        yield SimpleNamespace(open_doc=open_doc, rpc=rpc)

    monkeypatch.setattr(app_export, "resolve_target", lambda *a, **k: target)
    monkeypatch.setattr(app_export, "open_direct_session", session)
    manifest = Path(__file__).resolve().parents[1] / "examples/Qlikfile.toml"
    outputs = [tmp_path / f"export-{index}.json" for index in range(2)]
    for path in outputs:
        args = ["app", "export", str(manifest), "--target", "smoke", "--output", str(path)]
        capsys.readouterr()
        if path == outputs[1]:
            args.extend(["--progress", "plain"])
        if include_variables:
            args.append("--include-variables")
        if include_bookmarks:
            args.append("--include-bookmarks")
        assert main(args) == 0
        captured = capsys.readouterr()
        printed = captured.out
        if path == outputs[0]:
            assert not captured.err
        else:
            assert "frontend objects; checking the library" in captured.err
            assert "Export written: 2 visible sheets, 0 master items" in captured.err
            assert "Private sheet title" not in captured.err
        assert "Private sheet title" not in printed
        assert json.loads(printed) == {
            "appId": APP,
            "output": str(path),
            "scope": json.loads(path.read_text())["scope"],
            "inspectionConflicts": 0,
        }
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert main(args) == 1  # Existing output is refused before opening the app.
    assert opens == ["read", "read"]
    assert outputs[0].read_bytes() == outputs[1].read_bytes()
    export = json.loads(outputs[0].read_text())
    envelope = {"kind", "schemaVersion", "target", "scope", "snapshot", "library"}
    scope_keys = {"visibility", "publishedAndCommunityCoverage", "omitted"}
    if include_variables:
        envelope.add("variables")
        scope_keys.add("variableScope")
    if include_bookmarks:
        envelope.add("bookmarks")
    assert set(export) == envelope and set(export["scope"]) == scope_keys
    assert export["schemaVersion"] == 1 and export["kind"] == "qlix/frontend-export"
    assert export["target"] == {"appId": APP, "endpoint": endpoint}
    assert export["snapshot"]["sheets"][0]["title"] == "Private sheet title"
    assert export["scope"]["visibility"] == "engine-visible-to-connected-identity"
    assert export["scope"]["publishedAndCommunityCoverage"] == "not_verified"
    assert {"dataRows", "loadScript"} <= set(export["scope"]["omitted"])
    assert (
        reads == (["GetVariables"] * include_variables + ["GetBookmarks"] * include_bookmarks) * 2
    )
    assert "not exported" not in outputs[0].read_text()
    assert "secret" not in outputs[0].read_text()
    assert "objects" not in export["snapshot"]
    assert "bookmarkAndSnapshotObjects" in export["scope"]["omitted"]
    if include_bookmarks:
        assert export["bookmarks"] == [
            {"id": "aBk", "title": None},
            {"id": "zBk", "title": "Pilot"},
        ]
        assert "bookmarkSelections" in export["scope"]["omitted"]
    else:
        assert "bookmarks" not in export and "bookmarks" in export["scope"]["omitted"]
    if include_variables:
        assert "variables" not in export["scope"]["omitted"]
        assert export["variables"] == [
            {"name": "aVar", "definition": ""},
            {"name": "zVar", "definition": "=Sum(Value)", "scriptCreated": True},
        ]
    else:
        assert "variables" not in export
        assert "variables" in export["scope"]["omitted"]
    if not include_variables and not include_bookmarks:
        result = subprocess.run(
            [
                sys.executable,
                str(manifest.parents[1] / "scripts/check-export-fixture.py"),
                str(outputs[0]),
                "--app",
                APP,
                "--published-sheet",
                "other-sheet",
                "--community-sheet",
                "z-fixture-community",
                "--sheets-only",
            ],
            capture_output=True,
            check=False,
            timeout=30,
        )
        assert result.returncode == 0, (result.stdout, result.stderr)
        assert json.loads(result.stdout)["opt_in_metadata_omitted"] is True
    assert not doc.calls and doc.saves == 0


@pytest.mark.parametrize(
    ("transport", "grants", "message"),
    [
        ("direct", frozenset(), "does not grant"),
        ("sso", frozenset(), "does not grant"),
    ],
)
async def test_qlikfile_export_refuses_before_connecting(
    tmp_path, monkeypatch, transport, grants, message
):
    from uuid import UUID

    from qlix import app_export
    from qlix.policy import ResolvedTarget

    def no_session(*args):
        pytest.fail("must refuse before opening a transport")

    monkeypatch.setattr(app_export, "open_direct_session", no_session)
    target = ResolvedTarget("smoke", transport, "work", UUID(APP), grants, tmp_path / "policy.toml")
    with pytest.raises(ValueError, match=message):
        await app_export.export_app(target)


@pytest.mark.parametrize(
    "reply",
    [
        {},
        {"qList": [{"qName": "v"}]},
        {
            "qList": [
                {"qName": "v", "qDefinition": "0"},
                {"qName": "v", "qDefinition": "1"},
            ]
        },
    ],
)
async def test_export_refuses_incomplete_or_ambiguous_variable_inventory(reply):
    from types import SimpleNamespace

    from qlix.engine.client import QlikEngineError
    from qlix.engine.inspection import list_variables

    async def rpc(*args):
        return reply

    with pytest.raises(QlikEngineError):
        await list_variables(SimpleNamespace(rpc=rpc), SimpleNamespace(handle=1))


@pytest.mark.parametrize(
    "reply",
    [
        {},
        {"qList": [{"qInfo": {"qType": "bookmark"}}]},
        {"qList": [{"qInfo": {"qId": "x", "qType": "bookmark"}}] * 2},
    ],
)
async def test_export_refuses_incomplete_or_ambiguous_bookmark_inventory(reply):
    from types import SimpleNamespace

    from qlix.app_export import _bookmark_inventory

    async def rpc(*args):
        return reply

    with pytest.raises(ApplyError):
        await _bookmark_inventory(SimpleNamespace(rpc=rpc), SimpleNamespace(handle=1))


def test_master_visualization_placeholders_are_not_validated_against_app_masters():
    from qlix.dsl.runtime import ApplyError, _require_library_references

    template = {
        "qInfo": {"qId": "master-viz", "qType": "masterobject"},
        "qHyperCubeDef": {
            "qDimensions": [{"qLibraryId": "d1"}],
            "qMeasures": [{"qLibraryId": "m17"}],
        },
    }
    _require_library_references({"master-viz": template}, {})

    chart = {
        "qInfo": {"qId": "chart", "qType": "chart"},
        "qHyperCubeDef": {"qMeasures": [{"qLibraryId": "gone"}]},
    }
    with pytest.raises(ApplyError, match="misclassifies a referenced measure"):
        _require_library_references({"chart": chart}, {})


def _spec_with_unmanaged(unmanaged_ids):
    return parse_spec(
        {
            "version": 1,
            "app": "sample",
            "dimensions": {},
            "measures": {
                "count": {"expression": "Sum(Count)", "label": "Nombre", "format": "integer"}
            },
            "sheets": {
                "overview": {
                    "title": "Vue",
                    "grid": [24, 12],
                    "objects": {
                        "count": {"type": "kpi", "measure": "count", "position": [0, 0, 6, 3]}
                    },
                    "unmanaged": [{"id": object_id, "type": "kpi"} for object_id in unmanaged_ids],
                }
            },
        }
    )


def test_apply_preserves_declared_unmanaged_objects_and_foreign_cell_ids():
    doc = FakeDocument()
    # Start from a managed app: this creates the sheet and its one KPI.
    run_apply(doc, saved_inputs(doc, _spec_with_unmanaged([]), None))

    sheet_id = "sample__sheet__overview"
    kpi_id = "sample__sheet__overview__obj__count"
    # A live object qlix does not manage, and a client cell ID the Engine assigned.
    doc.props["foreignKpi"] = {
        "qInfo": {"qId": "foreignKpi", "qType": "kpi"},
        "qMetaDef": {},
        "showTitles": False,
        "title": "",
        "subtitle": "",
        "footnote": "",
        "visualization": "kpi",
        "qHyperCubeDef": {"qDimensions": [], "qMeasures": []},
    }
    doc.parents["foreignKpi"] = sheet_id
    doc.props[sheet_id]["cells"].append(
        {
            "name": "foreignKpi",
            "type": "kpi",
            "col": 6,
            "row": 0,
            "colspan": 6,
            "rowspan": 3,
            "bounds": {"x": 25.0, "y": 0.0, "width": 25.0, "height": 25.0},
        }
    )
    doc.props[kpi_id]["qHyperCubeDef"]["qMeasures"][0]["qDef"]["cId"] = "FOREIGN1"

    spec = _spec_with_unmanaged(["foreignKpi"])
    # Adoption records the sheet as it now stands, foreign object included.
    observed = {key: doc.props[key] for key in (sheet_id, kpi_id, "sample__meas__count")}
    baseline = ownership_baseline(spec, APP, observed)
    inputs = saved_inputs(doc, spec, baseline)
    assert inputs[3]["summary"] == {"create": 0, "update": 0, "retire": 0, "noop": 3, "conflict": 0}

    result = run_apply(doc, inputs, baseline=baseline)
    assert result["status"] == "verified"
    assert "foreignKpi" in doc.props
    assert any(cell["name"] == "foreignKpi" for cell in doc.props[sheet_id]["cells"])
    # The Engine's client cell ID is never rewritten by an apply qlix did not need.
    assert doc.props[kpi_id]["qHyperCubeDef"]["qMeasures"][0]["qDef"]["cId"] == "FOREIGN1"


def test_inventory_progress_reports_counts_without_object_names():
    doc = FakeDocument()
    for i in range(26):
        key = f"private-{i}"
        doc.props[key] = {"qInfo": {"qId": key, "qType": "story"}}
    messages = []
    state = asyncio.run(capture_live(doc, progress=messages.append))
    assert len(state["objects"]) == 26
    assert messages == [
        "Reading frontend objects (26 initially listed)",
        "Read 25 frontend objects (26 discovered so far)",
        "Read 26 frontend objects; checking the library and fields",
    ]
