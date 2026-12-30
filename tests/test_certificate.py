import asyncio
import json
import shutil
import socket
import ssl
import subprocess
from http import HTTPStatus
from uuid import UUID

import pytest

from qlix import broker
from qlix.cli import main
from qlix.engine.certificate import (
    _tls_context,
    _user_header,
    canonical_engine_endpoint,
    certificate_session,
)
from qlix.engine.client import QlikEngineError, QlikSessionLimitError, is_not_found_error
from qlix.engine.inspection import list_fields

APP = UUID("00000000-0000-4000-8000-000000000010")


@pytest.mark.parametrize(
    "url",
    [
        "ws://engine:4747",
        "wss://engine",
        "wss://engine:4747/proxy",
        "wss://engine:4747?",
        "wss://user@engine:4747",
        "wss://engine:4747\n",
    ],
)
def test_only_explicit_direct_tls_authorities(url):
    with pytest.raises(ValueError):
        canonical_engine_endpoint(url)


@pytest.mark.parametrize("user", ["", "j\r\nX-Test: injected", "j; UserId=other"])
def test_reject_ambiguous_user_assertions(user):
    with pytest.raises(ValueError):
        _user_header("corp", user)


@pytest.fixture(scope="session")
def tls_material(tmp_path_factory):
    """Mint the CA and both key pairs once; keygen is the expensive part."""
    directory = tmp_path_factory.mktemp("tls")
    pytest.importorskip("websockets.asyncio.server")
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("openssl is required for the local mutual TLS test")

    def run(*args):
        subprocess.run([openssl, *args], cwd=directory, check=True, capture_output=True)

    run(
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-days",
        "1",
        "-subj",
        "/CN=Test CA",
        "-keyout",
        "ca.key",
        "-out",
        "root.pem",
    )
    for name in ("server", "client"):
        run(
            "req",
            "-new",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-subj",
            f"/CN={name}",
            "-keyout",
            f"{name}_key.pem",
            "-out",
            f"{name}.csr",
        )
        extensions = "subjectAltName=DNS:localhost\nextendedKeyUsage=serverAuth\n"
        if name == "client":
            extensions = "extendedKeyUsage=clientAuth\n"
        (directory / "extensions").write_text(extensions)
        run(
            "x509",
            "-req",
            "-in",
            f"{name}.csr",
            "-CA",
            "root.pem",
            "-CAkey",
            "ca.key",
            "-CAcreateserial",
            "-days",
            "1",
            "-extfile",
            "extensions",
            "-out",
            f"{name}.pem",
        )
    for name in ("root.pem", "client.pem", "client_key.pem"):
        (directory / name).chmod(0o600)
    return directory


def test_tls_context_refuses_group_readable_credentials(tls_material, tmp_path):
    directory = tmp_path / "tls"
    shutil.copytree(tls_material, directory)
    (directory / "client_key.pem").chmod(0o644)
    with pytest.raises(ValueError, match="accessible by group or others"):
        _tls_context(directory)


@pytest.fixture
def tls_export(tls_material, tmp_path, monkeypatch):
    monkeypatch.setenv("QLIX_RUNTIME_DIR", str(tmp_path / "runtime"))
    directory = tmp_path / "tls"
    shutil.copytree(tls_material, directory)
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(directory / "server.pem", directory / "server_key.pem")
    server.load_verify_locations(directory / "root.pem")
    server.verify_mode = ssl.CERT_REQUIRED
    return directory, server


