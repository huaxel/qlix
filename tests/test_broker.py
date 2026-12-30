"""Exercise the real subprocess/socket lifecycle without a browser or credentials."""

import asyncio
import concurrent.futures
import contextlib
import errno
import hashlib
import io
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from qlix import broker

CLI = [sys.executable, "-m", "qlix.cli"]
PACKAGE = Path(__file__).resolve().parents[1] / "src/qlix"

FAKE = """
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import json
import os
from .real_client import Document, QlikApiError, QlikEngineError, QlikSessionLimitError, browser_page, end_proxy_session, engine_session, save_document, valid_base_url, write_private_json

class FakePage:
    def __init__(self):
        self._handlers = {}
    def on(self, event, cb):
        self._handlers[event] = cb
    def emit_close(self):
        cb = self._handlers.get('close')
        if cb:
            cb()

@asynccontextmanager
async def _browser_page(url):
    home = Path(os.environ['HOME'])
    if os.environ.get('FAKE_FAIL_LOGIN'):
        raise RuntimeError('browser window closed before Hub\\nsecret line 2')
    if os.environ.get('FAKE_BLOCK_LOGIN'):
        (home / 'login-started').touch()
        await asyncio.Event().wait()
    with (home / 'logins').open('a') as f:
        f.write('login\\n')
    page = FakePage()
    async def close_when_requested():
        while not (home / 'close-page').exists():
            await asyncio.sleep(0.01)
        page.emit_close()
    close_task = asyncio.create_task(close_when_requested())
    try:
        yield page
    finally:
        close_task.cancel()
        if os.environ.get('FAKE_EMIT_CLOSE_ON_CLEANUP'):
            page.emit_close()
        if os.environ.get('FAKE_HANG_CLEANUP'):
            (home / 'cleanup-started').touch()
            await asyncio.Event().wait()
        if (home / 'rpc-started').exists() and not (home / 'engine-closed').exists():
            (home / 'browser-closed-too-early').touch()
        with (home / 'cleanups').open('a') as f:
            f.write('cleanup\\n')

async def qrs_json(page, url):
    if url.endswith('/qrs/app'):
        return [{'id': '00000000-0000-0000-0000-000000000001', 'name': 'demo'}]
    if '/qrs/app/object/full?filter=' in url:
        return []
    raise AssertionError('unrecognized QRS endpoint')

class FakeMeasure:
    def __init__(self, properties):
        self.properties = properties
    async def get_properties(self):
        return self.properties
    async def get_layout(self):
        return {'qInfo': self.properties['qInfo']}
    async def get_child_infos(self):
        return []

class BrowserEngineTransport:
    def __init__(self, *args, **kw):
        pass

class EngineSession:
    def __init__(self, transport, url):
        self.route = url.rsplit('/', 1)[-1]
        self.opened = False
        self.seeded = []
        self.measures = {}
    async def connect(self):
        (Path(os.environ['HOME']) / 'active-socket').touch(exist_ok=False)
    async def close(self):
        (Path(os.environ['HOME']) / 'active-socket').unlink()
        if os.environ.get('FAKE_BLOCK_RPC'):
            (Path(os.environ['HOME']) / 'engine-closed').touch()
    async def open_doc(self, app):
        assert not self.opened
        self.opened = True
        self.app_id = self.handle = app
        return self
    async def check_expression(self, expression):
        error = 'private Engine diagnostic for 42' if os.environ.get('FAKE_REJECT_EXPRESSION') and expression == '42' else ''
        return {'qErrorMsg': error, 'qBadFieldNames': [], 'qDangerousFieldNames': []}
    async def variable_exists(self, name):
        return False
    async def field_exists(self, name):
        return False
    async def bookmark_exists(self, name):
        return False
    async def list_objects(self):
        if os.environ.get('FAKE_FRONTEND_INVENTORY') == 'inconsistent':
            item = {'qInfo': {'qId': 'private-live-object', 'qType': 'sheet'}}
            return [item, item]
        if os.environ.get('FAKE_EXPORT_BOOKMARK'):
            return [{'qInfo': {'qId': 'book', 'qType': 'bookmark'}},
                    {'qInfo': {'qId': 'pilot__sheet__existing', 'qType': 'sheet'}}]
        return []
    async def get_object(self, key):
        if key == 'pilot__sheet__existing':
            return FakeMeasure({
                'qInfo': {'qId': key, 'qType': 'sheet'},
                'qMetaDef': {'title': 'Existing', 'description': ''},
                'columns': 24, 'rows': 12, 'cells': [],
                'qChildListDef': {'qData': {'title': '/title'}},
                'unmanagedProperty': 'private observed default',
            })
        assert key == 'book'
        return FakeMeasure({
            'qInfo': {'qId': key, 'qType': 'bookmark'},
            'qBookmark': {'qStateData': ['private selection']},
        })
    async def list_master_ids(self):
        return {'dimension': [], 'measure': list(self.measures)}
    async def get_app_layout(self):
        return {'qTitle': 'demo app', 'qLastReloadTime': '2026-01-02T03:04:05Z', 'qHasData': True}
    async def get_app_properties(self):
        return {'qHasSectionAccess': False}
    async def get_tables_and_keys(self):
        return {
            'qtr': [
                {'qName': 'Customers', 'qFields': [{'qName': 'CustomerID', 'qKeyType': 'PRIMARY_KEY'}]},
                {'qName': 'Orders', 'qFields': [
                    {'qName': 'CustomerID', 'qKeyType': 'PRIMARY_KEY'},
                    {'qName': 'demo'},
                ]},
            ],
            'qk': [{'qKeyFields': ['CustomerID'], 'qTables': ['Customers', 'Orders']}],
        }
    async def create_library_measure(self, properties):
        key = properties['qInfo']['qId']
        assert key not in self.measures
        self.measures[key] = properties
        return key
    async def get_measure(self, key):
        return FakeMeasure(self.measures[key])
    async def do_save(self):
        assert os.environ.get('FAKE_FRONTEND_SAVE')
        path = Path(os.environ['HOME']) / 'saved-measures.json'
        with path.open('x') as out:
            json.dump(self.measures, out)
    async def create_session_object(self, properties):
        assert 'qFieldListDef' in properties
        return self
    async def destroy_session_object(self, obj):
        assert obj is self
        if os.environ.get('FAKE_FRONTEND_INVENTORY') == 'session-limit':
            raise QlikEngineError('cleanup on a refused session')
    async def get_layout(self):
        if os.environ.get('FAKE_FRONTEND_INVENTORY') == 'session-limit':
            raise QlikSessionLimitError('private inventory detail')
        if os.environ.get('FAKE_FRONTEND_INVENTORY') == 'incomplete':
            return {}
        field = 'private-live-field' if os.environ.get('FAKE_FRONTEND_INVENTORY') == 'drift' else 'demo'
        return {'qFieldList': {'qItems': [{'qName': field}]}}
    async def rpc(self, h, m, *args):
        if m == 'GetDocList':
            if os.environ.get('FAKE_TERMINAL_UNAVAILABLE'):
                from qlix.engine.terminal_page import TerminalPageUnavailableError
                raise TerminalPageUnavailableError('terminal-browser evaluation failed')
            if os.environ.get('FAKE_CDP_UNAVAILABLE'):
                from qlix.engine.chrome_cdp import CdpPageUnavailableError
                raise CdpPageUnavailableError('Chrome CDP connection closed.')
            if os.environ.get('FAKE_SESSION_LIMIT'):
                raise QlikSessionLimitError('session limit reached (code 1001)')
            if os.environ.get('FAKE_BLOCK_THEN_SESSION_LIMIT'):
                home = Path(os.environ['HOME'])
                (home / 'rpc-started').touch()
                while not (home / 'release-rpc').exists():
                    await asyncio.sleep(0.01)
                raise QlikSessionLimitError('session limit reached (code 1001)')
            if os.environ.get('FAKE_BLOCK_RPC'):
                home = Path(os.environ['HOME'])
                (home / 'rpc-started').touch()
                while not (home / 'release-rpc').exists():
                    await asyncio.sleep(0.01)
                if (home / 'cleanups').exists():
                    raise RuntimeError('browser closed before the RPC finished')
            return {
                'qDocList': [
                    {'qDocId': 'b-id', 'qTitle': 'Zeta'},
                    {'qDocId': 'a-id', 'qDocName': 'alpha'},
                ]
            }
        if m == 'EngineVersion' and h == -1:
            assert not self.opened
            return {'qVersion': {'qComponentVersion': '12.2.0'}}
        if m == 'GetFunctions' and h == -1:
            assert not self.opened
            return {'qFunctions': [{'qName': 'fAbs', 'qGroup': 'NUM', 'qSignature': 'num fAbs (x)'}]}
        if m == 'CreateSessionApp' and h == -1:
            assert not self.opened
            return {'qReturn': {'qHandle': 7, 'qGenericId': 'SessionApp_fake'}}
        if m == 'CreateVariableEx' and h == 7:
            assert not self.opened
            assert args[0][0]['qDefinition'] == '0'
            self.seeded.append(args[0][0]['qName'])
            return {'qReturn': {'qHandle': 8}}
        if m == 'SetScript' and h == 7:
            self.script = args[0][0]
            return {}
        if m == 'GetScript' and h == 7 and not self.opened:
            return {'qReturn': {'qScript': self.script}}
        if m == 'CheckScriptSyntax' and h == 7:
            if self.script == 'anchored':
                assert self.route == '00000000-0000-0000-0000-000000000002'
                assert self.seeded == ['vParserDefault']
            position = {'qTabIx': 0, 'qLineInTab': 2, 'qColInLine': 4, 'qTextPos': 9,
                        'qErrLen': 3, 'qErrorString': 'do not print this'}
            return {'qResult': {'qErrors': [position] if self.script.startswith('bad') else []}}
        if self.opened and os.environ.get('FAKE_SCRIPT_SAVE'):
            assert h == self.handle
            path = Path(os.environ['HOME']) / 'saved-script'
            if m == 'GetScript':
                script = getattr(self, 'script', None)
                return {'qScript': path.read_bytes().decode() if script is None else script}
            if m == 'SetScript':
                self.script = args[0][0]
                return {}
            if m == 'DoSave':
                if os.environ.get('FAKE_BLOCK_SAVE'):
                    (path.parent / 'save-started').touch()
                    while not (path.parent / 'release-save').exists():
                        await asyncio.sleep(0.01)
                path.write_bytes(self.script.encode())
                return {}
        if m == 'GetScript':
            return {'qReturn': {'qScript': 'LET test = 1;'}}
        if m == 'GetObjects':
            return {'qList': [{'qInfo': {'qId': h}, 'qMeta': None}]}
        if m == 'GetVariables':
            return {'qList': [{'qName': 'vFake', 'qDefinition': '1', 'qIsScriptCreated': True}]}
        if m == 'GetTablesAndKeys':
            return {'qtr': [{'qFields': [{'qName': 'demo'}]}]}
        raise AssertionError(m)
"""


