import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

REAL_BASH = shutil.which("bash")
REPO = Path(__file__).resolve().parents[1]
GATE = REPO / "scripts" / "check-project.sh"


STUB_UV = """\
#!PYTHON
import json
import os
import sys

argv = sys.argv[1:]
with open(os.environ["GATE_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps({"tool": "uv", "argv": argv, "cwd": os.getcwd()}) + "\\n")
if argv[:1] == ["build"]:
    out = argv[argv.index("--out-dir") + 1]
    mode = os.environ.get("GATE_BUILD_MODE", "ok")
    names = {
        "ok": ["qlix-9.9.9-py3-none-any.whl", "qlix-9.9.9.tar.gz"],
        "no-wheel": ["qlix-9.9.9.tar.gz"],
        "duplicate": [
            "qlix-9.9.9-py3-none-any.whl",
            "qlix-9.9.9-1-py3-none-any.whl",
            "qlix-9.9.9.tar.gz",
        ],
    }[mode]
    for name in names:
        with open(os.path.join(out, name), "w", encoding="utf-8"):
            pass
sys.exit(int(os.environ.get("GATE_UV_STATUS", "0")))
"""

STUB_NODE = """\
#!PYTHON
import json
import os
import sys

with open(os.environ["GATE_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps({"tool": "node", "argv": sys.argv[1:], "cwd": os.getcwd()}) + "\\n")
sys.exit(int(os.environ.get("GATE_NODE_STATUS", "0")))
"""

STUB_BASH = """\
#!PYTHON
import json
import os
import sys

with open(os.environ["GATE_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps({"tool": "bash", "argv": sys.argv[1:], "cwd": os.getcwd()}) + "\\n")
sys.exit(int(os.environ.get("GATE_BASH_STATUS", "0")))
"""


def write_stub(directory, name, source):
    path = directory / name
    path.write_text(source.replace("#!PYTHON", "#!" + sys.executable), encoding="utf-8")
    path.chmod(0o755)
    return path


def run_gate(tmp_path, arguments, cwd=None, **settings):
    """Run the real gate with stub uv, node and bash in front of PATH."""
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir(exist_ok=True)
    write_stub(bin_dir, "uv", STUB_UV)
    write_stub(bin_dir, "node", STUB_NODE)
    write_stub(bin_dir, "bash", STUB_BASH)
    log = tmp_path / "gate.log"
    env = {
        "PATH": os.pathsep.join([str(bin_dir), os.environ["PATH"]]),
        "HOME": str(tmp_path),
        "GATE_LOG": str(log),
    }
    env.update({key: str(value) for key, value in settings.items()})
    completed = subprocess.run(
        [REAL_BASH, str(GATE), *arguments],
        cwd=cwd or tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return completed, log


def records(log):
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line]


def calls(entries):
    return [(entry["tool"], entry["argv"]) for entry in entries]


def node_suites():
    return [str(path.relative_to(REPO)) for path in sorted((REPO / "tests").glob("*.test.mjs"))]


def test_relative_output_directory_with_a_space_runs_every_stage(tmp_path):
    caller = tmp_path / "caller"
    caller.mkdir()
    nested = caller / "nested"
    nested.mkdir()
    (nested / "gate out").mkdir()
    # A CDPATH entry holding the same relative name must not win over the
    # caller's own directory, and CDPATH also echoes the resolved directory to
    # stdout, which would otherwise corrupt the captured parent path.
    cdpath = tmp_path / "cdpath"
    decoy = cdpath / "nested" / "gate out"
    decoy.mkdir(parents=True)
    completed, log = run_gate(
        tmp_path,
        [os.path.join("nested", "gate out")],
        cwd=caller,
        CDPATH=str(cdpath),
    )
    assert completed.returncode == 0, completed.stderr

    out = (nested / "gate out").resolve()
    wheel = out / "qlix-9.9.9-py3-none-any.whl"
    sdist = out / "qlix-9.9.9.tar.gz"
    run = ["run", "--locked", "--extra", "browser", "--extra", "direct"]
    expected = [
        ("uv", ["sync", "--locked", "--extra", "browser", "--extra", "direct"]),
        ("uv", [*run, "ruff", "check", "src", "tests"]),
        ("uv", [*run, "ruff", "format", "--check", "src", "tests"]),
        ("uv", [*run, "mypy", "src"]),
        ("uv", [*run, "pytest", "-q"]),
        ("node", ["--test", *node_suites()]),
        ("uv", ["build", "--out-dir", str(out), "--no-create-gitignore"]),
        ("uv", ["run", "--locked", "twine", "check", "--strict", str(wheel), str(sdist)]),
        ("bash", ["scripts/check-wheel-skill.sh", str(wheel)]),
    ]
    entries = records(log)
    assert calls(entries) == expected
    # The gate must pass every matched suite, so a third suite is fine; these
    # two suites must stay in the set, not be the whole of it.
    assert {
        "tests/frontend_ui_acceptance.test.mjs",
        "tests/ui_driver_cdp.test.mjs",
    } <= set(expected[5][1][1:])
    assert str(out) in completed.stdout
    assert {path.name for path in out.iterdir()} == {wheel.name, sdist.name}
    assert list(decoy.iterdir()) == []
    assert all("dist" not in entry["argv"] for entry in entries)