@pytest.mark.parametrize("mode", ["dns", "explicit-ip", "profile"])
async def test_cli_and_app_reads_over_mutual_tls(tls_export, capsys, monkeypatch, mode):
    connect_ip = None if mode == "dns" else "127.0.0.1"
    serve = pytest.importorskip("websockets.asyncio.server").serve
    directory, tls = tls_export
    requests = []
    server_names = []
    tls.set_servername_callback(lambda _, name, _ctx: server_names.append(name))
    replies = {
        "GetDocList": {
            "qDocList": [
                {"qDocId": str(APP), "qTitle": "Test app"},
                {"qDocId": "00000000-0000-4000-8000-000000000001", "qTitle": "Other app"},
            ]
        },
        "OpenDoc": {"qReturn": {"qHandle": 7}},
        "GetTablesAndKeys": {"qtr": [{"qFields": [{"qName": "Test field"}]}]},
    }

    async def engine(ws):
        await ws.send(json.dumps({"jsonrpc": "2.0", "method": "OnConnected"}))
        async for message in ws:
            rpc = json.loads(message)
            requests.append((ws.request.path, ws.request.headers["X-Qlik-User"], rpc))
            assert ws.request.headers["Host"] == f"localhost:{port}"
            await ws.send(json.dumps({"jsonrpc": "2.0", "method": "OnChange"}))
            await ws.send(
                json.dumps({"jsonrpc": "2.0", "id": rpc["id"], "result": replies[rpc["method"]]})
            )

    # Direct mode must not use a proxy from the environment.
    monkeypatch.setenv("wss_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("no_proxy", "")
    async with serve(engine, "127.0.0.1", 0, ssl=tls) as server:
        port = server.sockets[0].getsockname()[1]
        endpoint = f"wss://localhost:{port}"
        if connect_ip is not None:
            real_getaddrinfo = socket.getaddrinfo

            def no_engine_dns(host, *args, **kwargs):
                if host in {"localhost", "wrong.invalid"}:
                    raise socket.gaierror(socket.EAI_NONAME, "Engine DNS is unavailable")
                return real_getaddrinfo(host, *args, **kwargs)

            monkeypatch.setattr(socket, "getaddrinfo", no_engine_dns)
        args = [
            "direct",
            "--engine-url",
            endpoint,
            "--cert-dir",
            str(directory),
            "--user-directory",
            "corp",
            "--user-id",
            "job",
        ]
        if mode == "profile":
            config = directory / "config" / "qlix"
            config.mkdir(parents=True)
            monkeypatch.setenv("XDG_CONFIG_HOME", str(config.parent))
            (config / "config.toml").write_text(
                f'[direct.work]\nengine_url = "{endpoint}"\nconnect_ip = "{connect_ip}"\n'
                f"cert_dir = {json.dumps(str(directory))}\n"
                'user_directory = "corp"\nuser_id = "job"\n',
                encoding="utf-8",
            )
            args = ["direct", "--profile", "work"]
        elif connect_ip is not None:
            args.extend(["--connect-ip", connect_ip])
        if mode == "profile":
            assert await asyncio.to_thread(main, [*args, "apps", "--match", "TEST", "--table"]) == 0
            assert capsys.readouterr().out.splitlines()[-1] == f"{APP}  Test app"
        else:
            assert await asyncio.to_thread(main, [*args, "apps", str(APP)]) == 0
            assert json.loads(capsys.readouterr().out) == [{"id": str(APP), "name": "Test app"}]
        async with certificate_session(
            endpoint,
            directory,
            user_directory="corp",
            user_id="job",
            app=APP,
            connect_ip=connect_ip,
        ) as session:
            assert await list_fields(session, await session.open_doc(str(APP))) == ["Test field"]
        wrong_host = "wrong.invalid" if connect_ip is not None else "127.0.0.1"
        with pytest.raises(QlikEngineError, match="verify the Engine certificate"):
            async with certificate_session(
                f"wss://{wrong_host}:{port}",
                directory,
                user_directory="corp",
                user_id="job",
                connect_ip=connect_ip,
            ):
                pytest.fail("a mismatched hostname must not connect")

    assert server_names == [
        "localhost",
        "localhost",
        wrong_host if connect_ip is not None else None,
    ]
    assert [path for path, _, _ in requests] == ["/app/", f"/app/{APP}", f"/app/{APP}"]
    assert {header for _, header, _ in requests} == {"UserDirectory=corp; UserId=job"}
    assert [(rpc["method"], rpc["handle"]) for _, _, rpc in requests] == [
        ("GetDocList", -1),
        ("OpenDoc", -1),
        ("GetTablesAndKeys", 7),
    ]


@pytest.mark.parametrize("stage", ["open", "inventory"])
async def test_direct_refusal_blocks_another_session_before_connect(tls_export, stage):
    serve = pytest.importorskip("websockets.asyncio.server").serve
    directory, tls = tls_export
    opens = []

    async def engine(ws):
        opens.append(ws.request.path)
        if stage == "inventory":
            await ws.send(json.dumps({"method": "OnConnected"}))
            assert json.loads(await ws.recv())["method"] == "OpenDoc"
        await ws.close(code=1001)

    async with serve(engine, "127.0.0.1", 0, ssl=tls) as server:
        endpoint = f"wss://localhost:{server.sockets[0].getsockname()[1]}"
        options = {"user_directory": "corp", "user_id": "job", "app": APP}
        with pytest.raises(QlikSessionLimitError):
            async with certificate_session(endpoint + "/", directory, **options) as session:
                await session.open_doc(str(APP))
        with pytest.raises(ValueError, match="cooldown"):
            async with certificate_session(endpoint, directory, **options):
                pytest.fail("opened a refused endpoint")
        with pytest.raises(ValueError, match="cooldown"):
            broker.check_session_cooldown(endpoint)  # Also gates the next direct write lease.
    assert opens == [f"/app/{APP}"]


async def test_direct_transport_does_not_follow_redirect(tls_export):
    serve = pytest.importorskip("websockets.asyncio.server").serve
    directory, tls = tls_export
    attempts = []

    def redirect(ws, request):
        attempts.append(request.path)
        response = ws.respond(HTTPStatus.FOUND, "redirect")
        response.headers["Location"] = "/other"
        return response

    async def engine(ws):
        pytest.fail("a redirected connection must not succeed")

    async with serve(engine, "127.0.0.1", 0, ssl=tls, process_request=redirect) as server:
        port = server.sockets[0].getsockname()[1]
        with pytest.raises(QlikEngineError, match="handshake failed"):
            async with certificate_session(
                f"wss://localhost:{port}", directory, user_directory="corp", user_id="job"
            ):
                pytest.fail("a redirected connection must not succeed")
    assert attempts == ["/app/"]


async def test_cli_model_reads_metadata_over_mutual_tls(tls_export, capsys):
    serve = pytest.importorskip("websockets.asyncio.server").serve
    directory, tls = tls_export
    requests = []
    replies = {
        "OpenDoc": {"qReturn": {"qHandle": 7}},
        "GetAppLayout": {
            "qLayout": {
                "qTitle": "Test app",
                "qLastReloadTime": "2026-01-02T03:04:05.000Z",
                "qHasData": True,
            }
        },
        "GetAppProperties": {"qProp": {"qHasSectionAccess": False}},
        "GetTablesAndKeys": {
            "qtr": [
                {
                    "qName": "Orders",
                    "qFields": [{"qName": "CustomerID", "qKeyType": "PRIMARY_KEY"}],
                },
                {
                    "qName": "Customers",
                    "qFields": [{"qName": "CustomerID", "qKeyType": "PRIMARY_KEY"}],
                },
            ],
            "qk": [{"qKeyFields": ["CustomerID"], "qTables": ["Orders", "Customers"]}],
        },
    }

    async def engine(ws):
        await ws.send(json.dumps({"jsonrpc": "2.0", "method": "OnConnected"}))
        async for message in ws:
            rpc = json.loads(message)
            requests.append(rpc["method"])
            await ws.send(
                json.dumps({"jsonrpc": "2.0", "id": rpc["id"], "result": replies[rpc["method"]]})
            )

    async with serve(engine, "127.0.0.1", 0, ssl=tls) as server:
        port = server.sockets[0].getsockname()[1]
        args = [
            "model",
            "--engine-url",
            f"wss://localhost:{port}",
            "--cert-dir",
            str(directory),
            "--user-directory",
            "corp",
            "--user-id",
            "job",
            "--app",
            str(APP),
        ]
        assert await asyncio.to_thread(main, args) == 0
        model = json.loads(capsys.readouterr().out)

    assert requests == ["OpenDoc", "GetAppLayout", "GetAppProperties", "GetTablesAndKeys"]
    assert model["kind"] == "qlix.model"
    assert model["app"]["id"] == str(APP)
    assert model["app"]["title"] == "Test app"
    assert model["scope"]["transport"] == "direct-certificate"
    assert model["scope"]["connection"] is None
    assert model["scope"]["rowData"] == "not_read"
    assert [row["name"] for row in model["tables"]] == ["Customers", "Orders"]
    assert model["associations"][0]["keyFields"] == ["CustomerID"]
    assert model["associations"][0]["tables"] == ["Customers", "Orders"]


def test_missing_certificate_names_the_missing_file(tmp_path, capsys):
    code = main(
        [
            "direct",
            "--engine-url",
            "wss://engine.invalid:4747",
            "--cert-dir",
            str(tmp_path),
            "--user-directory",
            "dir",
            "--user-id",
            "user",
            "apps",
        ]
    )
    assert code == 1
    error = json.loads(capsys.readouterr().err)["error"]
    assert "Certificate file is missing" in error
    assert str(tmp_path / "root.pem") in error


def test_model_rejects_mixed_connection_settings(capsys):
    code = main(["model", "--app", str(APP), "--connection", "work", "--profile", "work"])
    assert code == 1
    error = json.loads(capsys.readouterr().err)["error"]
    assert "--connection cannot be combined" in error


def test_model_requires_complete_direct_settings(capsys):
    code = main(["model", "--app", str(APP), "--connect-ip", "127.0.0.1"])
    assert code == 1
    error = json.loads(capsys.readouterr().err)["error"]
    assert "--engine-url" in error and "--cert-dir" in error


async def test_direct_reload_progress_can_arrive_before_reload_reply(tls_export):
    from qlix.engine.reload import reload_open_document

    serve = pytest.importorskip("websockets.asyncio.server").serve
    directory, tls = tls_export
    methods = []

    async def engine(ws):
        async def receive(method):
            request = json.loads(await ws.recv())
            methods.append(request["method"])
            assert request["method"] == method
            return request["id"]

        async def reply(request_id, result):
            await ws.send(json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result}))

        await ws.send(json.dumps({"method": "OnConnected"}))
        await reply(await receive("ConfigureReload"), {})
        reload_id = await receive("DoReloadEx")
        progress_id = await receive("GetProgress")
        await ws.send(json.dumps({"method": "OnProgress"}))
        await reply(progress_id, {"qFinished": False, "qErrorData": []})
        await reply(reload_id, {"qResult": {"qSuccess": True}})
        await reply(await receive("GetProgress"), {"qFinished": True, "qErrorData": []})
        await ws.wait_closed()

    observed = []
    async with serve(engine, "127.0.0.1", 0, ssl=tls) as server:
        port = server.sockets[0].getsockname()[1]
        async with certificate_session(
            f"wss://localhost:{port}", directory, user_directory="corp", user_id="job"
        ) as session:
            await reload_open_document(
                session,
                7,
                timeout_seconds=2,
                poll_seconds=0.1,
                on_progress=lambda finished, errors: observed.append((finished, errors)),
            )
    assert observed == [(False, 0), (True, 0)]
    assert methods == ["ConfigureReload", "DoReloadEx", "GetProgress", "GetProgress"]


