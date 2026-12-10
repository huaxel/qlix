import asyncio
import hashlib
import json
import os
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock, call
from uuid import uuid4

import pytest

from qlix import broker
from qlix import variable_create as vc
from qlix.cli import main
from qlix.engine import certificate
from qlix.policy import POLICY_FILE_ENV


def test_exact_payload_and_app_required():
    target = Mock(app_id=uuid4())
    data = json.dumps(
        {"targetAppId": str(target.app_id), "variables": [{"name": "language", "definition": "FR"}]}
    ).encode()
    target.variable_create_sha256 = hashlib.sha256(data).hexdigest()
    assert vc.reviewed(target, data) == {"language": "FR"}
    target.require_operation.assert_called_once_with(vc.VARIABLE_CREATE)
    with pytest.raises(ValueError):
        vc.reviewed(target, data + b" ")
    target.app_id = uuid4()
    with pytest.raises(ValueError):
        vc.reviewed(target, data)


@pytest.mark.parametrize(
    "case", ["exists", "unacknowledged", "mismatch", "script_owned", "success"]
)
def test_create_only_and_verified_before_save(case, monkeypatch):
    doc = AsyncMock()
    doc.handle = 1
    doc.variable_exists.return_value = False
    session = AsyncMock()
    session.rpc.return_value = {"qReturn": {"qHandle": None if case == "unacknowledged" else 2}}
    inventory = AsyncMock(
        side_effect=[
            [{"name": "B"}] if case == "exists" else [],
            [
                {"name": "a", "definition": "1"},
                {
                    "name": "b",
                    "definition": "2" if case != "mismatch" else "3",
                    "scriptCreated": case == "script_owned",
                },
            ],
        ]
    )
    monkeypatch.setattr(vc, "list_variables", inventory)
    call = vc.create(session, doc, {"a": "1", "b": "2"})
    if case != "success":
        with pytest.raises(ValueError):
            asyncio.run(call)
        doc.do_save.assert_not_awaited()
    else:
        asyncio.run(call)
        doc.do_save.assert_awaited_once()
    if case == "exists":
        session.rpc.assert_not_awaited()
    assert all(c.args[1] == "CreateVariableEx" for c in session.rpc.await_args_list)


