import hashlib
import json
from uuid import UUID

import pytest

from qlik_ctl import broker
from qlik_ctl.cli import main
from qlik_ctl.script_plan import plan_script

APP = UUID("00000000-0000-0000-0000-000000000001")
ENDPOINT = "https://example.invalid/proxy"
SCRIPT = b"LET v = 1;\r\n"
OBSERVED = {"appId": str(APP), "endpoint": ENDPOINT, "sha256": hashlib.sha256(SCRIPT).hexdigest()}


def test_exact_noop_and_hash_binds_endpoint_and_bytes():
    plan = plan_script(SCRIPT, APP, OBSERVED)
    assert plan == plan_script(SCRIPT, APP, dict(reversed(list(OBSERVED.items()))))
    assert plan["target"] == {"endpoint": ENDPOINT, "appId": str(APP)}
    assert plan["status"] == "noop"
    assert not (plan["syntaxChecked"] or plan["reloaded"] or plan["saved"])
    changed = plan_script(SCRIPT.replace(b"\r\n", b"\n"), APP, OBSERVED)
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