async def test_direct_rpc_timeout_does_not_consume_the_next_reply(tls_export):
    serve = pytest.importorskip("websockets.asyncio.server").serve
    directory, tls = tls_export

    async def engine(ws):
        await ws.send(json.dumps({"method": "OnConnected"}))
        first = json.loads(await ws.recv())
        second = json.loads(await ws.recv())
        for request in (first, second):
            await ws.send(
                json.dumps({"id": request["id"], "result": {"method": request["method"]}})
            )
        await ws.wait_closed()

    async with serve(engine, "127.0.0.1", 0, ssl=tls) as server:
        port = server.sockets[0].getsockname()[1]
        async with certificate_session(
            f"wss://localhost:{port}", directory, user_directory="corp", user_id="job"
        ) as session:
            with pytest.raises(QlikEngineError, match="Timed out"):
                await session.rpc(7, "First", timeout_ms=100)
            assert await session.rpc(7, "Second", timeout_ms=1000) == {"method": "Second"}


@pytest.mark.parametrize("code", [1000, 1001])
async def test_direct_reload_disconnect_is_uncertain_without_retry(tls_export, code):
    from qlix.engine.reload import ReloadUncertainError, reload_open_document

    serve = pytest.importorskip("websockets.asyncio.server").serve
    directory, tls = tls_export
    methods = []

    async def engine(ws):
        await ws.send(json.dumps({"method": "OnConnected"}))
        configure = json.loads(await ws.recv())
        methods.append(configure["method"])
        await ws.send(json.dumps({"id": configure["id"], "result": {}}))
        reload = json.loads(await ws.recv())
        methods.append(reload["method"])
        await ws.close(code=code)

    async with serve(engine, "127.0.0.1", 0, ssl=tls) as server:
        endpoint = f"wss://localhost:{server.sockets[0].getsockname()[1]}"
        async with certificate_session(
            endpoint, directory, user_directory="corp", user_id="job"
        ) as session:
            with pytest.raises(ReloadUncertainError, match="outcome is uncertain"):
                await reload_open_document(session, 7, timeout_seconds=2)
            # Even a handled/reclassified refusal must prevent an immediate new session.
            if code == 1001:
                with pytest.raises(ValueError, match="cooldown"):
                    broker.check_session_cooldown(endpoint)
            else:
                broker.check_session_cooldown(endpoint)
    assert methods == ["ConfigureReload", "DoReloadEx"]