@pytest.mark.parametrize(
    "case",
    [
        "approved",
        "busy",
        "save_lost",
        "writer_close_failed",
        "reopen_failed",
        "changed",
        "read_only",
        "wrong_app",
        "multiple_apps",
        "invalid_digest",
    ],
)
def test_cli_requires_exact_payload_and_one_direct_app(case, tmp_path, monkeypatch, capsys):
    root = tmp_path / "checkout"
    root.mkdir()
    manifest = root / "Qlikfile.toml"
    (root / "load.qvs").touch()
    (root / "sheet.yaml").touch()
    app_id, other_app = str(uuid4()), str(uuid4())
    manifest.write_text(
        'version = 1\n[targets.smoke]\nconnection = "work"\n'
        'script = "load.qvs"\nsheets = "sheet.yaml"\n'
        f'app = "{other_app if case == "wrong_app" else app_id}"\n',
        encoding="utf-8",
    )
    payload = root / "variables.json"
    data = json.dumps(
        {"targetAppId": app_id, "variables": [{"name": "vLanguage", "definition": "private"}]}
    ).encode()
    payload.write_bytes(data + b" " if case == "changed" else data)
    digest = hashlib.sha256(data).hexdigest() if case != "invalid_digest" else "invalid"
    trusted = tmp_path / "trusted"
    trusted.mkdir()
    certs = trusted / "certs"
    certs.mkdir()
    for name in ("root.pem", "client.pem", "client_key.pem"):
        credential = certs / name
        credential.touch(mode=0o600)
    policy = trusted / "policy.toml"
    policy.write_text(
        'version = 1\n[targets.smoke]\ntransport = "direct"\nconnection = "work"\n'
        'engine_url = "wss://engine.invalid:4747"\nuser_directory = "corp"\nuser_id = "job"\n'
        f'cert_dir = "{certs}"\n'
        f"apps = {json.dumps([app_id, other_app] if case == 'multiple_apps' else [app_id])}\n"
        + (
            'capabilities = ["read"]\n'
            if case == "read_only"
            else f'capabilities = ["variable_create"]\nvariable_create_sha256 = "{digest}"\n'
        ),
        encoding="utf-8",
    )
    policy.chmod(0o600)
    monkeypatch.setenv(POLICY_FILE_ENV, str(policy))
    monkeypatch.setenv("QLIX_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.chdir(root)
    endpoint = "wss://engine.invalid:4747"
    session = AsyncMock()
    doc = session.open_doc.return_value
    doc.handle = 7
    doc.variable_exists.return_value = False
    rows = []
    opened = []
    leases = []
    real_lock = broker.lock_endpoint

    def track_lease(url):
        fd = real_lock(url)
        leases.append(url)
        return fd

    monkeypatch.setattr(broker, "lock_endpoint", track_lease)

    async def rpc(handle, method, params):
        assert handle == doc.handle
        if method == "GetVariables":
            return {"qList": rows.copy()}
        assert method == "CreateVariableEx"
        (props,) = params
        rows.append({"qName": props["qName"], "qDefinition": props["qDefinition"]})
        return {"qReturn": {"qHandle": 8}}

    session.rpc.side_effect = rpc
    if case == "save_lost":
        doc.do_save.side_effect = OSError("private diagnostic")

    @asynccontextmanager
    async def direct(base, directory, *, app, **kwargs):
        assert (base, directory, str(app)) == (endpoint, certs, app_id)
        opened.append(base)
        try:
            competing = real_lock(base)
        except BlockingIOError:
            pass  # Both sessions must be covered by the same admission.
        else:
            os.close(competing)
            pytest.fail("A competing writer acquired the endpoint during variable creation")
        if len(opened) == 2 and case == "reopen_failed":
            raise OSError("private reopen diagnostic")
        yield session
        if len(opened) == 1 and case == "writer_close_failed":
            raise OSError("private close diagnostic")

    monkeypatch.setattr(certificate, "certificate_session", direct)
    args = ["app", "create-variables", "--target", "smoke", "--payload", str(payload)]
    if case == "busy":
        lease = real_lock(endpoint)  # Simulate a deployment holding its writer lease.
        try:
            code = main(args)
        finally:
            os.close(lease)
        captured = capsys.readouterr()
        assert code == 1 and not captured.out
        assert "busy" in json.loads(captured.err)["error"].lower()
        assert "private" not in captured.err
        assert not opened and not rows
        session.open_doc.assert_not_awaited()
        session.rpc.assert_not_awaited()
        doc.do_save.assert_not_awaited()

    code = main(args)  # A busy pre-admission refusal has consumed nothing.
    result = capsys.readouterr()
    assert "private" not in result.out + result.err
    if case in {"approved", "busy", "save_lost", "writer_close_failed", "reopen_failed"}:
        success = case in {"approved", "busy"}
        assert leases == [endpoint]  # No release/reacquire window between write and readback.
        assert opened == [endpoint] * (2 if success or case == "reopen_failed" else 1)
        assert session.open_doc.await_args_list == [call(app_id)] * (2 if success else 1)
        assert [c.args[1] for c in session.rpc.await_args_list] == [
            "GetVariables",
            "CreateVariableEx",
            "GetVariables",
            *(["GetVariables"] if success else []),
        ]
        assert rows == [{"qName": "vLanguage", "qDefinition": "private"}]
        doc.do_save.assert_awaited_once()
        if success:
            assert code == 0 and not result.err
            assert json.loads(result.out) == {"status": "created"}
        else:
            assert code == 1 and not result.out
            error = json.loads(result.err)["error"].lower()
            assert "inspect" in error
            assert ("save acknowledged" in error) is (case != "save_lost")
        os.close(real_lock(endpoint))  # Released even if save, cleanup or verification failed.
    else:
        assert code == 1
        assert "error" in json.loads(result.err)
        assert not result.out
        assert not opened and not rows
        session.open_doc.assert_not_awaited()
        doc.do_save.assert_not_awaited()
