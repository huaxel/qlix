"""Focused tests for the additive direct-impact view in the QVD lineage report."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from qlix.manifest import ManifestTarget
from qlix.qvd_lineage import summarize_qvds

ROOT = Path("/repo/examples")


def target(name: str, connection: str = "work") -> ManifestTarget:
    return ManifestTarget(
        name=name,
        connection=connection,
        script=ROOT / f"{name}.qvs",
        sheets=ROOT / "sheet.yaml",
    )


def lineage(
    outputs: tuple[str, ...] = (),
    inputs: tuple[str, ...] = (),
    *,
    broken: bool = False,
) -> dict[str, Any]:
    issues = [{"code": "missing_include", "detail": "absent", "file": "s.qvs", "line": 1}]
    return {
        "issues": issues if broken else [],
        "outputs": [
            {"kind": "qvd", "target": path, "dynamic": "$(" in path, "file": "s.qvs", "line": line}
            for line, path in enumerate(outputs, 1)
        ],
        "inputs": [
            {"kind": "qvd", "target": path, "dynamic": "$(" in path, "file": "s.qvs", "line": line}
            for line, path in enumerate(inputs, 1)
        ],
        "unresolved": [],
    }


def summarize(
    targets: list[ManifestTarget],
    lineages: dict[str, dict[str, Any]],
    prefixes: dict[tuple[str, str], str] | None = None,
) -> dict[str, Any]:
    return summarize_qvds({item.name: item for item in targets}, lineages, prefixes or {})


def test_impact_lists_deduplicated_direct_candidates_without_self():
    targets = [target("loader"), target("reader"), target("extra"), target("both")]
    lineages = {
        "loader": lineage(("lib://Data/a.qvd", "lib://Data/b.qvd")),
        "reader": lineage(inputs=("lib://Data/a.qvd", "lib://Data/b.qvd")),
        "extra": lineage(inputs=("lib://Data/a.qvd", "lib://Data/a.qvd")),
        "both": lineage(("lib://Data/c.qvd",), ("lib://Data/c.qvd",)),
    }
    report = summarize(targets, lineages)
    assert report["impact"] == [{"target": "loader", "candidates": ["extra", "reader"]}]


def test_impact_ignores_assets_with_several_producer_targets():
    targets = [target("one"), target("two"), target("reader")]
    lineages = {
        "one": lineage(("lib://Data/shared.qvd",)),
        "two": lineage(("lib://Data/shared.qvd",)),
        "reader": lineage(inputs=("lib://Data/shared.qvd",)),
    }
    report = summarize(targets, lineages)
    (group,) = report["groups"]
    assert group["status"] == "multiple-producer-targets"
    assert report["impact"] == []


def test_impact_still_reports_an_unambiguous_asset_between_ambiguous_ones():
    targets = [target("one"), target("two"), target("reader")]
    lineages = {
        "one": lineage(("lib://Data/shared.qvd", "lib://Data/solo.qvd")),
        "two": lineage(("lib://Data/shared.qvd",)),
        "reader": lineage(inputs=("lib://Data/shared.qvd", "lib://Data/solo.qvd")),
    }
    report = summarize(targets, lineages)
    assert [group["status"] for group in report["groups"]] == [
        "multiple-producer-targets",
        "cross-target-candidate",
    ]
    assert report["impact"] == [{"target": "one", "candidates": ["reader"]}]


def test_impact_is_isolated_by_logical_connection():
    targets = [target("writer"), target("local"), target("foreign", "other")]
    lineages = {
        "writer": lineage(("lib://Data/shared.qvd",)),
        "local": lineage(inputs=("lib://Data/shared.qvd",)),
        "foreign": lineage(inputs=("lib://Data/shared.qvd",)),
    }
    report = summarize(targets, lineages)
    assert [(group["connection"], group["status"]) for group in report["groups"]] == [
        ("other", "unmatched"),
        ("work", "cross-target-candidate"),
    ]
    assert report["impact"] == [{"target": "writer", "candidates": ["local"]}]


def test_impact_keeps_existing_sections_and_skips_incomplete_targets():
    targets = [target("broken"), target("reader"), target("stray")]
    lineages = {
        "broken": lineage(("lib://Data/orphan.qvd",), broken=True),
        "reader": lineage(("lib://Data/orphan.qvd",), ("lib://Data/*.qvd",)),
        "stray": lineage(inputs=("lib://Data/other.qvd",)),
    }
    report = summarize(targets, lineages)
    assert set(report) == {"groups", "excluded", "incompleteTargets", "impact"}
    assert report["incompleteTargets"] == ["broken"]
    assert [(group["path"], group["status"]) for group in report["groups"]] == [
        ("lib://Data/orphan.qvd", "unmatched"),
        ("lib://Data/other.qvd", "unmatched"),
    ]
    assert [(item["target"], item["reason"]) for item in report["excluded"]] == [
        ("reader", "wildcard")
    ]
    assert report["impact"] == []


def test_impact_follows_assumed_prefix_expansion_only():
    targets = [target("producer"), target("reader"), target("other")]
    lineages = {
        "producer": lineage(("$(vMart)ready.qvd",)),
        "reader": lineage(inputs=("$(vMart)ready.qvd",)),
        "other": lineage(inputs=("$(vMart)ready.qvd",)),
    }
    assert summarize(targets, lineages)["impact"] == []
    report = summarize(
        targets,
        lineages,
        {("producer", "vMart"): "lib://Data/", ("reader", "vMart"): "lib://Data/"},
    )
    assert [item["target"] for item in report["assumedPrefixes"]] == ["producer", "reader"]
    assert report["impact"] == [{"target": "producer", "candidates": ["reader"]}]


def test_impact_is_deterministic_across_target_and_asset_order():
    names = ["alpha", "beta", "gamma", "delta"]

    def build(order: list[str]) -> dict[str, Any]:
        lineages = {
            "alpha": lineage(("lib://Data/one.qvd", "lib://Data/two.qvd")),
            "beta": lineage(inputs=("lib://Data/two.qvd", "lib://Data/three.qvd")),
            "gamma": lineage(inputs=("lib://Data/one.qvd", "lib://Data/two.qvd")),
            "delta": lineage(("lib://Data/three.qvd",)),
        }
        return summarize([target(name) for name in order], lineages)

    forward = build(names)
    assert forward == build(list(reversed(names)))
    assert json.dumps(forward, sort_keys=True) == json.dumps(build(names), sort_keys=True)
    assert forward["impact"] == [
        {"target": "alpha", "candidates": ["beta", "gamma"]},
        {"target": "delta", "candidates": ["beta"]},
    ]