async def test_create_app_tls_uses_global_scope_only(tls_export):
    from websockets.asyncio.server import serve

    from qlix.app_create import create_blank_app
    from qlix.direct_config import DirectProfile
    from qlix.policy import PolicyTarget

    directory, tls = tls_export
    app_id = "00000000-0000-4000-8000-000000000001"
    requests = []

    async def engine(ws):
        await ws.send(json.dumps({"jsonrpc": "2.0", "method": "OnConnected"}))
        async for message in ws:
            request = json.loads(message)
            requests.append(
                (ws.request.path, request["handle"], request["method"], request["params"])
            )
            await ws.send(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": request["id"],
                        "result": {"qSuccess": True, "qAppId": app_id},
                    }
                )
            )

    async with serve(engine, "127.0.0.1", 0, ssl=tls) as server:
        port = server.sockets[0].getsockname()[1]
        target = PolicyTarget(
            "new",
            "direct",
            "new",
            frozenset({"create"}),
            (),
            direct=DirectProfile(f"wss://localhost:{port}", directory, "TEST", "user"),
            create_name="Synthetic app",
        )
        assert (await create_blank_app(target, directory / "policy.toml"))["appId"] == app_id
    assert requests == [("/app/", -1, "CreateApp", ["Synthetic app"])]


@pytest.mark.parametrize(
    ("committed", "acknowledged", "change"),
    [
        pytest.param(False, False, None, id="not-saved-unknown"),
        pytest.param(True, False, None, id="saved-unknown"),
        pytest.param(True, True, None, id="saved-acknowledged"),
        pytest.param(False, True, None, id="acknowledged-but-missing"),
        pytest.param(True, True, "remove", id="empty-definition-removed"),
        pytest.param(True, True, "edit", id="definition-edited"),
        pytest.param(True, True, "script", id="replaced-by-script-variable"),
        pytest.param(True, True, "unknown-lookup", id="indeterminate-second-name"),
    ],
)
async def test_variable_save_verdict_over_tls(
    tls_export, monkeypatch, capsys, committed, acknowledged, change
):
    from hashlib import sha256

    from qlix.engine.inspection import list_variables

    serve = pytest.importorskip("websockets.asyncio.server").serve
    directory, tls = tls_export
    project = directory / "project"
    project.mkdir()
    manifest = project / "Qlikfile.toml"
    manifest.write_text(
        'version = 1\n[targets.probe]\nconnection = "test"\nscript = "load.qvs"\nsheets = "sheet.yaml"\n'
        f'app = "{APP}"\n'
    )
    (project / "load.qvs").touch()
    (project / "sheet.yaml").touch()
    payload = project / "variables.json"
    values = [
        {"name": "vProbe", "definition": "PRIVATE_ORIGINAL"},
        {"name": "vUnit", "definition": ""},
    ]
    payload.write_text(json.dumps({"targetAppId": str(APP), "variables": values}))
    policy = directory / "policy.toml"
    monkeypatch.setenv("QLIX_POLICY_FILE", str(policy))
    persisted = [{"qName": "vOther", "qDefinition": "PRIVATE_UNRELATED"}]
    calls = []

    async def engine(ws):
        if len(calls) == 1 and change in {"remove", "edit", "script"}:
            # Model an external writer after acknowledgment, before the next connection.
            assert persisted[-1]["qName"] == "vUnit"
            if change == "remove":
                persisted.pop()
            elif change == "edit":
                persisted[-1]["qDefinition"] = "PRIVATE_EDIT"
            else:
                assert change == "script"
                persisted[-1]["qIsScriptCreated"] = True
        staged = [row.copy() for row in persisted]
        methods = []
        calls.append(methods)
        await ws.send(json.dumps({"method": "OnConnected"}))
        async for message in ws:
            rpc = json.loads(message)
            method = rpc["method"]
            methods.append(method)
            if method == "OpenDoc":
                assert rpc["params"] == [str(APP)]
                result = {"qReturn": {"qHandle": 7}}
            elif method == "GetVariables":
                result = {"qList": staged}
            elif method == "GetVariableByName":
                name = rpc["params"][0]
                assert name not in {row["qName"] for row in staged}
                result = (
                    {"diagnostic": "PRIVATE_LOOKUP"}
                    if change == "unknown-lookup" and name == "vUnit"
                    else {"qReturn": {"qType": None, "qHandle": None}}
                )
            elif method == "CreateVariableEx":
                (props,) = rpc["params"]
                staged.append({"qName": props["qName"], "qDefinition": props["qDefinition"]})
                result = {"qReturn": {"qHandle": 8}}
            else:
                assert method == "DoSave" and rpc["handle"] == 7
                if committed:
                    persisted[:] = staged
                result = {} if acknowledged else {"qSuccess": True, "detail": "PRIVATE_SAVE_REPLY"}
            await ws.send(json.dumps({"jsonrpc": "2.0", "id": rpc["id"], "result": result}))

    async with serve(engine, "127.0.0.1", 0, ssl=tls) as server:
        endpoint = f"wss://localhost:{server.sockets[0].getsockname()[1]}"
        policy.write_text(
            'version = 1\n[targets.probe]\nconnection = "test"\ntransport = "direct"\n'
            f'engine_url = "{endpoint}"\ncert_dir = {json.dumps(str(directory))}\n'
            f'user_directory = "TEST"\nuser_id = "job"\napps = ["{APP}"]\n'
            'capabilities = ["variable_create"]\n'
            f'variable_create_sha256 = "{sha256(payload.read_bytes()).hexdigest()}"\n'
        )
        policy.chmod(0o600)
        code = await asyncio.to_thread(
            main,
            [
                "app",
                "create-variables",
                str(manifest),
                "--target",
                "probe",
                "--payload",
                str(payload),
            ],
        )
        output = capsys.readouterr()
        async with certificate_session(
            endpoint, directory, user_directory="TEST", user_id="job", app=APP
        ) as reader:
            observed = await list_variables(reader, await reader.open_doc(str(APP)))

    expected = [{"name": "vOther", "definition": "PRIVATE_UNRELATED"}]
    assert "PRIVATE_" not in output.out + output.err
    if change == "unknown-lookup":
        assert code == 1 and not output.out, (output.out, observed, calls)
        assert observed == expected
        assert calls == [
            ["OpenDoc", "GetVariables", "GetVariableByName", "GetVariableByName"],
            ["OpenDoc", "GetVariables"],  # Independent inspection, not an automatic retry.
        ]
        return
    if committed:
        expected.extend(row.copy() for row in values)
        if change == "remove":
            expected.pop()
        elif change == "edit":
            expected[-1]["definition"] = "PRIVATE_EDIT"
        elif change == "script":
            expected[-1]["scriptCreated"] = True
    assert observed == expected  # Independent inspection, never part of the command verdict.
    if acknowledged and committed and change is None:
        assert code == 0 and json.loads(output.out) == {"status": "created"}
    else:
        assert code == 1 and not output.out, (output.out, observed)
        diagnostic = json.loads(output.err)["error"].lower()
        assert "inspect" in diagnostic
        assert ("save acknowledged" in diagnostic) is acknowledged

    writer = [
        "OpenDoc",
        "GetVariables",
        "GetVariableByName",
        "GetVariableByName",
        "CreateVariableEx",
        "CreateVariableEx",
        "GetVariables",
        "DoSave",
    ]
    read = ["OpenDoc", "GetVariables"]
    assert calls == ([writer, read, read] if acknowledged else [writer, read])


