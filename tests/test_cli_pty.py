"""End-to-end TTY behaviour through a real pseudo-terminal.

Every other TTY test in this suite monkeypatches ``isatty``. These run qlix
under ``script(1)`` instead, so the whole chain — the terminal check,
``NO_COLOR``/``TERM`` handling, the human formatters and the JSON fallback — is
exercised the way a real terminal exercises it. ``TERM=dumb`` keeps the output
free of ANSI escapes while stdout is still a terminal.

The piped cases run the installed console script. The pty cases call
``qlix.cli.main`` in the current interpreter and print an ``EXITCODE=`` marker,
because ``script(1)`` does not report the child's exit status on macOS.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from qlix.reference import build_payload, write_reference

QLIX = Path(sys.executable).with_name("qlix")

SCRIPT = (
    "Orders:\nLOAD Date#(OrderDate, 'YYYY-MM-DD') AS OrderDate INLINE [OrderDate\n2026-01-01\n];\n"
)


def _env(tmp_path: Path) -> dict[str, str]:
    env = {
        key: value for key, value in os.environ.items() if not key.startswith(("QLIX_", "QLIK_"))
    }
    env.update(
        {
            "HOME": str(tmp_path / "home"),
            "XDG_CONFIG_HOME": str(tmp_path / "config"),
            "XDG_CACHE_HOME": str(tmp_path / "cache"),
            "TERM": "dumb",
            "NO_COLOR": "",
        }
    )
    return env


def _script(term: str) -> list[str]:
    """Wrap the current interpreter in ``script(1)`` so stdout becomes a pty."""
    if sys.platform == "darwin":
        return ["script", "-q", "/dev/null", sys.executable, "-c", term]
    return [
        "script",
        "-q",
        "-e",
        "-c",
        shlex.quote(sys.executable) + " -c " + shlex.quote(term),
        "/dev/null",
    ]


def _run(args: list[str], tmp_path: Path, *, pty: bool) -> tuple[str, int]:
    """Run qlix with stdout on a pty or on a pipe; return (stdout, exit code)."""
    env = _env(tmp_path)
    if not pty:
        done = subprocess.run(
            [str(QLIX), *args], capture_output=True, text=True, env=env, timeout=120, check=False
        )
        return done.stdout, done.returncode
    if shutil.which("script") is None:
        pytest.skip("script(1) is required to allocate a pty")
    term = (
        "import sys\n"
        "from qlix.cli import main\n"
        f"args = {args!r}\n"
        "try:\n"
        "    rc = main(args)\n"
        "except SystemExit as exc:\n"
        "    rc = exc.code or 0\n"
        "print(f'EXITCODE={rc}')\n"
    )
    done = subprocess.run(
        _script(term), capture_output=True, text=True, env=env, timeout=120, check=False
    )
    out = done.stdout.replace("\r\n", "\n").replace("\r", "\n")
    markers = [line for line in out.splitlines() if line.startswith("EXITCODE=")]
    assert markers, f"pty run produced no exit marker; output was {out!r}"
    return out, int(markers[-1].split("=", 1)[1])


def _json_text(out: str) -> str:
    """Drop the pty's ``^D`` echo and the exit marker around a JSON payload."""
    body = out.split("EXITCODE=")[0]
    starts = [index for index in (body.find("{"), body.find("[")) if index != -1]
    assert starts, f"no JSON payload in pty output: {out!r}"
    return body[min(starts) :]


@pytest.fixture
def reference_file(tmp_path: Path) -> Path:
    payload = build_payload(
        [{"name": "Date#", "group": "DATE", "signature": "dual Date# (text[, format])"}],
        engine_version="12.2.0",
        synced_at="2026-12-09T00:00:00+00:00",
    )
    path = tmp_path / "qlix-functions.json"
    write_reference(path, payload)
    return path


def test_script_lint_is_human_on_a_pty_and_json_on_a_pipe(tmp_path, reference_file):
    script = tmp_path / "load.qvs"
    script.write_text(SCRIPT, encoding="utf-8")
    args = ["script", "lint", str(script), "--ref", str(reference_file)]

    piped, piped_code = _run(args, tmp_path, pty=False)
    assert piped_code == 0
    assert json.loads(piped)["status"] == "ok"

    human, human_code = _run(args, tmp_path, pty=True)
    assert human_code == 0
    assert "ok: 0 errors, 0 warnings" in human
    assert "reference: 1 function (argument)" in human
    assert '"status"' not in human
    assert "\x1b[" not in human  # TERM=dumb is honoured even on a terminal

    forced, forced_code = _run([*args, "--json"], tmp_path, pty=True)
    assert forced_code == 0
    assert json.loads(_json_text(forced))["status"] == "ok"


def test_lint_exit_code_survives_the_pty(tmp_path, reference_file):
    broken = tmp_path / "broken.qvs"
    broken.write_text(
        "Orders:\nLOAD Date#(A, B, C) AS X INLINE [A, B, C\n1, 2, 3\n];\n", encoding="utf-8"
    )
    args = ["script", "lint", str(broken), "--ref", str(reference_file)]

    assert _run(args, tmp_path, pty=False)[1] == 2
    human, code = _run(args, tmp_path, pty=True)
    assert code == 2
    assert "error [arity_mismatch]" in human
    assert "errors: 1 error, 0 warnings" in human


def test_cache_and_ref_fn_render_human_output_on_a_pty(tmp_path, reference_file):
    piped, _ = _run(["cache", "status"], tmp_path, pty=False)
    assert json.loads(piped)["path"].startswith(str(tmp_path / "cache"))

    human, code = _run(["cache", "status"], tmp_path, pty=True)
    assert code == 0
    assert "cache directory:" in human
    assert "disabled (0s)" in human

    forced, _ = _run(["cache", "status", "--json"], tmp_path, pty=True)
    assert json.loads(_json_text(forced))["entries"] == 0

    piped_ref, _ = _run(["ref", "fn", "Date#", "--ref", str(reference_file)], tmp_path, pty=False)
    assert json.loads(piped_ref)["found"] is True

    human_ref, code = _run(["ref", "fn", "Date#", "--ref", str(reference_file)], tmp_path, pty=True)
    assert code == 0
    assert "Date#" in human_ref
    assert "dual Date# (text[, format])" in human_ref
    assert '"found"' not in human_ref
