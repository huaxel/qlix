import hashlib
import json
from uuid import UUID

import pytest

from qlix import broker
from qlix.checks import script_syntax_locations
from qlix.cli import main
from qlix.script_apply import verify_review
from qlix.script_identity import script_digest
from qlix.script_plan import plan_script, require_syntax_acceptance

APP = UUID("00000000-0000-0000-0000-000000000001")
ENDPOINT = "https://example.invalid/proxy"
SCRIPT = b"LET v = 1;\r\n"
RAW_SCRIPT_SHA = hashlib.sha256(SCRIPT).hexdigest()
OBSERVED = {
    "appId": str(APP),
    "endpoint": ENDPOINT,
    "sha256": script_digest(SCRIPT.decode("utf-8")),
}


def test_noop_and_hash_bind_endpoint_and_normalized_content():
    plan = plan_script(SCRIPT, APP, OBSERVED)
    assert plan == plan_script(SCRIPT, APP, dict(reversed(list(OBSERVED.items()))))
    assert plan["target"] == {"endpoint": ENDPOINT, "appId": str(APP)}
    assert plan["status"] == "noop"
    assert plan["candidateScriptSha256"] == OBSERVED["sha256"]
    assert not (plan["syntaxChecked"] or plan["reloaded"] or plan["saved"])
    assert plan_script(SCRIPT.replace(b"\r\n", b"\n"), APP, OBSERVED)["status"] == "noop"
    changed = plan_script(b"LET v = 2;\r\n", APP, OBSERVED)
    assert changed["status"] == "changed"
    other = plan_script(SCRIPT, APP, {**OBSERVED, "endpoint": ENDPOINT + "-other"})
    assert len({plan["planHash"], changed["planHash"], other["planHash"]}) == 3


@pytest.mark.parametrize(
    "override",
    [{"appId": "other"}, {"endpoint": ENDPOINT + "/hub"}, {"sha256": "corrupt"}],
)
def test_refuses_unbound_or_invalid_observation(override):
    with pytest.raises(ValueError):
        plan_script(SCRIPT, APP, {**OBSERVED, **override})


def test_cli_plan_sends_only_target_never_script_and_refuses_existing_output(
    tmp_path, monkeypatch, capsys
):
    calls = []

    def ask(connection, **request):
        calls.append((connection, request))
        return OBSERVED

    monkeypatch.setattr(broker, "ask", ask)
    script = tmp_path / "script.qvs"
    output = tmp_path / "plan.json"
    script.write_bytes(SCRIPT)
    args = [
        "script",
        "plan",
        str(script),
        "--app",
        str(APP),
        "--connection",
        "work",
        "--output",
        str(output),
    ]
    assert main(args) == 0
    assert calls == [("work", {"op": "script_plan_basis", "app": str(APP)})]
    result = json.loads(output.read_text())
    assert result == plan_script(SCRIPT, APP, OBSERVED)
    assert json.loads(capsys.readouterr().out)["planHash"] == result["planHash"]
    assert output.stat().st_mode & 0o777 == 0o600
    assert main(args) == 1
    assert len(calls) == 1


@pytest.mark.parametrize(
    "override", [{"scriptSha256": "wrong"}, {"valid": 1}, {"errorCount": False}, {"errorCount": 1}]
)
def test_syntax_verdict_must_match_candidate_and_be_consistent(override):
    with pytest.raises(ValueError):
        require_syntax_acceptance(
            SCRIPT, {"valid": True, "errorCount": 0, "scriptSha256": RAW_SCRIPT_SHA, **override}
        )


def test_review_hash_covers_checked_marker():
    unchecked = plan_script(SCRIPT, APP, OBSERVED)
    checked = plan_script(SCRIPT, APP, OBSERVED, syntax_checked=True)
    assert checked["planHash"] != unchecked["planHash"]
    assert verify_review(SCRIPT, checked) == checked
    with pytest.raises(ValueError):
        verify_review(SCRIPT, {**checked, "syntaxChecked": False})


def test_numeric_syntax_locations_are_bounded_and_do_not_leak_text():
    position = {
        "qLineInTab": 0,
        "qColInLine": "private",
        "qErrLen": -1,
        "qTabIx": True,
        "qTextPos": 2**31,
        "qSecondaryFailure": True,
        "qErrorString": "private too",
    }
    errors = [{"qTextPos": "private"}, "another opaque diagnostic", *([position] * 60)]
    assert script_syntax_locations(errors) == [{"qLineInTab": 0, "qSecondaryFailure": True}] * 48
