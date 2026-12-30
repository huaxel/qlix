import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from qlix import app_create
from qlix.cli import main
from qlix.policy import PolicyError, TargetRequest, resolve_creation_target, resolve_target

APP = "00000000-0000-4000-8000-000000000001"


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    manifest = root / "Qlikfile.toml"
    manifest.write_text(
        'version = 1\n[targets.sandbox]\nconnection = "sandbox"\nscript = "load.qvs"\nsheets = "sheet.yaml"\n'
    )
    (root / "load.qvs").touch()
    (root / "sheet.yaml").touch()
    certs = tmp_path / "certs"
    certs.mkdir()
    for key in ("root.pem", "client.pem", "client_key.pem"):
        (certs / key).touch()
        (certs / key).chmod(0o600)
    policy = tmp_path / "policy.toml"
    policy.write_text(
        'version = 1\n[targets.sandbox]\ntransport = "direct"\nconnection = "sandbox"\n'
        'capabilities = ["create"]\napps = []\ncreate_name = "Smoke app"\n'
        'engine_url = "wss://engine.invalid:4747"\nuser_directory = "TEST"\nuser_id = "who"\n'
        f'cert_dir = "{certs}"\n'
    )
    monkeypatch.setenv("QLIX_POLICY_FILE", str(policy))
    return manifest, policy


def test_create_only_policy_cannot_open_an_existing_app(project):
    manifest, _ = project
    request = TargetRequest("sandbox", "sandbox")
    with pytest.raises(PolicyError, match="cannot open or update"):
        resolve_target(request, manifest_path=manifest)
    with pytest.raises(PolicyError, match="no manifest app UUID"):
        resolve_creation_target(TargetRequest("sandbox", "sandbox", APP), manifest_path=manifest)


def test_create_confirmation_refuses_before_connecting(project, monkeypatch, capsys):
    manifest, _ = project
    monkeypatch.setattr(app_create, "certificate_session", lambda *a, **k: pytest.fail("connected"))
    assert (
        main(["app", "create", str(manifest), "--target", "sandbox", "--confirm-name", "Different"])
        == 1
    )
    assert "exact app name" in capsys.readouterr().err


@pytest.mark.parametrize(
    "reply", [{"qSuccess": True, "qAppId": APP}, {"qSuccess": False}, OSError("lost reply")]
)
async def test_create_journals_before_rpc_and_never_replays(project, monkeypatch, reply):
    manifest, policy = project
    path, target = resolve_creation_target(
        TargetRequest("sandbox", "sandbox"), manifest_path=manifest
    )
    receipt = Path(f"{policy}.creation/sandbox.json")
    requests = []

    async def rpc(*request):
        requests.append(request)
        assert json.loads(receipt.read_bytes())["status"] == "attempted"
        await asyncio.sleep(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    @asynccontextmanager
    async def connect(*args, **kwargs):
        assert "app" not in kwargs  # Global scope, never OpenDoc.
        yield SimpleNamespace(rpc=rpc)

    monkeypatch.setattr(app_create, "certificate_session", connect)
    results = await asyncio.gather(
        app_create.create_blank_app(target, path),
        app_create.create_blank_app(target, path),
        return_exceptions=True,
    )
    assert requests == [(-1, "CreateApp", ["Smoke app"])]
    final = json.loads(receipt.read_bytes())
    assert receipt.stat().st_mode & 0o777 == 0o600
    if isinstance(reply, dict) and reply["qSuccess"]:
        assert final["status"] == "acknowledged" and final["appId"] == APP
        assert sum(isinstance(item, dict) for item in results) == 1
        losers = [item for item in results if not isinstance(item, dict)]
        assert all("already attempted" in str(item) for item in losers)
    else:
        assert final["status"] == "attempted" and "appId" not in final
        assert any("outcome uncertain" in str(item) for item in results)
    with pytest.raises(ValueError, match="already attempted"):
        await app_create.create_blank_app(target, path)
