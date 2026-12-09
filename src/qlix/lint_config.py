"""Load reproducible offline lint inputs, never connection settings or policy."""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from .manifest import ManifestTarget
from .qvd_lineage import is_literal_library_qvd, parse_prefixes

_MAX_CONFIG_BYTES = 256 * 1024


@dataclass(frozen=True)
class LintConfig:
    path: Path
    sha256: str
    reference: Path | None
    prefixes: dict[tuple[str, str], str]
    sources: dict[str, list[str]]


def _json_path(value: object, directory: Path) -> Path:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ValueError("Lint config requires a relative JSON metadata path.")
    candidate = Path(value)
    if candidate.is_absolute() or candidate.suffix.lower() != ".json":
        raise ValueError("Lint config requires a relative JSON metadata path.")
    try:
        resolved = (directory / candidate).resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError("Lint config metadata path cannot be resolved.") from exc
    if not resolved.is_relative_to(directory) or resolved.suffix.lower() != ".json":
        raise ValueError("Lint config metadata must stay within its directory as a JSON file.")
    return resolved


def load_lint_config(path: Path, targets: Mapping[str, ManifestTarget]) -> LintConfig:
    """Use JSON inputs only, rooted at the config directory; grant no live access."""
    path = path.resolve()
    if not path.is_file():
        raise ValueError("Lint config must be a regular TOML file.")
    with path.open("rb") as source:
        data = source.read(_MAX_CONFIG_BYTES + 1)
    if len(data) > _MAX_CONFIG_BYTES:
        raise ValueError("Lint config exceeds the size limit.")
    try:
        config = tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError("Lint config is not valid UTF-8 TOML.") from exc
    if type(config.get("version")) is not int or config["version"] != 1:
        raise ValueError("Lint config requires version = 1.")
    if config.keys() - {"version", "reference", "targets"}:
        raise ValueError("Lint config contains unsupported keys.")
    reference = _json_path(config["reference"], path.parent) if "reference" in config else None
    raw_targets = config.get("targets", {})
    if not isinstance(raw_targets, dict) or raw_targets.keys() - targets.keys():
        raise ValueError("Lint config targets must name targets in the Qlikfile.")
    prefix_args: list[str] = []
    sources: dict[str, list[str]] = {}
    for name, spec in raw_targets.items():
        if not isinstance(spec, dict) or spec.keys() - {"prefixes", "qvds"}:
            raise ValueError("Lint config targets accept only prefixes and qvds tables.")
        prefixes, qvds = spec.get("prefixes", {}), spec.get("qvds", {})
        if not isinstance(prefixes, dict) or not isinstance(qvds, dict):
            raise ValueError("Lint config prefixes and qvds must be tables.")
        for variable, value in prefixes.items():
            if not variable.isascii() or not variable.isidentifier() or not isinstance(value, str):
                raise ValueError(
                    "Lint config prefixes require a variable and a literal library directory."
                )
            prefix_args.append(f"{name}.{variable}={value}")
        for uri, value in qvds.items():
            if not is_literal_library_qvd(uri):
                raise ValueError("Lint config QVD keys must be literal library URIs.")
            metadata = _json_path(value, path.parent)
            sources.setdefault(name, []).append(f"{uri}={metadata}")
    return LintConfig(
        path, sha256(data).hexdigest(), reference, parse_prefixes(prefix_args, targets), sources
    )