def make_env(tmp, **extra):
    p = Path(tmp)
    package = p / "qlix"
    shutil.copytree(PACKAGE, package, dirs_exist_ok=True)
    (package / "engine/client.py").rename(package / "engine/real_client.py")
    (package / "engine/client.py").write_text(FAKE)
    runtime = p / "runtime"
    runtime.mkdir(mode=0o700, exist_ok=True)
    return dict(
        os.environ,
        HOME=tmp,
        PYTHONPATH=tmp,
        QLIX_RUNTIME_DIR=str(runtime),
        XDG_CONFIG_HOME=tmp + "/config",
        XDG_STATE_HOME=tmp + "/state",
        QLIK_CONNECTION="work",
        LD_LIBRARY_PATH=os.environ.get("LD_LIBRARY_PATH") or "/nonexistent",
        **extra,
    )


class BrokerSocketErrors(unittest.TestCase):
    def test_listener_closes_between_connect_and_send(self):
        with (
            patch.object(broker, "root", return_value=Path("unused")),
            patch.object(broker.socket, "socket") as socket_factory,
        ):
            client = socket_factory.return_value.__enter__.return_value
            client.sendall.side_effect = OSError(errno.ENOTCONN, "Socket is not connected")
            with self.assertRaises(ConnectionError):
                broker.ask("work", op="status")
            client.connect.assert_called_once()
            client.sendall.assert_called_once()

    def test_syntax_dependent_requests_do_not_fall_back_to_an_older_broker(self):
        # The old peer dispatches by top-level op. It must not be sent even one
        # executable legacy request, including if it would otherwise report success.
        cases = [
            ({"op": "check_script", "text": "PRIVATE_CANDIDATE"}, "readback.*reconnect"),
            (
                {"op": "script_checked_plan_basis", "text": "PRIVATE_CANDIDATE"},
                "readback.*reconnect",
            ),
            ({"op": "check_script_for_target", "text": "PRIVATE_CANDIDATE"}, "readback.*reconnect"),
            ({"op": "script_plan_for_target", "text": ""}, "readback.*reconnect"),
            ({"op": "apply_script", "script": "PRIVATE_CANDIDATE"}, "readback.*reconnect"),
            ({"op": "apply_frontend", "spec": "PRIVATE_SPEC"}, "frontend apply.*reconnect"),
            ({"op": "script_plan_for_target", "app": "sample"}, None),
            ({"op": "script_plan_basis", "app": "sample"}, None),
            ({"op": "inspect", "app": "sample"}, None),
            ({"op": "status"}, None),
        ]
        for request, expected_error in cases:
            with (
                self.subTest(request=request["op"], expected_error=expected_error),
                patch.object(broker, "root", return_value=Path("unused")),
                patch.object(broker.socket, "socket") as socket_factory,
            ):
                client = socket_factory.return_value.__enter__.return_value
                handled = []

                def legacy_reply(*_, client=client, handled=handled):
                    packet = json.loads(client.sendall.call_args.args[0])
                    if not isinstance(packet.get("op"), str):
                        return b'{"error":"invalid request"}\n'
                    handled.append(packet)
                    return b'{"result":"legacy result"}\n'

                client.makefile.return_value.__enter__.return_value.readline.side_effect = (
                    legacy_reply
                )
                if expected_error is not None:
                    with self.assertRaisesRegex(ValueError, expected_error) as failure:
                        broker.ask("work", **request)
                    self.assertNotIn("PRIVATE_", str(failure.exception))
                    self.assertEqual(handled, [])
                else:
                    self.assertEqual(broker.ask("work", **request), "legacy result")
                    self.assertEqual(handled, [request])
                client.connect.assert_called_once()
                client.sendall.assert_called_once()

    def test_unacknowledged_readback_result_is_not_success_and_is_never_replayed(self):
        # The receiver may already have saved. Neither a legacy success body nor
        # a non-boolean or mismatched marker licenses success or a second call.
        cases = [
            (
                {"op": "apply_script", "script": "PRIVATE_CANDIDATE"},
                "readback",
                (
                    {},
                    {"scriptReadbackV1": False},
                    {"scriptReadbackV1": 1},
                    {"frontendApplyV1": True},
                ),
            ),
            (
                {"op": "apply_frontend", "spec": "PRIVATE_SPEC"},
                "frontend apply",
                (
                    {},
                    {"frontendApplyV1": False},
                    {"frontendApplyV1": 1},
                    {"scriptReadbackV1": True},
                ),
            ),
        ]
        for request, expected_error, markers in cases:
            for marker in markers:
                with (
                    self.subTest(op=request["op"], marker=marker),
                    patch.object(broker, "root", return_value=Path("unused")),
                    patch.object(broker.socket, "socket") as socket_factory,
                ):
                    client = socket_factory.return_value.__enter__.return_value
                    reply = {
                        "result": {"status": "verified", "private": "PRIVATE_DETAIL"},
                        **marker,
                    }
                    client.makefile.return_value.__enter__.return_value.readline.return_value = (
                        json.dumps(reply).encode() + b"\n"
                    )
                    with self.assertRaisesRegex(ConnectionError, expected_error) as failure:
                        broker.ask("work", **request)
                    self.assertNotIn("PRIVATE_", str(failure.exception))
                    client.connect.assert_called_once()
                    client.sendall.assert_called_once()

    def test_scoped_app_reads_refuse_oversized_and_truncated_replies(self):
        for request in (
            {"op": "export_app"},
            {"op": "adopt_app"},
            {"op": "check_script_for_target", "text": "sample"},
            {"op": "script_plan_for_target", "text": "sample"},
        ):
            for raw, error in ((b"1" * 9, ValueError), (b'{"r":1}', ConnectionError)):
                with (
                    self.subTest(op=request["op"], raw=raw),
                    patch.object(broker, "root", return_value=Path("unused")),
                    patch.object(broker, "MAX_APP_READ_REPLY_BYTES", 8),
                    patch.object(broker.socket, "socket") as socket_factory,
                ):
                    client = socket_factory.return_value.__enter__.return_value
                    file = client.makefile.return_value.__enter__.return_value
                    file.readline.return_value = raw
                    with self.assertRaises(error):
                        broker.ask("work", **request)
                    file.readline.assert_called_once_with(9)


class ExistingNameSelection(unittest.TestCase):
    """A held name may be reused only when `start` can rule out another endpoint."""

    URL = "https://qlik.example.invalid/proxy"

    @contextlib.contextmanager
    def _held_name(self, tmp, status):
        # A running broker holds the name lease; replies are the only evidence
        # `start` has, and connection status carries no Chrome CDP endpoint.
        env = {"QLIX_RUNTIME_DIR": tmp}
        fd = broker.lock(Path(tmp) / "default.lock")
        requested: list[dict[str, object]] = []
        launched: list[list[str]] = []

        def reply(_name, **request):
            requested.append(request)
            return status

        def fail_spawn(cmd, **_kwargs):
            launched.append(cmd)
            raise AssertionError("started a broker child")

        try:
            with (
                patch.dict(os.environ, env),
                patch.object(broker, "ask", reply),
                patch.object(broker.subprocess, "Popen", fail_spawn),
            ):
                yield requested, launched
        finally:
            os.close(fd)

    def _ready(self, backend):
        return {
            "name": "default",
            "url": self.URL,
            "pid": 4321,
            "state": "ready",
            "backend": backend,
        }

    def test_start_refuses_a_chrome_cdp_name_it_cannot_identify(self):
        selected = "ws://127.0.0.1:9666/devtools/browser/selected"
        with tempfile.TemporaryDirectory() as tmp:
            with self._held_name(tmp, self._ready("chrome-cdp")) as (requested, launched):
                with self.assertRaises(ValueError) as raised:
                    broker.start("default", self.URL, backend="chrome-cdp", chrome_cdp_url=selected)
        message = str(raised.exception)
        self.assertIn("chrome-cdp", message)
        self.assertIn("without --backend", message)
        self.assertIn("disconnect", message)
        self.assertEqual([request["op"] for request in requested], ["status"])
        self.assertEqual(launched, [])

    def test_start_still_reuses_a_ready_name_without_a_selected_endpoint(self):
        for status, options in (
            (self._ready("chrome-cdp"), {"backend": "chrome-cdp"}),
            (self._ready("playwright"), {}),
        ):
            with self.subTest(backend=status["backend"]), tempfile.TemporaryDirectory() as tmp:
                with self._held_name(tmp, status) as (_requested, launched):
                    reused = broker.start("default", self.URL, **options)
                self.assertEqual(reused, status)
                self.assertEqual(launched, [])


class BackendDependencyPreflight(unittest.TestCase):
    """A missing optional extra must fail here, not as a broker stuck signing in."""

    URL = "https://qlik.example.invalid/proxy"

    def _start(self, backend, missing):
        def available(name):
            return name != missing

        def fail_spawn(_cmd, **_kwargs):
            raise AssertionError("spawned a broker child")

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {"QLIX_RUNTIME_DIR": tmp}),
            patch.object(broker, "_module_available", available),
            patch.object(broker.subprocess, "Popen", fail_spawn),
            self.assertRaises(ValueError) as raised,
        ):
            broker.start("default", self.URL, backend=backend)
        return str(raised.exception)

    def test_chrome_cdp_refuses_a_qlix_without_websockets(self):
        message = self._start("chrome-cdp", "websockets")
        self.assertIn("'chrome-cdp' needs the optional dependency websockets", message)
        self.assertIn("qlix[direct]", message)
        self.assertIn("--backend terminal-browser", message)

    def test_playwright_refuses_a_qlix_without_playwright(self):
        message = self._start("playwright", "playwright")
        self.assertIn("'playwright' needs the optional dependency playwright", message)
        self.assertIn("qlix[browser]", message)
        self.assertIn("--backend terminal-browser", message)


