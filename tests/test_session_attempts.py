import shutil
import subprocess

import pytest

from qlix.engine.client import _ENGINE_SHIM_JS


def _run_shim_check(setup: str, check: str) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required to exercise the in-page WebSocket shim")
    # Module evaluation makes an unfinished top-level await fail even if Node's
    # event loop drains. The watchdog also covers process startup on CI.
    script = 'import assert from "node:assert/strict";\nglobalThis.window = globalThis;\n'
    result = subprocess.run(
        [node, "--input-type=module", "--eval", script + setup + _ENGINE_SHIM_JS + check],
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("code", [1001, 1006])
def test_failed_handshake_opens_at_most_one_socket_by_default(code):
    setup = f"""
window.__qlikShimConfig = {{retryBaseMs: 1, retryCapMs: 1, handshakeTimeoutMs: 100}};
let sockets = 0;
globalThis.WebSocket = class {{
    constructor() {{
        sockets++;
        queueMicrotask(() => this.onclose({{code: {code}}}));
    }}
    close() {{}}
}};
"""
    check = f"""
await assert.rejects(window.__qlikEngine.open('wss://example.invalid/app/'), /code {code}/);
assert.equal(sockets, 1);
"""
    _run_shim_check(setup, check)


def test_previous_closing_socket_is_released_after_close_timeout():
    setup = """
window.__qlikShimConfig = {closeTimeoutMs: 1};
let sockets = 0;
globalThis.WebSocket = class {
    static CLOSED = 3;
    constructor() {
        sockets++;
        this.readyState = 1;
        queueMicrotask(() => this.onmessage({data: '{"method":"OnConnected"}'}));
    }
    close() { this.readyState = 2; }
};
"""
    check = """
const shim = window.__qlikEngine;
await shim.open('wss://example.invalid/app/a');
await shim.close();  // Browser does not deliver a close event.
await shim.open('wss://example.invalid/app/b');
assert.equal(sockets, 2);
"""
    _run_shim_check(setup, check)


def test_existing_shim_socket_is_closed_before_a_new_broker_attaches():
    setup = """
window.__qlikShimConfig = {closeTimeoutMs: 1};
let sockets = 0;
globalThis.WebSocket = class {
    static CLOSED = 3;
    constructor() {
        sockets++;
        this.readyState = 1;
        queueMicrotask(() => this.onmessage({data: '{"method":"OnConnected"}'}));
    }
    close() { this.readyState = 2; }
};
"""
    reinstall = _ENGINE_SHIM_JS.strip().removesuffix(";")
    check = (
        """
const shim = window.__qlikEngine;
await shim.open('wss://example.invalid/app/a');
// A previous broker died without closing its in-page socket.
await ("""
        + reinstall
        + """);
await window.__qlikEngine.open('wss://example.invalid/app/b');
assert.equal(sockets, 2);
"""
    )
    _run_shim_check(setup, check)
