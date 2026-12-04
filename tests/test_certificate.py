import asyncio
import json
import shutil
import socket
import ssl
import subprocess
from http import HTTPStatus
from uuid import UUID

import pytest

from qlix.cli import main
from qlix.engine.certificate import _engine_url, _user_header, certificate_session
from qlix.engine.client import QlikEngineError
from qlix.engine.inspection import list_fields

APP = UUID("c39c0215-afe5-4a05-ac44-92f3880cfbe8")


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
        _engine_url(url, None)


@pytest.mark.parametrize("user", ["", "j\r\nX-Test: injected", "j; UserId=other"])
def test_reject_ambiguous_user_assertions(user):
    with pytest.raises(ValueError):
        _user_header("corp", user)


@pytest.fixture
def tls_export(tmp_path):
    pytest.importorskip("websockets.asyncio.server")
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("openssl is required for the local mutual TLS test")

    def run(*args):
        subprocess.run([openssl, *args], cwd=tmp_path, check=True, capture_output=True)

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
        (tmp_path / "extensions").write_text(extensions)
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
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(tmp_path / "server.pem", tmp_path / "server_key.pem")
    server.load_verify_locations(tmp_path / "root.pem")
    server.verify_mode = ssl.CERT_REQUIRED
    return tmp_path, server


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


async def test_direct_reload_disconnect_is_uncertain_without_retry(tls_export):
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
        await ws.close()

    async with serve(engine, "127.0.0.1", 0, ssl=tls) as server:
        port = server.sockets[0].getsockname()[1]
        async with certificate_session(
            f"wss://localhost:{port}", directory, user_directory="corp", user_id="job"
        ) as session:
            with pytest.raises(ReloadUncertainError, match="outcome is uncertain"):
                await reload_open_document(session, 7, timeout_seconds=2)
    assert methods == ["ConfigureReload", "DoReloadEx"]
