import shutil
import subprocess

import pytest

from qlik_ctl.engine.client import _ENGINE_SHIM_JS


@pytest.mark.parametrize("code", [1001, 1006])
def test_failed_handshake_opens_at_most_one_socket_by_default(code):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required to exercise the in-page WebSocket shim")
    setup = f"""
globalThis.window = globalThis;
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
    check = """
window.__qlikEngine.open('wss://example.invalid/app/').then(
    () => { throw new Error('unexpected success'); },
    () => { if (sockets !== 1) throw new Error(`expected one socket, got ${sockets}`); }
).catch(error => { console.error(error.message); process.exitCode = 1; });
"""
    result = subprocess.run(
        [node, "-"],
        input=setup + _ENGINE_SHIM_JS + check,
        text=True,
        capture_output=True,
        timeout=5,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_previous_closing_socket_blocks_replacement():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required to exercise the in-page WebSocket shim")
    setup = """
globalThis.window = globalThis;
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
(async () => {
    const shim = window.__qlikEngine;
    await shim.open('wss://example.invalid/app/a');
    await shim.close();  // Browser does not deliver a close event.
    let error = null;
    try { await shim.open('wss://example.invalid/app/b'); } catch (caught) { error = caught; }
    if (sockets !== 1 || !error?.message.includes('not closed')) throw new Error('opened a replacement early');
})().catch(error => { console.error(error.message); process.exitCode = 1; });
"""
    result = subprocess.run(
        [node, "-"],
        input=setup + _ENGINE_SHIM_JS + check,
        text=True,
        capture_output=True,
        timeout=5,
        check=False,
    )
    assert result.returncode == 0, result.stderr