@pytest.mark.parametrize(
    "scenario",
    ["ack-without-staging", "exact-staging", "lost-first-reload-reply", "lost-frontend-reply"],
)
async def test_new_app_cli_deploys_from_blank_to_noop_and_private_export_over_tls(
    tls_export, scenario
):
    import copy
    import os
    import sys
    from hashlib import sha256
    from pathlib import Path

    serve = pytest.importorskip("websockets.asyncio.server").serve
    directory, tls = tls_export
    app = str(APP)
    project = directory / "project"
    project.mkdir()
    run = directory / "run"
    run.mkdir(mode=0o700)
    manifest = project / "Qlikfile.toml"
    manifest.write_text(
        'version = 1\n[targets.blank]\nconnection = "test"\nscript = "load.qvs"\nsheets = "sheet.yaml"\n'
        '[targets.bound]\nconnection = "test"\nscript = "load.qvs"\nsheets = "sheet.yaml"\n'
        f'app = "{app}"\n'
        '[targets.inspect]\nconnection = "test"\nscript = "load.qvs"\nsheets = "sheet.yaml"\n'
        f'app = "{app}"\n'
    )
    fixtures = Path(__file__).resolve().parents[1] / "examples"
    script = (fixtures / "synthetic-smoke.qvs").read_text()
    (project / "load.qvs").write_text(script)
    (project / "sheet.yaml").write_bytes((fixtures / "bi-as-code.yaml").read_bytes())
    policy = directory / "policy.toml"
    payload = project / "variables.json"
    payload.write_text(
        json.dumps({"targetAppId": app, "variables": [{"name": "vProbe", "definition": "1"}]})
    )
    payload_pin = sha256(payload.read_bytes()).hexdigest()
    create_variables = ("create-variables", "--target", "bound", "--payload", str(payload))
    requests = []
    connections = 0
    created = False
    persisted_script = ""
    syntax_inputs = []
    persisted_reload = False
    refuse_setup = False
    edit_during_frontend_inventory = False
    claim = directory / "policy.toml.creation/blank.first-reload.json"
    reload_journal = run / "reload/journal.json"
    reload_wait_displayed = asyncio.Event()
    reload_in_engine, probe_done = asyncio.Event(), asyncio.Event()
    persisted_objects = {}
    persisted_parents = {}
    persisted_variables = {"vQlxExportFixture": "314159"}
    stamp = "2026-01-02T03:04:05.000Z"

    async def engine(ws):
        nonlocal connections, created, persisted_script, persisted_reload
        nonlocal persisted_objects, persisted_parents
        connections += 1
        opened = False
        pending_script = persisted_script
        temporary_script = (
            "// PRIVATE_DEFAULT: unchanged until SetScript actually stages the candidate"
        )
        pending_reload = persisted_reload
        listings = {}
        objects = copy.deepcopy(persisted_objects)
        parents = persisted_parents.copy()
        variables = persisted_variables.copy()
        handles = {}

        def object_handle(key):
            value = next((h for h, obj_id in handles.items() if obj_id == key), None)
            if value is None:
                value = 20 + len(handles)
                handles[value] = key
            return value

        await ws.send(json.dumps({"jsonrpc": "2.0", "method": "OnConnected"}))
        async for message in ws:
            request = json.loads(message)
            method, handle, params = (request[key] for key in ("method", "handle", "params"))
            requests.append((method, handle))
            result = {}
            if method == "CreateApp":
                assert not created and handle == -1 and ws.request.path == "/app/"
                assert params == ["Synthetic bootstrap"]
                created = True
                result = {"qSuccess": True, "qAppId": app}
            elif method == "OpenDoc":
                assert created and params == [app] and ws.request.path == f"/app/{app}"
                opened = True
                result = {"qReturn": {"qHandle": 7}}
            elif method == "CreateSessionApp":
                assert not opened
                result = {"qReturn": {"qHandle": 9, "qGenericId": "SessionApp_syntax"}}
            elif method == "CheckScriptSyntax":
                assert handle == 9 and not opened
                # Both scripts are clean; record which text the parser actually received.
                syntax_inputs.append(temporary_script)
                result = {"qErrors": []}
            elif method == "GetScript":
                assert (opened and handle == 7) or (not opened and handle == 9)
                result = {"qScript": pending_script if opened else temporary_script}
            elif method == "SetScript":
                assert params == [script]
                if handle == 7:
                    assert opened and not pending_reload
                    pending_script = params[0]
                else:
                    assert handle == 9 and not opened
                    if scenario != "ack-without-staging":
                        temporary_script = params[0]
                    # Return the normal empty acknowledgment even when staging was ignored.
            elif method == "DoSave":
                assert opened and handle == 7
                persisted_script, persisted_reload = pending_script, pending_reload
                persisted_objects, persisted_parents = copy.deepcopy(objects), parents.copy()
                persisted_variables.update(variables)
            elif method == "GetAppLayout":
                # Mirrors live Qlik Sense: a never-reloaded app omits the data flags.
                result = {
                    "qLayout": (
                        {"qHasData": True, "qIsOpenedWithoutData": False, "qLastReloadTime": stamp}
                        if pending_reload
                        else {}
                    )
                }
            elif method == "GetTablesAndKeys" and not pending_reload:
                assert opened and handle == 7
                result = {"qtr": [], "qk": []}
            elif method == "ConfigureReload":
                assert opened and handle == -1 and pending_script == script
                if refuse_setup:
                    await ws.send(json.dumps({"id": request["id"], "error": {"code": 15}}))
                    continue
            elif method == "DoReloadEx":
                assert handle == 7 and not pending_reload and persisted_script == script
                assert json.loads(claim.read_bytes())["status"] == "attempted"
                assert json.loads(reload_journal.read_bytes())["stage"] == "reload_attempted"
                state = json.loads((run / "run.json").read_bytes())
                assert (state["phase"], state["status"]) == ("reload", "started")
                if scenario == "lost-first-reload-reply":
                    await ws.close(code=1011)
                    return
                # Hold the reply while a competing CLI requests the same endpoint.
                reload_in_engine.set()
                await asyncio.wait_for(
                    asyncio.gather(reload_wait_displayed.wait(), probe_done.wait()), timeout=10
                )
                pending_reload = True
                result = {"qResult": {"qSuccess": True}}
            elif method == "GetProgress":
                assert pending_reload
                result = {"qFinished": True, "qErrorData": []}
            elif method == "GetField":
                assert pending_reload and params == ["SmokeValue"]
                result = {"qReturn": {"qHandle": 12}}
            elif method == "GetVariables":
                assert opened and handle == 7
                assert params == [
                    {
                        "qType": "variable",
                        "qShowReserved": False,
                        "qShowConfig": False,
                        "qShowSession": False,
                    }
                ]
                result = {"qList": [{"qName": n, "qDefinition": d} for n, d in variables.items()]}
            elif method == "GetVariableByName":
                assert opened and handle == 7 and params == ["vProbe"]
                result = {
                    "qReturn": {"qHandle": 15}
                    if params[0] in variables
                    else {"qType": None, "qHandle": None}
                }
            elif method == "CreateVariableEx":
                assert opened and handle == 7 and "vProbe" not in variables
                (props,) = params
                assert (props["qName"], props["qDefinition"]) == ("vProbe", "1")
                variables[props["qName"]] = props["qDefinition"]
                result = {"qReturn": {"qHandle": 15}}
            elif method == "GetBookmarks":
                assert opened and handle == 7
                assert params == [{"qTypes": ["bookmark"], "qIncludePatches": False}]
                result = {
                    "qList": [
                        {
                            "qInfo": {"qId": "fixture", "qType": "bookmark"},
                            "qMeta": {"title": "Synthetic bookmark"},
                        }
                    ]
                }
            elif method == "GetAllInfos":
                assert persisted_reload
                if edit_during_frontend_inventory:
                    # An unrelated script edit; the loaded field and object inventories stay the same.
                    pending_script = persisted_script = "// PRIVATE_EXTERNAL_EDIT"
                result = {
                    "qInfos": [
                        p["qInfo"] for p in objects.values() if p["qInfo"]["qType"] != "measure"
                    ]
                }
            elif method == "GetObjects":
                result = {
                    "qList": [
                        {"qInfo": p["qInfo"]}
                        for p in objects.values()
                        if p["qInfo"]["qType"] in params[0]["qTypes"]
                    ]
                }
            elif method in {"GetObject", "GetMeasure"}:
                assert params[0] in objects
                result = {"qReturn": {"qHandle": object_handle(params[0])}}
            elif method == "GetProperties":
                result = {"qProp": objects[handles[handle]]}
            elif method == "GetChildInfos":
                result = {
                    "qInfos": [
                        objects[key]["qInfo"]
                        for key, parent in parents.items()
                        if parent == handles[handle]
                    ]
                }
            elif method in {"CreateMeasure", "CreateObject", "CreateChild"}:
                assert opened and pending_reload
                props = params[0]
                key = props["qInfo"]["qId"]
                assert key not in objects
                objects[key] = props
                if method == "CreateMeasure" and scenario == "lost-frontend-reply":
                    # The peer received the mutation. Check its write-ahead evidence before closing.
                    intent = json.loads((run / "frontend/journal.json").read_bytes())
                    assert intent["attempts"] == [
                        {"id": key, "kind": "measure", "action": "create", "status": "attempted"}
                    ]
                    assert (run / "frontend/backup.json").is_file()
                    assert json.loads((run / "run.json").read_bytes())["status"] == "started"
                    await ws.close(code=1011)
                    return
                if method == "CreateChild":
                    parent = handles[handle]
                    parents[key] = parent
                    objects[parent] = params[1]
                result = {"qReturn": {"qHandle": object_handle(key), "qGenericId": key}}
            elif method == "SetProperties":
                key = handles[handle]
                assert key == params[0]["qInfo"]["qId"]
                objects[key] = params[0]
            elif method == "CreateSessionObject":
                kind = params[0]["qInfo"]["qType"]
                session_handle = 10 if kind == "FrontendMasterInventory" else 11
                listings[session_handle] = kind
                result = {
                    "qReturn": {
                        "qHandle": session_handle,
                        "qGenericId": f"session-{session_handle}",
                    }
                }
            elif method == "GetLayout":
                if handle in handles:
                    result = {"qLayout": {"qInfo": objects[handles[handle]]["qInfo"]}}
                elif listings[handle] == "FrontendMasterInventory":
                    result = {
                        "qLayout": {
                            key: {"qItems": []}
                            for key in ("qDimensionList", "qMeasureList", "qAppObjectList")
                        }
                    }
                else:
                    assert listings[handle] == "QlikCtlFieldInventory"
                    result = {"qLayout": {"qFieldList": {"qItems": [{"qName": "SmokeValue"}]}}}
                if handle in listings:
                    result["qLayout"]["qInfo"] = {"qId": f"session-{handle}"}
                if listings.get(handle) == "FrontendMasterInventory":
                    result["qLayout"]["qMeasureList"]["qItems"] = [
                        {"qInfo": p["qInfo"]}
                        for p in objects.values()
                        if p["qInfo"]["qType"] == "measure"
                    ]
            elif method == "DestroySessionObject":
                assert handle == 7 and params[0].startswith("session-")
                del listings[int(params[0].removeprefix("session-"))]
                result = {"qSuccess": True}
            else:
                pytest.fail(f"Unexpected RPC: {method}")
            await ws.send(json.dumps({"id": request["id"], "result": result}))

    env = dict(
        os.environ, QLIX_POLICY_FILE=str(policy), QLIX_RUNTIME_DIR=str(directory / "runtime")
    )

    async def cli(*args, expected=0, phase=None):
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "qlix.cli",
            "app",
            args[0],
            str(manifest),
            *args[1:],
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        prefix = b""
        try:
            async with asyncio.timeout(20):
                if phase == "reload":
                    assert process.stderr is not None
                    prefix = await process.stderr.readuntil(
                        b"Waiting for the Engine reload result\n"
                    )
                    reload_wait_displayed.set()
                out, err = await process.communicate()
        finally:
            if process.returncode is None:
                process.kill()
                await process.communicate()
        if phase:
            messages = (prefix + err).decode().splitlines()
            assert messages[-1].endswith(f"Verified {phase} phase; saved")
            milestone = {
                "script": "Save acknowledged; reopening the app to verify the script",
                "reload": "Engine reload: finished; checking result (reported errors: 0)",
                "frontend": "Reopen check passed; ownership baseline written",
            }[phase]
            assert any(line.endswith(milestone) for line in messages[:-1])
        assert process.returncode == expected, (out, err)
        return json.loads(out if expected == 0 else err)

    async def apply(phase, plan_name, plan_hash, *, expected=0):
        return await cli(
            "apply",
            "--target",
            "bound",
            "--phase",
            phase,
            "--review-plan",
            str(directory / plan_name),
            "--confirm-plan",
            plan_hash,
            "--run-dir",
            str(run),
            "--progress",
            "plain" if expected == 0 else "never",
            expected=expected,
            phase=phase if expected == 0 else None,
        )

    async with serve(engine, "127.0.0.1", 0, ssl=tls) as server:
        endpoint = f"wss://localhost:{server.sockets[0].getsockname()[1]}"
        settings = (
            f'transport = "direct"\nconnection = "test"\nengine_url = "{endpoint}"\n'
            f'cert_dir = "{directory}"\nuser_directory = "TEST"\nuser_id = "user"\n'
        )
        policy.write_text(
            "version = 1\n[targets.blank]\n"
            + settings
            + 'apps = []\ncapabilities = ["create"]\ncreate_name = "Synthetic bootstrap"\n'
        )
        assert (await cli("create", "--target", "blank", "--confirm-name", "Synthetic bootstrap"))[
            "appId"
        ] == app
        with policy.open("a") as sink:
            sink.write(
                "\n[targets.bound]\n" + settings + f'apps = ["{app}"]\n'
                'capabilities = ["read", "script_save", "reload", "frontend_apply", "variable_create"]\n'
                f'variable_create_sha256 = "{payload_pin}"\n'
            )
        before = await cli("plan", "--target", "bound", "--output", str(directory / "script.json"))
        assert before["phases"]["script"] == "changed"
        if scenario == "ack-without-staging":
            start = len(requests)
            report = await apply("script", "script.json", before["planHash"], expected=1)
            assert "PRIVATE_" not in json.dumps(report)
            assert requests[start:] == [
                ("CreateSessionApp", -1),
                ("SetScript", 9),
                ("GetScript", 9),
            ]
            assert persisted_script == ""
            assert not (run / "script/journal.json").exists()
            return
        assert (await apply("script", "script.json", before["planHash"]))["status"] == "verified"
        assert syntax_inputs == [script]
        boot = await cli(
            "plan",
            "--target",
            "bound",
            "--first-reload-from",
            "blank",
            "--output",
            str(directory / "reload.json"),
        )
        assert boot["phases"]["reload"] == "first_reload"
        predecessor = (run / "run.json").read_bytes()
        start = len(requests)
        if scenario == "lost-first-reload-reply":
            failed = await apply("reload", "reload.json", boot["planHash"], expected=1)
            assert "uncertain" in failed["error"]
            assert requests[start:].count(("DoReloadEx", 7)) == 1
            assert ("DoSave", 7) not in requests[start:] and not persisted_reload
            assert json.loads(reload_journal.read_bytes())["stage"] == "reload_attempted"
            assert json.loads(claim.read_bytes())["status"] == "attempted"
            before_retry = connections
            retry = await apply("reload", "reload.json", boot["planHash"], expected=2)
            assert "already attempted" in retry["error"] and connections == before_retry
            return
        # A refusal from the separate setup RPC is not a lost reload reply.
        refuse_setup = True
        await apply("reload", "reload.json", boot["planHash"], expected=1)
        assert requests[start:][-1] == ("ConfigureReload", -1)
        assert not {("DoReloadEx", 7), ("DoSave", 7)}.intersection(requests[start:])
        assert not claim.exists(), (requests[start:], json.loads(claim.read_bytes()))
        assert not (run / "reload").exists()
        assert (run / "run.json").read_bytes() == predecessor
        refuse_setup = False
        # Explicit new invocation with the same receipt, run directory and review.
        reloading = asyncio.create_task(apply("reload", "reload.json", boot["planHash"]))
        try:
            await asyncio.wait_for(reload_in_engine.wait(), timeout=10)
            before_probe = connections
            refused = await cli(*create_variables, expected=1)
            assert "busy" in refused["error"]
            assert connections == before_probe  # No second TLS session, let alone a write.
        finally:
            probe_done.set()
            reload_report = await reloading
        assert reload_report["status"] == "verified"
        after = await cli("plan", "--target", "bound", "--output", str(directory / "frontend.json"))
        assert after["phases"]["frontend"] == "reviewable"
        writes = {
            "CreateDimension",
            "CreateMeasure",
            "CreateObject",
            "CreateChild",
            "SetProperties",
            "DoSave",
        }
        if scenario == "lost-frontend-reply":
            start = len(requests)
            await apply("frontend", "frontend.json", after["planHash"], expected=1)
            assert [method for method, _ in requests[start:] if method in writes] == [
                "CreateMeasure"
            ]
            failed = json.loads((run / "frontend/journal.json").read_bytes())
            assert failed["status"] == "failed" and not failed["saveAttempted"]
            assert [a["status"] for a in failed["attempts"]] == ["attempted"]
            assert not (run / "frontend/baseline.json").exists()
            before_retry = connections
            retry = await apply("frontend", "frontend.json", after["planHash"], expected=2)
            assert "not verified" in retry["error"] and connections == before_retry
            return
        predecessor = (run / "run.json").read_bytes()
        edit_during_frontend_inventory = True
        start = len(requests)
        rejected = await apply("frontend", "frontend.json", after["planHash"], expected=2)
        assert "PRIVATE_" not in json.dumps(rejected)
        assert [method for method, _ in requests[start:] if method in writes] == []
        assert (run / "run.json").read_bytes() == predecessor and not (run / "frontend").exists()
        assert persisted_script == "// PRIVATE_EXTERNAL_EDIT"
        # Restore the reviewed fixture externally; the refused CLI must not do this itself.
        persisted_script = script
        edit_during_frontend_inventory = False
        start = len(requests)
        assert (await apply("frontend", "frontend.json", after["planHash"]))["status"] == "verified"
        methods = [method for method, _ in requests[start:]]
        assert [m for m in methods if m in writes] == [
            "CreateMeasure",
            "CreateObject",
            "CreateChild",
            "DoSave",
        ]
        assert all(
            methods[i - 2 : i] == ["GetScript", "GetAppLayout"]
            for i, method in enumerate(methods)
            if method in writes
        )
        replay = await cli(
            "plan",
            "--target",
            "bound",
            "--baseline",
            str(run / "frontend/baseline.json"),
            "--output",
            str(directory / "noop.json"),
        )
        assert replay["status"] == "no_changes_observed" and replay["phases"]["frontend"] == "noop"
        assert await cli(*create_variables) == {"status": "created"}
        with policy.open("a") as sink:
            sink.write(
                "\n[targets.inspect]\n" + settings + f'apps = ["{app}"]\ncapabilities = ["read"]\n'
            )
        exported = directory / "export.json"
        start = len(requests)
        assert (
            await cli(
                "export",
                "--target",
                "inspect",
                "--output",
                str(exported),
                "--include-variables",
                "--include-bookmarks",
            )
        )["appId"] == app
        assert {method for method, _ in requests[start:]} == {
            "OpenDoc",
            "GetAllInfos",
            "GetObjects",
            "GetObject",
            "GetProperties",
            "GetChildInfos",
            "CreateSessionObject",
            "GetLayout",
            "DestroySessionObject",
            "GetMeasure",
            "GetVariables",
            "GetBookmarks",
        }
        assert exported.stat().st_mode & 0o777 == 0o600
        bundle = json.loads(exported.read_bytes())
        assert bundle["target"]["appId"] == app
        assert len(bundle["snapshot"]["sheets"]) == len(bundle["library"]["masters"]) == 1
        assert bundle["variables"] == [
            {"name": "vProbe", "definition": "1"},
            {"name": "vQlxExportFixture", "definition": "314159"},
        ]
        assert bundle["bookmarks"] == [{"id": "fixture", "title": "Synthetic bookmark"}]
        assert bundle["scope"]["publishedAndCommunityCoverage"] == "not_verified"

        assert (
            "already attempted"
            in (
                await cli(
                    "plan",
                    "--target",
                    "bound",
                    "--first-reload-from",
                    "blank",
                    "--output",
                    str(directory / "replay.json"),
                    expected=1,
                )
            )["error"]
        )
    mutations = {"CreateApp", "DoReloadEx", "DoSave", "CreateVariableEx"}
    assert [item for item in requests if item[0] in mutations] == [
        ("CreateApp", -1),
        ("DoSave", 7),
        ("DoReloadEx", 7),
        ("DoSave", 7),
        ("DoSave", 7),
        ("CreateVariableEx", 7),
        ("DoSave", 7),
    ]