def test_stale_wheel_in_the_output_directory_is_refused(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    stale = out / "qlix-0.5.4-py3-none-any.whl"
    stale.write_bytes(b"stale wheel")
    completed, log = run_gate(tmp_path, [str(out)])
    assert completed.returncode == 2
    assert "not empty" in completed.stderr
    assert records(log) == []
    assert stale.read_bytes() == b"stale wheel"
    assert {path.name for path in out.iterdir()} == {stale.name}


def test_output_directory_holding_only_a_dotfile_is_refused(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    dotfile = out / ".DS_Store"
    dotfile.write_bytes(b"junk")
    completed, log = run_gate(tmp_path, [str(out)])
    assert completed.returncode == 2
    assert "not empty" in completed.stderr
    assert records(log) == []
    assert dotfile.read_bytes() == b"junk"


def test_missing_output_directory_is_refused_before_any_command(tmp_path):
    completed, log = run_gate(tmp_path, [str(tmp_path / "absent" / "out")])
    assert completed.returncode == 2
    assert "does not exist" in completed.stderr
    assert records(log) == []


def test_output_path_that_is_not_a_directory_is_refused(tmp_path):
    completed, log = run_gate(tmp_path, [str(tmp_path / "absent")])
    assert completed.returncode == 2
    assert "not a directory" in completed.stderr
    assert records(log) == []


def test_no_argument_reports_usage_without_running_a_tool(tmp_path):
    completed, log = run_gate(tmp_path, [])
    assert completed.returncode == 2
    assert "Usage:" in completed.stderr
    assert records(log) == []


def test_build_without_a_wheel_stops_before_twine_and_smoke(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    completed, log = run_gate(tmp_path, [str(out)], GATE_BUILD_MODE="no-wheel")
    assert completed.returncode == 1
    entries = records(log)
    assert (
        "uv",
        ["build", "--out-dir", str(out.resolve()), "--no-create-gitignore"],
    ) in calls(entries)
    assert all(entry["tool"] != "bash" for entry in entries)
    assert all("twine" not in entry["argv"] for entry in entries)
    assert "found 0 and 1" in completed.stderr
    assert [path.name for path in out.iterdir()] == ["qlix-9.9.9.tar.gz"]


def test_duplicate_wheel_stops_before_twine_and_smoke(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    completed, log = run_gate(tmp_path, [str(out)], GATE_BUILD_MODE="duplicate")
    assert completed.returncode == 1
    entries = records(log)
    assert all(entry["tool"] != "bash" for entry in entries)
    assert all("twine" not in entry["argv"] for entry in entries)
    assert len(list(out.iterdir())) == 3


def test_failing_node_suite_stops_before_the_build(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    completed, log = run_gate(tmp_path, [str(out)], GATE_NODE_STATUS="1")
    assert completed.returncode == 1
    entries = records(log)
    assert any(entry["tool"] == "node" for entry in entries)
    assert all(entry["argv"][:1] != ["build"] for entry in entries)
    assert list(out.iterdir()) == []


def test_ci_and_publish_build_one_gate():
    ci = yaml.safe_load((REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    publish = yaml.safe_load((REPO / ".github/workflows/publish.yml").read_text(encoding="utf-8"))
    for steps in (ci["jobs"]["check"]["steps"], publish["jobs"]["build"]["steps"]):
        gate_steps = [step for step in steps if "scripts/check-project.sh" in step.get("run", "")]
        assert len(gate_steps) == 1

    build_steps = publish["jobs"]["build"]["steps"]
    uploads = [
        step for step in build_steps if step.get("uses", "").startswith("actions/upload-artifact")
    ]
    assert len(uploads) == 1
    assert uploads[0]["with"]["name"] == "dist"
    assert uploads[0]["with"]["path"] == "${{ runner.temp }}/qlix-dist"
    assert uploads[0]["with"]["if-no-files-found"] == "error"

    downloads = [
        step
        for step in publish["jobs"]["publish"]["steps"]
        if step.get("uses", "").startswith("actions/download-artifact")
    ]
    assert len(downloads) == 1
    assert downloads[0]["with"]["name"] == "dist"


def test_github_release_follows_pypi_and_reuses_the_verified_artifacts():
    publish = yaml.safe_load((REPO / ".github/workflows/publish.yml").read_text(encoding="utf-8"))
    release = publish["jobs"]["github-release"]
    assert release["needs"] == "publish"
    assert release["if"] == "startsWith(github.ref, 'refs/tags/v')"
    assert release["permissions"] == {"contents": "write"}
    assert publish["jobs"]["publish"]["permissions"] == {"id-token": "write"}
    download, create = release["steps"]
    assert download["with"]["name"] == "dist"
    assert "--verify-tag" in create["run"]
