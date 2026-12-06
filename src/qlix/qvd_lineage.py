"""Index static QVD references across targets without resolving Qlik libraries."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping
from typing import Any, NotRequired, TypedDict

from .manifest import ManifestTarget

_VARIABLE = r"[A-Za-z_][A-Za-z_0-9]*"
_LEADING_EXPANSION = re.compile(rf"\$\(({_VARIABLE})\)")


class Site(TypedDict):
    target: str
    file: str
    line: int
    originalPath: NotRequired[str]


class Asset(TypedDict):
    producers: list[Site]
    consumers: list[Site]


class Impact(TypedDict):
    target: str
    candidates: list[str]


def parse_prefixes(
    values: list[str], targets: Mapping[str, ManifestTarget]
) -> dict[tuple[str, str], str]:
    """Validate operator-supplied assumptions, not Qlik settings or policy."""
    prefixes: dict[tuple[str, str], str] = {}
    for value in values:
        qualified, eq, prefix = value.partition("=")
        target, dot, variable = qualified.partition(".")
        if not (eq and dot and target in targets and re.fullmatch(_VARIABLE, variable)):
            raise ValueError("--qvd-prefix requires a known TARGET.VARIABLE=lib://.../.")
        if (
            not prefix.endswith("/")
            or _excluded_reason(prefix + "file.qvd", "$(" in prefix)
            or not _clean_segments(prefix[6:-1])
        ):
            raise ValueError("--qvd-prefix requires a literal lib:// directory ending in '/'.")
        key = (target, variable)
        if key in prefixes:
            raise ValueError("--qvd-prefix repeats a target variable.")
        prefixes[key] = prefix
    return prefixes


def summarize_qvds(
    targets: Mapping[str, ManifestTarget],
    lineages: Mapping[str, dict[str, Any]],
    prefixes: Mapping[tuple[str, str], str],
) -> dict[str, Any]:
    assets: dict[tuple[str, str], Asset] = defaultdict(lambda: {"producers": [], "consumers": []})
    excluded: list[dict[str, Any]] = []
    incomplete: list[str] = []
    for name in sorted(targets):
        lineage = lineages.get(name)
        if lineage is None or lineage["issues"]:
            incomplete.append(name)
            continue
        connection = targets[name].connection
        for bucket, role in (("outputs", "producers"), ("inputs", "consumers")):
            for item in lineage[bucket]:
                if item["kind"] != "qvd":
                    continue
                path = item["target"]
                site = Site(target=name, file=item["file"], line=item["line"])
                reason = _excluded_reason(path, item["dynamic"])
                expansion = _LEADING_EXPANSION.match(path) if reason == "dynamic" else None
                if expansion and (prefix := prefixes.get((name, expansion[1]))) is not None:
                    suffix = path[expansion.end() :]
                    candidate = prefix + suffix
                    if (
                        _clean_segments(suffix)
                        and _excluded_reason(candidate, "$(" in suffix) is None
                    ):
                        site["originalPath"] = path
                        path, reason = candidate, None
                if reason is None:
                    asset = assets[connection, path]
                    (asset["producers"] if role == "producers" else asset["consumers"]).append(site)
                else:
                    excluded.append({**site, "path": path, "role": role, "reason": reason})

    groups = []
    downstream: dict[str, set[str]] = defaultdict(set)
    for (connection, path), sites in sorted(assets.items()):
        writers = {site["target"] for site in sites["producers"]}
        readers = {site["target"] for site in sites["consumers"]}
        if len(writers) == 1:
            # Only one producer target makes an asset unambiguous; a shared asset
            # cannot attribute a downstream read to any of its producer targets.
            (producer,) = writers
            downstream[producer].update(readers - {producer})
        if len(writers) > 1:
            status = "multiple-producer-targets"
        elif writers and readers - writers:
            status = "cross-target-candidate"
        elif writers and readers:
            status = "same-target-only"
        else:
            status = "unmatched"
        groups.append({"connection": connection, "path": path, "status": status, **sites})
    impact: list[Impact] = [
        {"target": target, "candidates": sorted(candidates)}
        for target, candidates in sorted(downstream.items())
        if candidates
    ]
    report: dict[str, Any] = {
        "groups": groups,
        "excluded": excluded,
        "incompleteTargets": incomplete,
        "impact": impact,
    }
    if prefixes:
        report["assumedPrefixes"] = [
            {"target": target, "variable": variable, "prefix": prefix}
            for (target, variable), prefix in sorted(prefixes.items())
        ]
    return report


def _clean_segments(path: str) -> bool:
    return (
        all(part.strip() and part not in {".", ".."} for part in path.split("/"))
        and "\\" not in path
        and all(ord(char) >= 32 for char in path)
    )


def _excluded_reason(path: str, dynamic: bool) -> str | None:
    if dynamic:
        return "dynamic"
    if "*" in path or "?" in path:
        return "wildcard"
    if not path.startswith("lib://"):
        return "not-library-path"
    library, slash, file = path[6:].partition("/")
    if not (library and slash and file):
        return "not-library-path"
    return None