async def test_direct_transport_accepts_a_reply_larger_than_one_mib(tls_export):
    serve = pytest.importorskip("websockets.asyncio.server").serve
    directory, tls = tls_export
    payload = "x" * (2 * 1024 * 1024)  # 2 MiB, twice websockets' default ceiling

    async def engine(ws):
        await ws.send(json.dumps({"method": "OnConnected"}))
        request = json.loads(await ws.recv())
        assert request["method"] == "GetScript"
        await ws.send(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": request["id"],
                    "result": {"qReturn": {"qScript": payload}},
                }
            )
        )

    async with serve(engine, "127.0.0.1", 0, ssl=tls) as server:
        endpoint = f"wss://localhost:{server.sockets[0].getsockname()[1]}"
        async with certificate_session(
            endpoint, directory, user_directory="corp", user_id="job"
        ) as session:
            from qlix.engine.load_script import get_script

            script = await get_script(session, -1)
    assert len(script) == len(payload)


async def test_direct_transport_preserves_the_engine_error_message(tls_export):
    serve = pytest.importorskip("websockets.asyncio.server").serve
    directory, tls = tls_export

    async def engine(ws):
        await ws.send(json.dumps({"method": "OnConnected"}))
        request = json.loads(await ws.recv())
        await ws.send(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": request["id"],
                    "error": {
                        "code": 27,
                        "message": "LOCERR_GENERIC_OBJECT_NOT_FOUND",
                        "parameters": ["secret-live-field"],
                    },
                }
            )
        )

    async with serve(engine, "127.0.0.1", 0, ssl=tls) as server:
        endpoint = f"wss://localhost:{server.sockets[0].getsockname()[1]}"
        async with certificate_session(
            endpoint, directory, user_directory="corp", user_id="job"
        ) as session:
            from qlix.engine.load_script import get_script

            with pytest.raises(QlikEngineError) as raised:
                await get_script(session, 7)

    message = str(raised.value)
    assert message == (
        "GetScript failed: Qlik Engine RPC error (code 27): LOCERR_GENERIC_OBJECT_NOT_FOUND"
    )
    # Server-supplied parameters never reach the printable message.
    assert "secret-live-field" not in message
    assert "secret-live-field" in (raised.value.detail or "")
    # The diagnostic is now recognisable, which is the point of the change.
    assert is_not_found_error(raised.value, method="GetScript") is True