class ShutdownKnobValidation(unittest.TestCase):
    """A malformed shutdown knob must refuse before any work, as one clean line.

    Reading it later, inside the shutdown path, raised there and skipped the graded
    Engine cleanup the value guards; reading it as a Timer argument left a traceback
    in the private log the client points at.
    """

    def _child(self, **env):
        with tempfile.TemporaryDirectory() as tmp:
            # Start from a clean pair so an ambient knob in a developer's shell
            # cannot decide the outcome of the test.
            base = {
                key: value
                for key, value in os.environ.items()
                if key not in {"QLIX_SHUTDOWN_DEADLINE", "QLIX_SHUTDOWN_GRACE"}
            }
            done = subprocess.run(
                [sys.executable, "-m", "qlix.broker", "work", "https://x.invalid/proxy", "5"],
                env={
                    **base,
                    "QLIX_RUNTIME_DIR": tmp,
                    "PYTHONPATH": str(Path(__file__).parents[1] / "src"),
                    **env,
                },
                capture_output=True,
                text=True,
                timeout=30,
            )
            # Nothing may have been created: the refusal precedes the lock and socket.
            created = sorted(p.name for p in Path(tmp).iterdir())
        return done, created

    def test_a_malformed_deadline_is_one_line_not_a_traceback(self):
        done, created = self._child(QLIX_SHUTDOWN_DEADLINE="abc")
        self.assertEqual(done.returncode, 1)
        self.assertIn("qlix broker: QLIX_SHUTDOWN_DEADLINE must be a positive number", done.stderr)
        self.assertNotIn("Traceback", done.stderr)
        self.assertEqual(created, [])

    def test_a_deadline_at_or_above_the_lease_wait_is_refused(self):
        done, created = self._child(QLIX_SHUTDOWN_DEADLINE="25")
        self.assertEqual(done.returncode, 1)
        self.assertIn("must be greater than 0 and less than 20", done.stderr)
        self.assertNotIn("Traceback", done.stderr)
        self.assertEqual(created, [])

    def test_a_malformed_grace_is_refused_before_the_broker_starts(self):
        done, created = self._child(QLIX_SHUTDOWN_GRACE="0")
        self.assertEqual(done.returncode, 1)
        self.assertIn("qlix broker: QLIX_SHUTDOWN_GRACE must be greater than 0", done.stderr)
        self.assertNotIn("Traceback", done.stderr)
        self.assertEqual(created, [])

    def test_the_client_refuses_a_bad_knob_before_taking_a_lock_or_lease(self):
        """The child check is a backstop; the operator should read the setting's name.

        Without this the parent takes the lock and the endpoint lease and reports
        "broker exited during startup; see private log", which names a file rather
        than the typo.
        """
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(
                os.environ,
                {
                    "QLIX_RUNTIME_DIR": tmp,
                    "QLIX_SHUTDOWN_DEADLINE": "25",
                    "QLIX_SHUTDOWN_GRACE": "",
                },
            ):
                with self.assertRaises(ValueError) as raised:
                    broker.start("default", "https://qlik.example.invalid/proxy")
            created = sorted(p.name for p in Path(tmp).iterdir())
        self.assertIn(
            "QLIX_SHUTDOWN_DEADLINE must be greater than 0 and less than 20", str(raised.exception)
        )
        self.assertEqual(created, [])


