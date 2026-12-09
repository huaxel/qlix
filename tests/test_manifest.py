"""Qlikfile loader tests: tracked intent only, strict versioning, confined paths."""

from __future__ import annotations

import pytest

from qlix.manifest import ManifestError, load_manifest

APP = "00000000-0000-0000-0000-000000000001"
LETTER_APP = "00000000-0000-0000-0000-0000000000ab"

QVS = "SmokeData:\nLOAD * INLINE [\nSmokeStep, SmokeValue\n1, 1\n];\n"
SHEET = """version: 1
app: sample
dimensions: {}
measures:
  total:
    expression: "Sum(SmokeValue)"
    label: Total
sheets:
  pilot:
    title: Pilot
    grid: [24, 12]
    objects:
      total:
        type: kpi
        measure: total
        position: [0, 0, 12, 4]
"""

BASE_TARGET = """version = 1

[targets.smoke]
connection = "work"
script = "examples/load.qvs"
sheets = "examples/sheet.yaml"
"""


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "repo"
    examples = root / "examples"
    examples.mkdir(parents=True)
    (examples / "load.qvs").write_text(QVS, encoding="utf-8")
    (examples / "sheet.yaml").write_text(SHEET, encoding="utf-8")
    return root


def write_manifest(root, text):
    path = root / "Qlikfile.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_loads_targets_and_resolves_tracked_paths(project):
    path = write_manifest(project, BASE_TARGET)
    manifest = load_manifest(path)
    assert manifest.version == 1
    target = manifest.targets["smoke"]
    assert target.connection == "work"
    assert target.script == (project / "examples" / "load.qvs").resolve()
    assert target.sheets == (project / "examples" / "sheet.yaml").resolve()
    assert target.app is None


def test_optional_app_is_canonical_and_pinned(project):
    path = write_manifest(project, BASE_TARGET + f'app = "{APP}"\n')
    assert load_manifest(path).targets["smoke"].app == APP

    path = write_manifest(project, BASE_TARGET + f'app = "{LETTER_APP.upper()}"\n')
    with pytest.raises(ManifestError, match="canonical lowercase UUID"):
        load_manifest(path)


def test_yml_suffix_is_accepted(project):
    (project / "examples" / "sheet.yml").write_text(SHEET, encoding="utf-8")
    path = write_manifest(project, BASE_TARGET.replace("sheet.yaml", "sheet.yml"))
    assert load_manifest(path).targets["smoke"].sheets.name == "sheet.yml"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("version = 1\n", "non-empty \\[targets\\]"),
        ("version = 2\n\n[targets.smoke]\nconnection='work'\n", "Unsupported Qlikfile version"),
        ("version = '1'\n\n[targets.smoke]\nconnection='work'\n", "Unsupported Qlikfile version"),
        ("version = 1\n\n[targets.smoke]\n", "requires a non-empty string for connection"),
        (
            "version = 1\n\n[targets.smoke]\nconnection='work'\n",
            "script requires a non-empty path string",
        ),
        (BASE_TARGET + "extra = true\n", "unsupported keys"),
        (
            "version = 1\nother = 2\n\n[targets.smoke]\nconnection='work'\n",
            "unsupported top-level keys",
        ),
        (
            BASE_TARGET.replace('connection = "work"', 'connection = "bad name"'),
            "connection name is invalid",
        ),
        (BASE_TARGET.replace('"examples/load.qvs"', '"/etc/passwd"'), "must be relative"),
        (BASE_TARGET.replace('"examples/load.qvs"', '"../outside.qvs"'), "must stay inside"),
        (BASE_TARGET.replace('"examples/load.qvs"', '"examples/load.txt"'), "must be a .qvs file"),
        (
            BASE_TARGET.replace('"examples/sheet.yaml"', '"examples/sheet.json"'),
            "must be a .yaml or .yml file",
        ),
        (BASE_TARGET.replace('"examples/load.qvs"', '"examples/missing.qvs"'), "is missing"),
        (BASE_TARGET + 'app = "not-a-uuid"\n', "not a valid UUID"),
        ("version = 1\n\n[targets.\"bad name\"]\nconnection='work'\n", "Invalid target name"),
    ],
)
def test_invalid_manifest_is_rejected(project, text, message):
    path = write_manifest(project, text)
    with pytest.raises(ManifestError, match=message):
        load_manifest(path)


def test_invalid_toml_is_a_manifest_error(project):
    path = write_manifest(project, "version = [\n")
    with pytest.raises(ManifestError, match="Invalid TOML"):
        load_manifest(path)


def test_symlink_escape_is_refused(project, tmp_path):
    outside = tmp_path / "outside.qvs"
    outside.write_text(QVS, encoding="utf-8")
    link = project / "examples" / "linked.qvs"
    link.symlink_to(outside)
    path = write_manifest(project, BASE_TARGET.replace("load.qvs", "linked.qvs"))
    with pytest.raises(ManifestError, match="must stay inside"):
        load_manifest(path)


def test_missing_manifest_raises_file_not_found(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_manifest(tmp_path / "Qlikfile.toml")


def test_manifest_directory_is_not_a_file(project):
    with pytest.raises(ManifestError, match="not a regular file"):
        load_manifest(project / "examples")


def test_targets_keep_declaration_order(project):
    second = (
        BASE_TARGET
        + """
[targets.other]
connection = "second"
script = "examples/load.qvs"
sheets = "examples/sheet.yaml"
"""
    )
    manifest = load_manifest(write_manifest(project, second))
    assert list(manifest.targets) == ["smoke", "other"]
