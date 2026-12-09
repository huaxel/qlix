import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from qlix import variable_create as vc
from qlix.cli import main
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


@pytest.mark.parametrize("case", ["exists", "unacknowledged", "mismatch", "success"])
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
                {"name": "b", "definition": "2" if case != "mismatch" else "3"},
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
    "case", ["approved", "changed", "read_only", "wrong_app", "multiple_apps", "invalid_digest"]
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
    monkeypatch.chdir(root)
    session = AsyncMock()
    create = AsyncMock()
    opened = []

    @asynccontextmanager
    async def direct(target, operation):
        opened.append((str(target.app_id), operation, target.variable_create_sha256))
        yield session

    monkeypatch.setattr(vc, "open_direct_session", direct)
    monkeypatch.setattr(vc, "create", create)
    code = main(["app", "create-variables", "--target", "smoke", "--payload", str(payload)])
    result = capsys.readouterr()
    assert "private" not in result.out + result.err
    if case == "approved":
        assert code == 0, result.err
        assert json.loads(result.out) == {"status": "created"}
        assert not result.err
        assert opened == [(app_id, vc.VARIABLE_CREATE, digest)]
        session.open_doc.assert_awaited_once_with(app_id)
        create.assert_awaited_once_with(
            session, session.open_doc.return_value, {"vLanguage": "private"}
        )
    else:
        assert code == 1
        assert "error" in json.loads(result.err)
        assert not result.out
        assert not opened
        session.open_doc.assert_not_awaited()
        create.assert_not_awaited()