class Lifecycle(unittest.TestCase):
    def _call(self, env, *args, ok=True, timeout=30):
        r = subprocess.run(
            [*CLI, *args],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        self.assertEqual(r.returncode == 0, ok, f"stdout={r.stdout!r} stderr={r.stderr!r}")
        return json.loads(r.stdout if ok else r.stderr)

    def test_two_terminals(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            env = make_env(tmp)
            url = "https://example.invalid/proxy"
            try:
                with concurrent.futures.ThreadPoolExecutor(2) as pool:
                    statuses = list(
                        pool.map(
                            lambda _: self._call(env, "connect", "work", "--url", url),
                            range(2),
                        )
                    )
                self.assertEqual(statuses[0]["pid"], statuses[1]["pid"])
                ready = self._call(
                    env, "connect", "work", "--url", "https://EXAMPLE.INVALID:443/proxy/", "--wait"
                )
                self.assertEqual(ready["state"], "ready")
                self.assertEqual((p / "logins").read_text(), "login\n")
                self.assertEqual(
                    self._call(env, "apps"),
                    [{"id": "a-id", "name": "alpha"}, {"id": "b-id", "name": "Zeta"}],
                )
                self.assertEqual(
                    self._call(env, "apps", "--source", "qrs"),
                    [
                        {"id": "00000000-0000-0000-0000-000000000001", "name": "demo"},
                    ],
                )
                self._call(env, "connect", "alias", "--url", url, ok=False)
                self._call(env, "connect", "work", "--url", "https://other.invalid", ok=False)
                for i in [1, 2]:
                    app = f"00000000-0000-0000-0000-{i:012}"
                    self._call(env, "use", app, "--context", str(i))
                for i in [1, 2]:
                    self.assertEqual(
                        self._call(env, "sheets", "--context", str(i))[0],
                        {"id": f"00000000-0000-0000-0000-{i:012}", "title": None},
                    )
                self.assertEqual(self._call(env, "fields", "--context", "1"), ["demo"])
                model = self._call(env, "model", "--app", app)
                self.assertEqual(model["kind"], "qlix.model")
                self.assertEqual(model["app"]["id"], app)
                self.assertEqual(model["scope"]["transport"], "broker")
                self.assertEqual(model["scope"]["connection"], "work")
                self.assertEqual(model["scope"]["rowData"], "not_read")
                self.assertEqual([row["name"] for row in model["tables"]], ["Customers", "Orders"])
                self.assertEqual(model["associations"][0]["tables"], ["Customers", "Orders"])
                inventory = self._call(env, "inventory", "--app", app)
                self.assertEqual(inventory["kind"], "qlix.app-inventory")
                self.assertEqual(inventory["app"], {"id": app})
                self.assertEqual(inventory["scope"]["transport"], "broker")
                self.assertEqual(inventory["scope"]["connection"], "work")
                self.assertEqual(inventory["scope"]["rowData"], "not_read")
                self.assertEqual(
                    inventory["counts"],
                    {"sheets": 1, "dimensions": 0, "measures": 0, "variables": 1},
                )
                self.assertEqual(
                    inventory["variables"],
                    [{"name": "vFake", "definition": "1", "scriptCreated": True}],
                )
                self.assertEqual(
                    self._call(env, "script-hash", "--app", app),
                    {"appId": app, "sha256": hashlib.sha256(b"LET test = 1;").hexdigest()},
                )
                masters = p / "qrs-masters.json"
                self.assertEqual(
                    self._call(env, "masters", "--app", app, "--output", str(masters))["masters"], 0
                )
                self.assertEqual(masters.stat().st_mode & 0o777, 0o600)
                self.assertTrue(json.loads(masters.read_text())["masterLibraryComplete"])
                output = p / "inspection"
                inspected = self._call(env, "inspect", "--app", app, "--output-dir", str(output))
                self.assertEqual(inspected["inspectionConflicts"], 0)
                snapshot = output / "app.json"
                library = output / "library.json"
                self.assertEqual(json.loads(snapshot.read_text())["modelFields"], ["demo"])
                self.assertEqual(snapshot.stat().st_mode & 0o777, 0o600)
                self.assertEqual(output.stat().st_mode & 0o777, 0o700)
                state = json.loads((output / "state.json").read_text())
                self.assertEqual(set(state) >= {"objects", "masters", "modelFields"}, True)
                self.assertEqual((output / "state.json").stat().st_mode & 0o777, 0o600)
                self._call(env, "inspect", "--app", app, "--output-dir", str(output), ok=False)
                spec = str(PACKAGE.parents[1] / "examples/synthetic-smoke.yaml")
                self.assertTrue(
                    self._call(env, "dsl", "validate-expressions", spec, "--app", app)["valid"]
                )
                script = p / "script.qvs"
                text = b"LET test = 1;\r\n"
                script.write_bytes(text)
                plan_path = p / "script-plan.json"
                self.assertEqual(
                    self._call(
                        env, "script", "plan", str(script), "--app", app, "--output", str(plan_path)
                    )["status"],
                    "changed",  # The fake Engine script is identical except for CRLF.
                )
                plan = json.loads(plan_path.read_text())
                self.assertEqual(plan["target"], {"appId": app, "endpoint": url})
                self.assertEqual(
                    plan["observedScriptSha256"], hashlib.sha256(b"LET test = 1;").hexdigest()
                )
                self.assertEqual(
                    plan["candidateScriptSha256"],
                    hashlib.sha256(b"LET test = 1;\n").hexdigest(),
                )
                self.assertEqual(
                    self._call(env, "script", "check", str(script)),
                    {
                        "valid": True,
                        "errorCount": 0,
                        "scriptSha256": hashlib.sha256(text).hexdigest(),
                    },
                )
                script.write_bytes(b"anchored")
                self.assertEqual(
                    self._call(
                        env,
                        "script",
                        "check",
                        str(script),
                        "--anchor-app",
                        app,
                        "--seed-zero",
                        "vParserDefault",
                    )["seededVariableCount"],
                    1,
                )
                script.write_bytes(b"bad")
                failed = subprocess.run(
                    [*CLI, "script", "check", str(script)],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                self.assertEqual(failed.returncode, 1)
                rejected = json.loads(failed.stdout)
                self.assertEqual(rejected["errorCount"], 1)
                self.assertEqual(rejected["syntaxLocations"][0]["qLineInTab"], 2)
                self.assertNotIn("do not print this", failed.stdout + failed.stderr)
                self._call(
                    env,
                    "dsl",
                    "plan",
                    spec,
                    "--app",
                    app,
                    "--snapshot",
                    str(snapshot),
                    "--library",
                    str(library),
                )
                for bad_url in (
                    "http://example.invalid",
                    "https://example.invalid:abc/proxy",
                    "https://example.invalid/proxy/hub",
                    "https://example.invalid/proxy/sense/app/123",
                    "https://user@example.invalid/proxy",
                    "https://example.invalid/proxy?x=1",
                ):
                    self._call(env, "connect", "bad", "--url", bad_url, ok=False)
            finally:
                res = self._call(env, "disconnect", "work")
                self.assertTrue(res["stopped"])
            self.assertEqual(self._call(env, "connections"), [])
            self.assertEqual((p / "cleanups").read_text(), "cleanup\n")
            # Immediate reconnect after disconnect succeeds cleanly.
            status = self._call(env, "connect", "work", "--url", url, "--wait")
            self.assertEqual(status["state"], "ready")
            self._call(env, "disconnect", "work")
            self.assertEqual(self._call(env, "connections"), [])

    def _wait_until(self, predicate):
        deadline = time.monotonic() + 10
        while not predicate():
            if time.monotonic() >= deadline:
                self.fail("timed out waiting for broker test condition")
            time.sleep(0.02)

    def test_status_and_sigterm_drain_active_rpc(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            env = make_env(tmp, FAKE_BLOCK_RPC="1")
            url = "https://example.invalid/proxy"
            status = self._call(env, "connect", "work", "--url", url, "--wait")
            pid = status["pid"]
            try:
                with concurrent.futures.ThreadPoolExecutor(1) as pool:
                    fut = pool.submit(self._call, env, "apps")
                    try:
                        self._wait_until((p / "rpc-started").exists)
                        self.assertEqual(self._call(env, "connections")[0]["state"], "ready")
                        os.kill(pid, signal.SIGTERM)
                        error = self._call(env, "apps", ok=False)
                        self.assertIn("disconnecting", error["error"])
                        self.assertFalse((p / "cleanups").exists())
                    finally:
                        (p / "release-rpc").touch()
                    self.assertEqual(len(fut.result()), 2)
                self._wait_until(lambda: not self._call(env, "connections"))
                self.assertTrue((p / "engine-closed").exists())
                self.assertEqual((p / "cleanups").read_text(), "cleanup\n")
            finally:
                if self._call(env, "connections"):
                    self._call(env, "disconnect", "work")

    def test_session_limit_during_shutdown_still_records_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            env = make_env(tmp, FAKE_BLOCK_THEN_SESSION_LIMIT="1")
            url = "https://example.invalid/proxy"
            status = self._call(env, "connect", "work", "--url", url, "--wait")
            pid = status["pid"]
            try:
                with concurrent.futures.ThreadPoolExecutor(1) as pool:
                    fut = pool.submit(self._call, env, "apps", ok=False)
                    try:
                        self._wait_until((p / "rpc-started").exists)
                        os.kill(pid, signal.SIGTERM)
                    finally:
                        (p / "release-rpc").touch()
                    error = fut.result()
                self.assertIn("QlikSessionLimitError", error["error"])
                self._wait_until(lambda: not self._call(env, "connections"))
                self.assertEqual(len(list((p / "runtime").glob("*.session-limit"))), 1)
                sign_ins = self._call(env, "sign-ins")
                self.assertEqual(len(sign_ins["session_limit_events"]), 1)
            finally:
                if self._call(env, "connections"):
                    self._call(env, "disconnect", "work")

    def test_read_socket_reuse_switch_and_transient_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            env = make_env(tmp)
            a = "00000000-0000-0000-0000-000000000001"
            b = "00000000-0000-0000-0000-000000000002"
            source = p / "valid.qvs"
            source.write_text("LET test = 1;")

            def status(opens, cached):
                (row,) = self._call(env, "connections")
                self.assertEqual(row["engine_socket_opens"], opens)
                self.assertEqual(row["engine_session_cached"], cached)
                self.assertEqual((p / "active-socket").exists(), cached)

            try:
                self._call(
                    env, "connect", "work", "--url", "https://example.invalid/proxy", "--wait"
                )
                status(0, False)
                self._call(env, "sheets", "--app", a)
                self._call(env, "fields", "--app", a)
                self._call(env, "script-hash", "--app", a)
                status(1, True)
                self._call(env, "sheets", "--app", b)
                status(2, True)
                self._call(env, "script", "check", str(source), "--anchor-app", b)
                status(3, False)
                self._call(env, "sheets", "--app", b)
                status(4, True)
            finally:
                if self._call(env, "connections"):
                    self.assertTrue(self._call(env, "disconnect", "work")["stopped"])
            self.assertFalse((p / "active-socket").exists())

    def test_disconnect_cancels_overdue_rpc(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            env = make_env(tmp, FAKE_BLOCK_RPC="1", QLIX_SHUTDOWN_GRACE="0.1")
            url = "https://example.invalid/proxy"
            self._call(env, "connect", "work", "--url", url, "--wait")
            try:
                with concurrent.futures.ThreadPoolExecutor(1) as pool:
                    client = pool.submit(self._call, env, "apps", ok=False)
                    self._wait_until((p / "rpc-started").exists)
                    self.assertTrue(self._call(env, "disconnect", "work")["stopped"])
                    self.assertIn("cancelled during broker shutdown", client.result()["error"])
                self.assertTrue((p / "engine-closed").exists())
                self.assertFalse((p / "browser-closed-too-early").exists())
                self.assertEqual((p / "cleanups").read_text(), "cleanup\n")
            finally:
                if self._call(env, "connections"):
                    self._call(env, "disconnect", "work")

    def test_stalled_browser_cleanup_does_not_hold_broker_lease(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            env = make_env(tmp, FAKE_HANG_CLEANUP="1", QLIX_SHUTDOWN_DEADLINE="0.5")
            url = "https://example.invalid/proxy"
            before = self._call(env, "connect", "work", "--url", url, "--wait")
            stopped = self._call(env, "disconnect", "work", timeout=25)
            self.assertTrue(stopped["stopped"])
            self.assertTrue((p / "cleanup-started").exists())
            self.assertFalse((p / "cleanups").exists())
            self.assertEqual(self._call(env, "connections"), [])
            del env["FAKE_HANG_CLEANUP"]
            try:
                after = self._call(env, "connect", "work", "--url", url, "--wait")
                self.assertNotEqual(before["pid"], after["pid"])
            finally:
                if self._call(env, "connections"):
                    self.assertTrue(self._call(env, "disconnect", "work")["stopped"])

    def test_disconnect_cancels_pending_sign_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            env = make_env(tmp, FAKE_BLOCK_LOGIN="1")
            url = "https://example.invalid/proxy"
            try:
                status = self._call(env, "connect", "work", "--url", url)
                self.assertEqual(status["state"], "signing-in")
                self._wait_until((p / "login-started").exists)
                error = self._call(
                    env, "connect", "work", "--url", url, "--wait", "--timeout", "0.1", ok=False
                )
                self.assertIn("timed out waiting", error["error"])
                with socket.socket(socket.AF_UNIX) as client:
                    client.settimeout(3)
                    client.connect(str(p / "runtime/work.sock"))
                    client.shutdown(socket.SHUT_WR)
                    self.assertEqual(client.recv(1), b"")
                self.assertTrue(self._call(env, "disconnect", "work")["stopped"])
                self.assertEqual(self._call(env, "connections"), [])
                self.assertFalse((p / "logins").exists())
            finally:
                if self._call(env, "connections"):
                    self._call(env, "disconnect", "work")

    def test_browser_close_exits_broker(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            env = make_env(tmp)
            url = "https://example.invalid/proxy"
            try:
                self._call(env, "connect", "work", "--url", url, "--wait")
                (p / "close-page").touch()
                self._wait_until(lambda: not self._call(env, "connections"))
                self.assertEqual((p / "cleanups").read_text(), "cleanup\n")
            finally:
                if self._call(env, "connections"):
                    self._call(env, "disconnect", "work")

    def test_login_failure_and_session_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = make_env(tmp, FAKE_FAIL_LOGIN="1")
            url = "https://example.invalid/proxy"
            try:
                err = self._call(env, "connect", "work", "--url", url, "--wait", ok=False)
                self.assertIn("sign-in-failed", err["error"])
                self.assertIn("browser window closed before Hub", err["error"])
                self.assertNotIn("secret line 2", err["error"])
            finally:
                if self._call(env, "connections"):
                    self._call(env, "disconnect", "work")

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            env = make_env(tmp, FAKE_SESSION_LIMIT="1", FAKE_EMIT_CLOSE_ON_CLEANUP="1")
            url = "https://example.invalid/proxy"
            try:
                before = self._call(env, "connect", "work", "--url", url, "--wait")
                err = self._call(env, "apps", ok=False)
                self.assertIn("QlikSessionLimitError", err["error"])
                self.assertEqual(self._call(env, "connections")[0]["state"], "session-limit")
                # Proxy session / browser must be released immediately on session-limit.
                self._wait_until(lambda: (p / "cleanups").exists())
                self.assertEqual((p / "cleanups").read_text(), "cleanup\n")
                err2 = self._call(env, "apps", ok=False)
                self.assertIn("session-limit", err2["error"])
                error = self._call(env, "reconnect", "work", "--wait", ok=False)
                self.assertIn("session-limit cooldown", error["error"])
                self.assertEqual(self._call(env, "connections")[0]["pid"], before["pid"])
                self.assertTrue(self._call(env, "disconnect", "work")["stopped"])
                error = self._call(env, "connect", "alias", "--url", url, "--wait", ok=False)
                self.assertIn("session-limit cooldown", error["error"])
                self.assertEqual((p / "logins").read_text(), "login\n")
                (marker,) = (p / "runtime").glob("*.session-limit")
                past = time.time() - 301
                os.utime(marker, (past, past))
                env_ok = dict(env)
                del env_ok["FAKE_SESSION_LIMIT"]
                after = self._call(env_ok, "connect", "work", "--url", url, "--wait")
                self.assertEqual(after["state"], "ready")
                self.assertNotEqual(before["pid"], after["pid"])
                self.assertEqual(len(self._call(env_ok, "apps")), 2)
            finally:
                if self._call(env, "connections"):
                    self._call(env, "disconnect", "work")

    def test_idle_timeout_and_disconnect_all(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            env = make_env(tmp)
            url = "https://example.invalid/proxy"
            status = self._call(
                env, "connect", "work", "--url", url, "--wait", "--idle-timeout", "0.25"
            )
            self.assertEqual(status["idle_timeout"], 0.25)
            self.assertIn("idle_seconds", status)
            self._wait_until(lambda: not self._call(env, "connections"))
            self.assertEqual((p / "cleanups").read_text(), "cleanup\n")

            # disconnect --all stops active brokers and removes stale sockets.
            self._call(env, "connect", "work", "--url", url, "--wait")
            self._call(env, "connect", "other", "--url", "https://other.invalid/proxy", "--wait")
            stale = p / "runtime/stale.sock"
            stale.touch()
            try:
                self.assertEqual(
                    sorted(row["name"] for row in self._call(env, "connections")),
                    ["other", "work"],
                )
                res = self._call(env, "disconnect", "--all")
                self.assertEqual(
                    sorted(r["disconnecting"] for r in res["disconnected"]),
                    ["other", "work"],
                )
                self.assertTrue(all(r["stopped"] for r in res["disconnected"]))
                self.assertEqual(res["cleaned"], ["stale"])
                self.assertFalse(stale.exists())
                self.assertEqual(self._call(env, "connections"), [])
            finally:
                for row in self._call(env, "connections"):
                    self._call(env, "disconnect", row["name"])

    def test_reconnect_validates_options_before_disconnecting(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = make_env(tmp)
            url = "https://example.invalid/proxy"
            before = self._call(env, "connect", "work", "--url", url, "--wait")
            try:
                err_idle = self._call(env, "reconnect", "work", "--idle-timeout", "-1", ok=False)
                self.assertIn("non-negative", err_idle["error"])
                err_tb = self._call(
                    env, "reconnect", "work", "--backend", "terminal-browser", ok=False
                )
                self.assertIn("--browser and --target are required", err_tb["error"])
                (still_live,) = self._call(env, "connections")
                self.assertEqual(still_live["pid"], before["pid"])
                self.assertEqual(still_live["state"], "ready")
            finally:
                if self._call(env, "connections"):
                    self._call(env, "disconnect", "work")

    def test_cli_error_messages(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = make_env(tmp)
            err = self._call(env, "apps", ok=False)
            self.assertIn("no active connection named 'work'", err["error"])
            err_use = self._call(env, "use", "00000000-0000-0000-0000-000000000001", ok=False)
            self.assertIn("--context", err_use["error"])
            self.assertNotIn("--app", err_use["error"])
            err_timeout = self._call(
                env,
                "connect",
                "work",
                "--url",
                "https://example.invalid",
                "--timeout",
                "nan",
                ok=False,
            )
            self.assertIn("finite and positive", err_timeout["error"])
            err_idle = self._call(
                env,
                "connect",
                "work",
                "--url",
                "https://example.invalid",
                "--idle-timeout",
                "-1",
                ok=False,
            )
            self.assertIn("non-negative", err_idle["error"])
            err_disc = self._call(env, "disconnect", ok=False)
            self.assertIn("--all", err_disc["error"])
            err_disc_both = self._call(env, "disconnect", "work", "--all", ok=False)
            self.assertIn("not both", err_disc_both["error"])
            err_reconn = self._call(env, "reconnect", "work", ok=False)
            self.assertIn("no active connection", err_reconn["error"])
            err_tb_flag = self._call(
                env,
                "connect",
                "work",
                "--url",
                "https://example.invalid",
                "--browser",
                "123-1",
                ok=False,
            )
            self.assertIn("--backend terminal-browser", err_tb_flag["error"])
            err_tb_missing = self._call(
                env,
                "connect",
                "work",
                "--url",
                "https://example.invalid",
                "--backend",
                "terminal-browser",
                ok=False,
            )
            self.assertIn("--browser and --target are required", err_tb_missing["error"])

    def _install_fake_terminal_browser(self, tmp):
        bin_dir = Path(tmp) / "bin"
        bin_dir.mkdir(exist_ok=True)
        exe = bin_dir / "terminal-browser"
        exe.write_text(
            "#!" + sys.executable + "\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "payload = sys.stdin.read()\n"
            "if 'fail-tb' in sys.argv:\n"
            "    sys.exit(1)\n"
            "value = 'https://example.invalid'\n"
            "if 'method: \"DELETE\"' in payload:\n"
            "    home = Path(os.environ['HOME'])\n"
            "    assert not (home / 'active-socket').exists()\n"
            "    with (home / 'proxy-logouts').open('a') as log:\n"
            "        log.write('logout\\n')\n"
            "    value = int(os.environ.get('FAKE_LOGOUT_STATUS', '204'))\n"
            "print(json.dumps({'success': True, 'data': {'result': {'__qlikCtlOk': True, 'value': value}}}))\n"
        )
        exe.chmod(0o755)
        return str(bin_dir)

    def test_terminal_browser_backend_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = self._install_fake_terminal_browser(tmp)
            env = make_env(tmp, PATH=bin_dir + os.pathsep + os.environ.get("PATH", ""))
            url = "https://example.invalid/proxy"
            target = "A" * 32
            try:
                status = self._call(
                    env,
                    "connect",
                    "work",
                    "--url",
                    url,
                    "--wait",
                    "--backend",
                    "terminal-browser",
                    "--browser",
                    "123-1",
                    "--target",
                    target,
                )
                self.assertEqual(status["state"], "ready")
                self.assertEqual(status["backend"], "terminal-browser")
                self.assertEqual(status["browser"], "123-1")
                self.assertEqual(status["target"], target)
                self.assertEqual(len(self._call(env, "apps")), 2)

                # Mismatched backend or target on the same connection name is refused.
                mismatch = self._call(
                    env,
                    "connect",
                    "work",
                    "--url",
                    url,
                    "--backend",
                    "terminal-browser",
                    "--browser",
                    "123-1",
                    "--target",
                    "B" * 32,
                    ok=False,
                )
                self.assertIn("another browser target", mismatch["error"])

                # Reconnect preserves backend, browser, and target when omitted.
                reconnected = self._call(env, "reconnect", "work", "--wait")
                self.assertEqual(reconnected["state"], "ready")
                self.assertEqual(reconnected["backend"], "terminal-browser")
                self.assertEqual(reconnected["browser"], "123-1")
                self.assertEqual(reconnected["target"], target)
            finally:
                if self._call(env, "connections"):
                    self._call(env, "disconnect", "work")

            self.assertFalse((Path(tmp) / "proxy-logouts").exists())

    @contextlib.contextmanager
    def _fake_chrome_cdp(self):
        import websockets

        methods: list[str] = []

        async def fake_cdp(websocket):
            async for raw in websocket:
                msg = json.loads(raw)
                method = msg["method"]
                methods.append(method)
                if method == "Target.getTargets":
                    reply = {
                        "id": msg["id"],
                        "result": {
                            "targetInfos": [
                                {
                                    "targetId": "A" * 32,
                                    "type": "page",
                                    "url": "https://example.invalid/proxy/hub/",
                                }
                            ]
                        },
                    }
                elif method == "Target.attachToTarget":
                    reply = {"id": msg["id"], "result": {"sessionId": "S1"}}
                elif (
                    method == "Runtime.evaluate" and msg["params"]["expression"] == "location.href"
                ):
                    reply = {
                        "id": msg["id"],
                        "result": {"result": {"value": "https://example.invalid/proxy/hub/"}},
                    }
                elif method == "Runtime.evaluate":
                    reply = {
                        "id": msg["id"],
                        "result": {
                            "result": {
                                "value": {
                                    "__qlikCtlOk": True,
                                    "value": "https://example.invalid",
                                }
                            }
                        },
                    }
                elif method == "Target.detachFromTarget":
                    reply = {"id": msg["id"], "result": {}}
                else:
                    reply = {"id": msg["id"], "error": {"message": f"unexpected {method}"}}
                await websocket.send(json.dumps(reply))

        started = threading.Event()
        shutdown = threading.Event()
        bound: dict[str, int] = {}

        async def serve() -> None:
            async with websockets.serve(fake_cdp, "127.0.0.1", 0) as server:
                bound["port"] = server.sockets[0].getsockname()[1]
                started.set()
                await asyncio.get_running_loop().run_in_executor(None, shutdown.wait)

        thread = threading.Thread(target=lambda: asyncio.run(serve()), daemon=True)
        thread.start()
        try:
            self.assertTrue(started.wait(10), "fake Chrome CDP server did not start")
            yield bound["port"], methods
        finally:
            shutdown.set()
            thread.join(10)
            self.assertFalse(thread.is_alive(), "fake Chrome CDP server thread leaked")

    def test_chrome_cdp_backend_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp, self._fake_chrome_cdp() as (port, methods):
            env = make_env(tmp, QLIX_CHROME_CDP_URL=f"ws://127.0.0.1:{port}/devtools/browser/test")
            try:
                status = self._call(
                    env,
                    "connect",
                    "work",
                    "--url",
                    "https://example.invalid/proxy",
                    "--wait",
                    "--backend",
                    "chrome-cdp",
                )
                self.assertEqual(status["state"], "ready")
                self.assertEqual(status["backend"], "chrome-cdp")
                self.assertEqual(len(self._call(env, "apps")), 2)
            finally:
                if self._call(env, "connections"):
                    self._call(env, "disconnect", "work")
            self.assertIn("Target.detachFromTarget", methods)

    def test_preflight_dispatch_refuses_wrong_endpoint_before_opening_engine(self):
        app = "00000000-0000-0000-0000-000000000001"
        with tempfile.TemporaryDirectory() as tmp:
            env = make_env(tmp)
            try:
                self._call(
                    env, "connect", "work", "--url", "https://example.invalid/proxy", "--wait"
                )
                request = (
                    "from qlix.broker import ask; "
                    f"ask('work', op='preflight_app', app={app!r}, text='', "
                    "endpoint='https://other.invalid/proxy', tracked_sha256='0' * 64)"
                )
                result = subprocess.run(
                    [sys.executable, "-c", request],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("endpoint mismatch", result.stderr)
                self.assertEqual(self._call(env, "connections")[0]["engine_socket_opens"], 0)
            finally:
                if self._call(env, "connections"):
                    self._call(env, "disconnect", "work")

    def test_inventory_refusal_transitions_the_broker_to_cooldown(self):
        app = "00000000-0000-0000-0000-000000000001"
        url = "https://example.invalid/proxy"
        spec = {
            "version": 1,
            "app": "pilot",
            "dimensions": {},
            "measures": {},
            "sheets": {"existing": {"title": "Existing", "grid": [24, 12], "objects": {}}},
        }
        for op in ("export_app", "adopt_app"):
            with self.subTest(op=op), tempfile.TemporaryDirectory() as tmp:
                env = make_env(tmp, FAKE_FRONTEND_INVENTORY="session-limit")
                try:
                    self._call(env, "connect", "work", "--url", url, "--wait")
                    with patch.dict(os.environ, {"QLIX_RUNTIME_DIR": env["QLIX_RUNTIME_DIR"]}):
                        extra = {"spec": spec} if op == "adopt_app" else {}
                        with self.assertRaises(ValueError) as error:
                            broker.ask("work", op=op, app=app, endpoint=url, **extra)
                        self.assertIn("Session limit during", str(error.exception))
                        self.assertNotIn("private inventory detail", str(error.exception))
                        status = broker.ask("work", op="status")
                        self.assertEqual(status["state"], "session-limit")
                        with self.assertRaisesRegex(ValueError, "cooldown"):
                            broker.check_session_cooldown(url)
                        with self.assertRaisesRegex(ValueError, "session-limit"):
                            broker.ask("work", op="apps")
                        self.assertEqual(broker.ask("work", op="status")["engine_socket_opens"], 1)
                finally:
                    if self._call(env, "connections"):
                        self._call(env, "disconnect", "work")

    def test_policy_bound_app_reads_over_socket(self):
        app = "00000000-0000-0000-0000-000000000001"
        url = "https://example.invalid/proxy"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            (project / "Qlikfile.toml").write_text(
                'version = 1\n[targets.smoke]\nconnection = "work"\n'
                f'app = "{app}"\nscript = "load.qvs"\nsheets = "sheet.yaml"\n'
            )
            (project / "load.qvs").write_text("LET test = 1;")
            sheet = project / "sheet.yaml"
            spec = {
                "version": 1,
                "app": "pilot",
                "dimensions": {},
                "measures": {},
                "sheets": {"existing": {"title": "Existing", "grid": [24, 12], "objects": {}}},
            }
            sheet.write_text(json.dumps(spec))
            policy = root / "policy.toml"
            policy.write_text(
                'version = 1\n[targets.smoke]\ntransport = "sso"\nconnection = "work"\n'
                f'endpoint = "{url}"\napps = ["{app}"]\ncapabilities = ["read"]\n'
            )
            env = make_env(tmp, FAKE_EXPORT_BOOKMARK="1") | {"QLIX_POLICY_FILE": str(policy)}
            output = root / "export.json"
            argv = (
                "app",
                "export",
                str(project / "Qlikfile.toml"),
                "--target",
                "smoke",
                "--output",
                str(output),
            )

            def send(op="export_app", **params):
                script = f"from qlix.broker import ask; ask('work', op={op!r}, **{params!r})"
                return subprocess.run(
                    [sys.executable, "-c", script],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )

            try:
                self._call(env, "connect", "work", "--url", url, "--wait")
                self.assertIn(
                    "endpoint mismatch", send(app=app, endpoint="https://other.invalid").stderr
                )
                self.assertIn("explicit app UUID", send(endpoint=url, context="saved").stderr)
                self.assertIn(
                    "endpoint mismatch",
                    send("adopt_app", endpoint="https://other.invalid", app=app, spec=spec).stderr,
                )
                self.assertIn(
                    "explicit app UUID", send("adopt_app", endpoint=url, spec=spec).stderr
                )
                self.assertIn(
                    "Invalid app adoption specification",
                    send("adopt_app", endpoint=url, app=app, spec={}).stderr,
                )
                for flag in ("--include-variables", "--include-bookmarks"):
                    self.assertIn(
                        "require direct PEM", self._call(env, *argv, flag, ok=False)["error"]
                    )
                self.assertFalse(output.exists())
                self.assertEqual(self._call(env, "connections")[0]["engine_socket_opens"], 0)

                preflight = self._call(env, "app", "check", argv[2], "--target", "smoke")
                self.assertEqual(preflight["failed"], [])
                self.assertTrue(preflight["script"]["match"])
                result = self._call(env, *argv)
                self.assertEqual(result["appId"], app)
                self.assertEqual(output.stat().st_mode & 0o777, 0o600)
                raw = output.read_text()
                artifact = json.loads(raw)
                self.assertEqual(artifact["target"], {"appId": app, "endpoint": url})
                self.assertIn("bookmarkAndSnapshotObjects", artifact["scope"]["omitted"])
                self.assertNotIn("private selection", raw)
                self.assertNotIn("state", artifact)
                baseline = root / "baseline.json"
                adopt_args = (
                    "app",
                    "adopt",
                    str(project / "Qlikfile.toml"),
                    "--target",
                    "smoke",
                    "--output",
                )
                adoption = self._call(env, *adopt_args, str(baseline))
                self.assertEqual(
                    adoption,
                    {
                        "appId": app,
                        "status": "adoptable",
                        "output": str(baseline),
                        "unmanaged": [],
                        "objects": [
                            {"id": "pilot__sheet__existing", "kind": "sheet", "status": "matches"}
                        ],
                    },
                )
                self.assertEqual(baseline.stat().st_mode & 0o777, 0o600)
                adopted = baseline.read_text()
                self.assertNotIn("private", adopted)
                self.assertEqual(
                    set(json.loads(adopted)["observedProperties"]), {"pilot__sheet__existing"}
                )

                spec["sheets"]["existing"]["title"] = "Changed"
                sheet.write_text(json.dumps(spec))
                drift_output = root / "drift.json"
                drift = subprocess.run(
                    [*CLI, *adopt_args, str(drift_output)],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(drift.returncode, 2, drift.stderr)
                self.assertEqual(json.loads(drift.stdout)["objects"][0]["status"], "differs")
                self.assertIsNone(json.loads(drift.stdout)["output"])
                self.assertFalse(drift_output.exists())
                self.assertEqual(baseline.read_text(), adopted)
                self.assertFalse((root / "saved-measures.json").exists())
                self.assertEqual(self._call(env, "connections")[0]["engine_socket_opens"], 1)
            finally:
                if self._call(env, "connections"):
                    self._call(env, "disconnect", "work")

    def test_frontend_write_scope_is_explicit_and_app_bound(self):
        app = "00000000-0000-0000-0000-000000000001"
        other = "00000000-0000-0000-0000-000000000002"
        url = "https://example.invalid/proxy"
        with tempfile.TemporaryDirectory() as tmp:
            env = make_env(tmp)

            def request(app_id):
                script = (
                    f"from qlix.broker import ask; ask('work', op='apply_frontend', app={app_id!r})"
                )
                return subprocess.run(
                    [sys.executable, "-c", script],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )

            try:
                self._call(env, "connect", "work", "--url", url, "--wait")
                denied = request(app)
                self.assertIn("not enabled for frontend writes", denied.stderr)
                self.assertEqual(self._call(env, "connections")[0]["engine_socket_opens"], 0)
                self._call(env, "disconnect", "work")
                status = self._call(
                    env, "connect", "work", "--url", url, "--wait", "--frontend-write-app", app
                )
                self.assertEqual(status["frontend_write_app"], app)
                denied = request(other)
                self.assertIn("not enabled for frontend writes", denied.stderr)
                self.assertEqual(self._call(env, "connections")[0]["engine_socket_opens"], 0)
            finally:
                if self._call(env, "connections"):
                    self._call(env, "disconnect", "work")

    def test_frontend_apply_saves_a_reviewed_measure_via_broker(self):
        self._frontend_apply_via_broker()

    def test_frontend_apply_reports_snapshot_mismatch_via_broker(self):
        self._frontend_apply_via_broker(
            "drift", "Live frontend does not match the reviewed plan or snapshot"
        )

    def test_frontend_apply_reports_incomplete_inventory_via_broker(self):
        self._frontend_apply_via_broker("incomplete", "Live frontend inventory is incomplete")

    def test_frontend_apply_hides_private_inventory_details_via_broker(self):
        self._frontend_apply_via_broker(
            "inconsistent", "Live frontend inventory is incomplete or inconsistent"
        )

    def _frontend_apply_via_broker(self, inventory="", expected_error=None):
        app = "00000000-0000-0000-0000-000000000001"
        url = "https://example.invalid/proxy"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = make_env(tmp, FAKE_FRONTEND_SAVE="1", FAKE_FRONTEND_INVENTORY=inventory)
            spec, snapshot, library, plan = (
                root / f"{name}.json" for name in ("spec", "snapshot", "library", "plan")
            )
            spec.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "app": "sample",
                        "dimensions": {},
                        "measures": {
                            "demo": {
                                "expression": "Sum(demo)",
                                "label": "Demo",
                                "format": "integer",
                            }
                        },
                        "sheets": {},
                    }
                )
            )
            snapshot.write_text(
                json.dumps(
                    {"appId": app, "sheets": [], "libraryObjects": [], "modelFields": ["demo"]}
                )
            )
            library.write_text(
                json.dumps({"appId": app, "masterLibraryComplete": True, "masters": {}})
            )
            common = [
                str(spec),
                "--app",
                app,
                "--snapshot",
                str(snapshot),
                "--library",
                str(library),
            ]
            reviewed = self._call(env, "dsl", "plan", *common)
            self.assertEqual(reviewed["status"], "reviewable")
            plan.write_text(json.dumps(reviewed))
            status = self._call(
                env, "connect", "work", "--url", url, "--wait", "--frontend-write-app", app
            )
            try:
                artifacts = root / "artifacts"
                result = subprocess.run(
                    [
                        *CLI,
                        "dsl",
                        "apply",
                        *common,
                        "--review-plan",
                        str(plan),
                        "--confirm-plan",
                        reviewed["planHash"],
                        "--base-url",
                        url,
                        "--artifacts-dir",
                        str(artifacts),
                        "--connection",
                        "work",
                        "--apply",
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                if expected_error is not None:
                    self.assertEqual(result.returncode, 1, result.stdout)
                    self.assertIn(expected_error, result.stderr)
                    self.assertIn("No persistent write attempted", result.stderr)
                    self.assertNotIn("private-live-", result.stderr)
                    self.assertIn("No recovery artifacts were written", result.stderr)
                    self.assertNotIn("Inspect recovery artifacts", result.stderr)
                    self.assertEqual(list(artifacts.iterdir()), [])
                    self.assertFalse((root / "saved-measures.json").exists())
                    return
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("saved=True", result.stdout)
                (recovery,) = artifacts.iterdir()
                journal = json.loads((recovery / "journal.json").read_text())
                self.assertEqual(journal["status"], "verified")
                self.assertEqual(journal["planHash"], reviewed["planHash"])
                self.assertEqual(journal["endpoint"], url)
                self.assertEqual(json.loads((recovery / "backup.json").read_text())["masters"], {})
                (measure,) = reviewed["entities"]
                self.assertEqual(measure["action"], "create")
                persisted = {measure["id"]: measure["properties"]}
                self.assertEqual(json.loads((root / "saved-measures.json").read_text()), persisted)
                baseline = json.loads((recovery / "baseline.json").read_text())
                self.assertEqual(baseline["observedProperties"], persisted)
                current = self._call(env, "connections")[0]
                self.assertEqual(current["pid"], status["pid"])
                self.assertEqual(current["engine_socket_opens"], 1)
                self.assertFalse(current["engine_session_cached"])
                self.assertEqual((root / "logins").read_text(), "login\n")
            finally:
                self._call(env, "disconnect", "work")

    def test_broker_rejects_both_apply_operations_while_a_read_is_active(self):
        app = "00000000-0000-0000-0000-000000000001"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = make_env(tmp, FAKE_BLOCK_RPC="1")
            self._call(
                env,
                "connect",
                "work",
                "--url",
                "https://example.invalid/proxy",
                "--wait",
                "--frontend-write-app",
                app,
                "--script-write-app",
                app,
            )
            try:
                with concurrent.futures.ThreadPoolExecutor(1) as pool:
                    read = pool.submit(self._call, env, "apps")
                    try:
                        self._wait_until((root / "rpc-started").exists)
                        for request in (
                            {"op": "apply_frontend", "app": app},
                            {"frontendApplyV1": {"op": "apply_frontend", "app": app}},
                            {"op": "apply_script", "app": app},
                            {"scriptReadbackV1": {"op": "apply_script", "app": app}},
                        ):
                            with socket.socket(socket.AF_UNIX) as client:
                                client.settimeout(3)
                                client.connect(str(root / "runtime/work.sock"))
                                client.sendall(json.dumps(request).encode() + b"\n")
                                with client.makefile("rb") as reply:
                                    error = json.loads(reply.readline())
                            self.assertEqual(error["error_code"], "busy")
                            self.assertIn("no write started", error["error"])
                    finally:
                        (root / "release-rpc").touch()
                    self.assertEqual(len(read.result()), 2)
                self.assertEqual(self._call(env, "connections")[0]["engine_socket_opens"], 1)
            finally:
                self._call(env, "disconnect", "work")

    def test_policy_bound_syntax_checks_endpoint_before_opening_any_engine_session(self):
        app = "00000000-0000-0000-0000-000000000001"
        url = "https://example.invalid/proxy"
        with tempfile.TemporaryDirectory() as tmp:
            env = make_env(tmp)
            address = Path(tmp) / "runtime/work.sock"
            self._call(env, "connect", "work", "--url", url, "--wait")

            def send(request):
                with socket.socket(socket.AF_UNIX) as client:
                    client.settimeout(10)
                    client.connect(str(address))
                    client.sendall(json.dumps(request).encode() + b"\n")
                    with client.makefile("rb") as reply:
                        return json.loads(reply.readline())

            try:
                query = {
                    "op": "check_script_for_target",
                    "endpoint": url,
                    "app": app,
                    "text": "LOAD 1;",
                }
                for malformed in (
                    {"scriptReadbackV1": None},
                    {"scriptReadbackV1": {"op": "apps"}},
                    {"scriptReadbackV1": {"op": "script_plan_for_target", "app": app}},
                    {"scriptReadbackV1": {"op": "apply_frontend", "app": app}},
                    {"scriptReadbackV1": query, "op": "status"},
                    {"frontendApplyV1": None},
                    {"frontendApplyV1": {"op": "apps"}},
                    {"frontendApplyV1": {"op": "apply_script", "app": app}},
                    {"frontendApplyV1": {"op": "apply_frontend", "frontendApplyV1": True}},
                    {"frontendApplyV1": {"op": "apply_frontend"}, "op": "status"},
                ):
                    self.assertIn("error", send(malformed))
                wrong = send({"scriptReadbackV1": {**query, "endpoint": "https://other.invalid"}})
                self.assertIn("endpoint mismatch", wrong["error"])
                self.assertIn(
                    "explicit app UUID", send({"scriptReadbackV1": {**query, "app": None}})["error"]
                )
                self.assertEqual(self._call(env, "connections")[0]["engine_socket_opens"], 0)
                result = send({"scriptReadbackV1": query})["result"]
                self.assertEqual(result["appId"], app)
                self.assertEqual(result["endpoint"], url)
                self.assertTrue(result["syntax"]["valid"])
                state = self._call(env, "connections")[0]
                self.assertEqual(state["engine_socket_opens"], 1)
                self.assertFalse(state["engine_session_cached"])
            finally:
                self._call(env, "disconnect", "work")

    def test_script_plan_respects_trusted_sso_target_and_syntax_grant(self):
        app = "00000000-0000-0000-0000-000000000001"
        url = "https://example.invalid/proxy"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            policy = root / "policy.toml"
            body = (
                'version = 1\n[targets.smoke]\ntransport = "sso"\nconnection = "work"\n'
                f'endpoint = "{url}"\napps = ["{app}"]\ncapabilities = ["read"]\n'
            )
            policy.write_text(body)
            env = make_env(tmp, QLIX_POLICY_FILE=str(policy))
            manifest = repo / "Qlikfile.toml"
            manifest.write_text(
                'version = 1\n[targets.smoke]\nconnection = "work"\n'
                'script = "load.qvs"\nsheets = "sheet.yaml"\n'
            )
            (repo / "sheet.yaml").touch()
            script = repo / "load.qvs"
            script.write_bytes(b"bad candidate\r\n")
            args = ["script", "plan", str(script), "--target", "smoke", "--qlikfile", str(manifest)]
            self._call(env, "connect", "work", "--url", url, "--wait")
            try:
                observed = root / "unchecked.json"
                self._call(env, *args, "--output", str(observed))
                unchecked = json.loads(observed.read_text())
                self.assertEqual(unchecked["target"], {"appId": app, "endpoint": url})
                self.assertFalse(unchecked["syntaxChecked"])
                self.assertEqual(self._call(env, "connections")[0]["engine_socket_opens"], 1)

                output = root / "checked.json"
                checked = [*args, "--check-syntax", "--output", str(output)]
                error = self._call(env, *checked, ok=False)
                self.assertIn("does not grant 'script_syntax'", error["error"])
                self.assertFalse(output.exists())
                self.assertEqual(self._call(env, "connections")[0]["engine_socket_opens"], 1)

                policy.write_text(body.replace('["read"]', '["read", "script_syntax"]'))
                process = subprocess.run(
                    [*CLI, *checked], env=env, text=True, capture_output=True, timeout=30
                )
                self.assertEqual(process.returncode, 2, process.stderr)
                self.assertEqual(json.loads(process.stdout)["status"], "syntax_rejected")
                self.assertFalse(output.exists())
                state = self._call(env, "connections")[0]
                self.assertEqual(state["engine_socket_opens"], 2)
                self.assertFalse(state["engine_session_cached"])

                policy.write_text(
                    body.replace(url, "https://different.invalid/proxy").replace(
                        '["read"]', '["read", "script_syntax"]'
                    )
                )
                error = self._call(env, *checked, ok=False)
                self.assertIn("another endpoint", error["error"])
                self.assertEqual(self._call(env, "connections")[0]["engine_socket_opens"], 2)

                policy.write_text(body.replace('["read"]', '["read", "script_syntax"]'))
                script.write_bytes(b"LOAD 1;\r\n")
                self._call(env, *checked)
                result = json.loads(output.read_text())
                self.assertTrue(result["syntaxChecked"])
                self.assertEqual(
                    result["candidateScriptSha256"],
                    hashlib.sha256(b"LOAD 1;\n").hexdigest(),
                )
                self.assertEqual(self._call(env, "connections")[0]["engine_socket_opens"], 4)
            finally:
                self._call(env, "disconnect", "work")

    def test_ref_sync_uses_only_global_calls_in_a_transient_socket(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = make_env(tmp)
            output = Path(tmp) / "functions.json"
            self._call(env, "connect", "work", "--url", "https://example.invalid/proxy", "--wait")
            try:
                synced = self._call(env, "ref", "sync", "--connection", "work", "-o", str(output))
                self.assertEqual(synced["engineVersion"], "12.2.0")
                self.assertEqual(synced["functionCount"], 1)
                state = self._call(env, "connections")[0]
                self.assertEqual(state["engine_socket_opens"], 1)
                self.assertFalse(state["engine_session_cached"])
                looked_up = self._call(env, "ref", "fn", "Abs", "--ref", str(output))
                self.assertEqual(looked_up["suggestions"][0]["name"], "fAbs")
            finally:
                self._call(env, "disconnect", "work")

    def test_transient_reload_broker_refuses_unreviewed_content_before_engine(self):
        anchor = "00000000-0000-0000-0000-000000000001"
        url = "https://example.invalid/proxy"
        digest = "0" * 64
        with tempfile.TemporaryDirectory() as tmp:
            env = make_env(tmp)
            args = ["connect", "work", "--url", url, "--wait"]
            refused = subprocess.run(
                [*CLI, *args, "--transient-reload-anchor", anchor],
                env=env,
                text=True,
                capture_output=True,
                timeout=10,
            )
            self.assertEqual(refused.returncode, 1)
            self.assertIn("requires both", refused.stderr)
            status = self._call(
                env, *args, "--transient-reload-anchor", anchor, "--transient-reload-sha256", digest
            )
            try:
                self.assertEqual(status["transient_reload_anchor"], anchor)
                self.assertEqual(status["transient_reload_sha256"], digest)
                with socket.socket(socket.AF_UNIX) as client:
                    client.settimeout(3)
                    client.connect(str(Path(tmp) / "runtime/work.sock"))
                    request = {
                        "op": "reload_transient",
                        "endpoint": url,
                        "anchor": anchor,
                        "text": "unreviewed",
                    }
                    client.sendall(json.dumps(request).encode() + b"\n")
                    with client.makefile("rb") as reply:
                        error = json.loads(reply.readline())
                self.assertIn("pinned", error["error"])
                self.assertEqual(self._call(env, "connections")[0]["engine_socket_opens"], 0)
            finally:
                self._call(env, "disconnect", "work")

    def test_checked_frontend_plan_requires_engine_acceptance_without_changing_plan_hash(self):
        app = "00000000-0000-0000-0000-000000000001"
        url = "https://example.invalid/proxy"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = make_env(tmp, FAKE_REJECT_EXPRESSION="1")
            spec = root / "sheet.yaml"
            source = (PACKAGE.parents[1] / "examples/synthetic-smoke.yaml").read_text()
            snapshot = root / "snapshot.json"
            snapshot.write_text(json.dumps({"appId": app, "sheets": [], "libraryObjects": []}))
            library = root / "library.json"
            library.write_text(
                json.dumps({"appId": app, "masterLibraryComplete": True, "masters": {}})
            )
            offline = [
                "dsl",
                "plan",
                str(spec),
                "--app",
                app,
                "--snapshot",
                str(snapshot),
                "--library",
                str(library),
            ]
            live = [*offline, "--connection", "work", "--check-expressions"]
            self._call(env, "connect", "work", "--url", url, "--wait")
            try:
                spec.write_text(source)
                mismatch = self._call(env, *live, "https://wrong.invalid", ok=False)
                self.assertIn("endpoint mismatch", mismatch["error"])
                self.assertEqual(self._call(env, "connections")[0]["engine_socket_opens"], 0)
                expected = self._call(env, *offline)
                self.assertEqual(expected["status"], "reviewable")
                self.assertEqual(self._call(env, *live, url), expected)
                spec.write_text(source.replace('expression: "1"', 'expression: "42"'))
                completed = subprocess.run(
                    [*CLI, *live, url], env=env, text=True, capture_output=True, timeout=30
                )
                self.assertEqual(completed.returncode, 2, completed.stderr)
                report = json.loads(completed.stdout)
                self.assertEqual(report["status"], "expressions_rejected")
                self.assertNotIn("planHash", report)
                self.assertNotIn("private Engine diagnostic", completed.stdout + completed.stderr)
                self.assertEqual(
                    report["checks"]["expressionIssues"][0]["location"],
                    "measures.constant.expression",
                )
            finally:
                self._call(env, "disconnect", "work")

    def test_checked_script_plan_stops_before_persistent_app_on_syntax_failure(self):
        app = "00000000-0000-0000-0000-000000000001"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = make_env(tmp)
            script, plan = root / "candidate.qvs", root / "plan.json"
            self._call(env, "connect", "work", "--url", "https://example.invalid/proxy", "--wait")
            args = [
                "script",
                "plan",
                str(script),
                "--app",
                app,
                "--check-syntax",
                "--connection",
                "work",
                "--output",
                str(plan),
            ]
            try:
                script.write_bytes(b"bad candidate")
                result = subprocess.run(
                    [*CLI, *args], env=env, capture_output=True, text=True, timeout=30
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                rejected = json.loads(result.stdout)
                self.assertEqual(rejected["status"], "syntax_rejected")
                self.assertEqual(rejected["errorCount"], 1)
                self.assertEqual(
                    rejected["syntaxLocations"],
                    [{"qTabIx": 0, "qLineInTab": 2, "qColInLine": 4, "qTextPos": 9, "qErrLen": 3}],
                )
                self.assertNotIn("do not print this", result.stdout + result.stderr)
                self.assertFalse(plan.exists())
                state = self._call(env, "connections")[0]
                self.assertEqual(state["engine_socket_opens"], 1)
                self.assertFalse(state["engine_session_cached"])

                script.write_bytes(b"LET v = 2;\r\n")
                self._call(env, *args)
                reviewed = json.loads(plan.read_text())
                self.assertIs(reviewed["syntaxChecked"], True)
                self.assertEqual(reviewed["status"], "changed")
                state = self._call(env, "connections")[0]
                self.assertEqual(state["engine_socket_opens"], 3)
                self.assertTrue(state["engine_session_cached"])
            finally:
                self._call(env, "disconnect", "work")

    def test_script_save_reuses_one_login_and_reopens_the_saved_app(self):
        app = "00000000-0000-0000-0000-000000000001"
        url = "https://example.invalid/proxy"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = make_env(tmp, FAKE_SCRIPT_SAVE="1", FAKE_BLOCK_SAVE="1")
            before, after = b"LET v = 1;\r\n", b"LET v = 2;\r\n"
            live, candidate, plan = (
                root / name for name in ("saved-script", "candidate.qvs", "plan.json")
            )
            live.write_bytes(before)
            candidate.write_bytes(after)
            try:
                status = self._call(
                    env, "connect", "work", "--url", url, "--wait", "--script-write-app", app
                )
                self.assertEqual(status["script_write_app"], app)
                self._call(
                    env, "script", "plan", str(candidate), "--app", app, "--output", str(plan)
                )
                reviewed = json.loads(plan.read_text())
                args = [
                    "script",
                    "apply",
                    str(candidate),
                    "--review-plan",
                    str(plan),
                    "--apply",
                    "--confirm-plan",
                    reviewed["planHash"],
                    "--base-url",
                    url,
                    "--artifacts-dir",
                    tmp,
                    "--connection",
                    "work",
                ]
                live.write_bytes(b"LET v = 3;\r\n")
                refused = self._call(env, *args, ok=False)
                self.assertIn("changed after review", refused["error"])
                self.assertEqual(live.read_bytes(), b"LET v = 3;\r\n")
                self.assertFalse((Path(refused["artifacts"]) / "journal.json").exists())
                live.write_bytes(before)
                self._call(env, "connect", "z-other", "--url", "https://other.invalid", "--wait")
                (root / "runtime/z-stale.sock").touch()
                with concurrent.futures.ThreadPoolExecutor(1) as pool:
                    write = pool.submit(self._call, env, *args)
                    try:
                        self._wait_until((root / "save-started").exists)
                        result = self._call(env, "disconnect", "--all")
                        self.assertEqual(result["busy"], ["work"])
                        self.assertEqual(result["cleaned"], ["z-stale"])
                        self.assertEqual(len(result["disconnected"]), 1)
                        self.assertEqual(result["disconnected"][0]["disconnecting"], "z-other")
                        self.assertTrue(result["disconnected"][0]["stopped"])
                        self.assertEqual(live.read_bytes(), before)
                    finally:
                        (root / "release-save").touch()
                    applied = write.result()
                self.assertTrue(applied["saved"])
                self.assertFalse(applied["reloaded"])
                self.assertEqual(live.read_bytes(), after)
                recovery = Path(applied["artifacts"])
                self.assertEqual((recovery / "before.qvs").read_bytes(), before)
                self.assertEqual(
                    json.loads((recovery / "journal.json").read_text())["stage"], "verified"
                )
                current = self._call(env, "connections")[0]
                self.assertEqual(current["pid"], status["pid"])
                self.assertEqual(current["engine_socket_opens"], 6)  # plan + refused (2) + save (3)
                self.assertFalse(current["engine_session_cached"])
                self.assertFalse((root / "active-socket").exists())
                self.assertEqual((root / "logins").read_text(), "login\nlogin\n")
            finally:
                self._call(env, "disconnect", "--all")

    def test_terminal_browser_explicit_logout(self):
        for refused, http_status in [(False, "204"), (True, "401")]:
            with self.subTest(refused=refused), tempfile.TemporaryDirectory() as tmp:
                bin_dir = self._install_fake_terminal_browser(tmp)
                env = make_env(
                    tmp,
                    PATH=bin_dir + os.pathsep + os.environ.get("PATH", ""),
                    FAKE_SESSION_LIMIT="1" if refused else "",
                    FAKE_LOGOUT_STATUS=http_status,
                )
                url = "https://example.invalid/proxy"
                try:
                    self._call(
                        env,
                        "connect",
                        "work",
                        "--url",
                        url,
                        "--wait",
                        "--backend",
                        "terminal-browser",
                        "--browser",
                        "123-1",
                        "--target",
                        "A" * 32,
                    )
                    self._call(env, "disconnect", "--all", "--logout", ok=False)
                    self._call(env, "apps", ok=not refused)
                    self.assertFalse((Path(tmp) / "proxy-logouts").exists())
                    result = self._call(env, "disconnect", "work", "--logout")
                    self.assertTrue(result["stopped"])
                    self.assertEqual(result["proxy_logout_acknowledged"], http_status == "204")
                    self.assertEqual((Path(tmp) / "proxy-logouts").read_text(), "logout\n")
                    if refused:
                        error = self._call(env, "connect", "alias", "--url", url, ok=False)
                        self.assertIn("cooldown", error["error"])
                finally:
                    if self._call(env, "connections"):
                        self._call(env, "disconnect", "work")

    def test_terminal_browser_unavailable_disconnects_broker(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = self._install_fake_terminal_browser(tmp)
            env = make_env(
                tmp,
                PATH=bin_dir + os.pathsep + os.environ.get("PATH", ""),
                FAKE_TERMINAL_UNAVAILABLE="1",
            )
            url = "https://example.invalid/proxy"
            status = self._call(
                env,
                "connect",
                "work",
                "--url",
                url,
                "--wait",
                "--backend",
                "terminal-browser",
                "--browser",
                "123-1",
                "--target",
                "A" * 32,
            )
            self.assertEqual(status["state"], "ready")
            err = self._call(env, "apps", ok=False)
            self.assertIn("TerminalPageUnavailableError", err["error"])
            self._wait_until(lambda: not self._call(env, "connections"))

    def test_chrome_cdp_unavailable_disconnects_broker(self):
        with tempfile.TemporaryDirectory() as tmp, self._fake_chrome_cdp() as (port, _methods):
            env = make_env(
                tmp,
                QLIX_CHROME_CDP_URL=f"ws://127.0.0.1:{port}/devtools/browser/test",
                FAKE_CDP_UNAVAILABLE="1",
            )
            try:
                status = self._call(
                    env,
                    "connect",
                    "work",
                    "--url",
                    "https://example.invalid/proxy",
                    "--wait",
                    "--backend",
                    "chrome-cdp",
                )
                self.assertEqual(status["state"], "ready")
                err = self._call(env, "apps", ok=False)
                self.assertIn("CdpPageUnavailableError", err["error"])
                self._wait_until(lambda: not self._call(env, "connections"))
            finally:
                if self._call(env, "connections"):
                    self._call(env, "disconnect", "work")


if __name__ == "__main__":
    unittest.main()


class SignInWaitNotice(unittest.TestCase):
    """A silent --wait looks hung; one line after a second explains the wait."""

    def _wait(self, states, *, tty, env=None):
        calls = iter(states)

        def fake_ask(_name, **_kwargs):
            return next(calls)

        with (
            patch.object(broker, "ask", fake_ask),
            patch.object(broker, "SIGN_IN_NOTICE_AFTER", 0.0),
            patch.dict(os.environ, {"QLIX_PROGRESS": env} if env else {}, clear=False),
        ):
            if env is None:
                os.environ.pop("QLIX_PROGRESS", None)
            with contextlib.redirect_stderr(io.StringIO()) as err:
                with patch.object(sys.stderr, "isatty", lambda: tty):
                    status = broker.wait_for_ready(
                        "work", {"pid": 7, "state": "signing-in"}, timeout=5
                    )
        return status, err.getvalue()

    def test_a_terminal_gets_one_announcement_then_the_status(self):
        status, err = self._wait(
            [{"pid": 7, "state": "signing-in"}, {"pid": 7, "state": "ready"}], tty=True
        )
        self.assertEqual(status["state"], "ready")
        self.assertEqual(err.count("complete it in the browser"), 1)
        self.assertIn("'work'", err)

    def test_a_redirected_stderr_stays_silent(self):
        _, err = self._wait(
            [{"pid": 7, "state": "signing-in"}, {"pid": 7, "state": "ready"}], tty=False
        )
        self.assertEqual(err, "")

    def test_qlix_progress_never_silences_the_notice(self):
        _, err = self._wait(
            [{"pid": 7, "state": "signing-in"}, {"pid": 7, "state": "ready"}],
            tty=True,
            env="never",
        )
        self.assertEqual(err, "")

    def test_a_malformed_qlix_progress_does_not_fail_a_running_sign_in(self):
        """This runs after the child is spawned, so raising would strand a live broker."""
        status, err = self._wait(
            [{"pid": 7, "state": "signing-in"}, {"pid": 7, "state": "ready"}],
            tty=True,
            env="verbose",
        )
        self.assertEqual(status["state"], "ready")
        self.assertEqual(err, "")
