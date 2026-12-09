from hashlib import sha256
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import pytest

from qlix import broker, cli, transient_reload
from qlix.engine.client import EngineSession

SCRIPT = "Test: LOAD 8 as VerifiedRows AUTOGENERATE 1;\n"
ENDPOINT = "https://qa.example.test/azure"
ANCHOR = "12345678-1234-4234-9234-123456789012"


PIN = sha256(SCRIPT.encode()).hexdigest()
EXPECT = ("Only(VerifiedRows)", "8")


class FakeSession:
    def __init__(self) -> None:
        self.app_id = "SessionApp_test"
        self.script = SCRIPT
        self.calls: list[tuple[int, str, list[Any]]] = []
        self.success = True
        self.marker = "8"

    async def rpc(
        self, handle: int, method: str, params: list[Any] | None = None, **_: Any
    ) -> dict[str, Any]:
        self.calls.append((handle, method, params or []))
        if method == "CreateSessionApp":
            return {"qReturn": {"qGenericId": self.app_id, "qHandle": 21}}
        if method == "GetScript":
            return {"qScript": self.script}
        if method == "DoReloadEx":
            return {"qResult": {"qSuccess": self.success}}
        if method == "GetProgress":
            return {"qProgressData": {"qFinished": True, "qErrorData": []}}
        if method == "Evaluate":
            return {"qReturn": self.marker}
        return {}

    async def run(
        self, script: str = SCRIPT, digest: str = PIN, expect: tuple[str, str] | None = EXPECT
    ) -> dict[str, Any]:
        return await transient_reload.reload_transient(
            cast(EngineSession, self), script, digest=digest, expect=expect
        )


@pytest.mark.parametrize("expect", [None, EXPECT])
async def test_exact_disposable_rpc_sequence(expect: tuple[str, str] | None) -> None:
    session = FakeSession()
    assert await session.run(expect=expect) == {
        "script_sha256": PIN,
        "reload_finished": True,
        "expectation": {"expression": expect[0], "value": expect[1]} if expect else None,
        "persisted": False,
    }
    assert session.calls == [
        (-1, "CreateSessionApp", []),
        (21, "SetScript", [SCRIPT]),
        (21, "GetScript", []),
        (-1, "ConfigureReload", [True, True, False]),
        (21, "DoReloadEx", [{"qMode": 1, "qPartial": False, "qDebug": False}]),
        (-1, "GetProgress", [0]),
        *([(21, "Evaluate", [expect[0]])] if expect else []),
    ]


@pytest.mark.parametrize(
    ("field", "value", "message", "last_call"),
    [
        ("app_id", "persistent", "create transient app", "CreateSessionApp"),
        ("script", "changed", "exact script readback", "GetScript"),
        ("success", False, "rejected", "GetProgress"),
        ("marker", "7", "reload expectation", "Evaluate"),
    ],
)
async def test_failed_checks_stop_without_receipt(
    field: str, value: str | bool, message: str, last_call: str
) -> None:
    session = FakeSession()
    setattr(session, field, value)
    with pytest.raises(ValueError, match=message):
        await session.run()
    assert session.calls[-1][1] == last_call


@pytest.mark.parametrize("script,digest", [(SCRIPT + "\n", PIN), (SCRIPT, "bad")])
async def test_bad_pin_or_changed_script_refused_before_any_rpc(script: str, digest: str) -> None:
    session = FakeSession()
    with pytest.raises(ValueError, match="SHA-256"):
        await session.run(script, digest=digest)
    assert session.calls == []


def test_broker_requires_startup_grant_and_exact_route() -> None:
    request = {"endpoint": ENDPOINT, "anchor": ANCHOR, "text": SCRIPT, "expect": "=".join(EXPECT)}
    grant = UUID(ANCHOR)
    prepare = broker._prepare_transient_reload
    assert prepare(request, ENDPOINT, grant, PIN) == (ANCHOR, SCRIPT, PIN, EXPECT)
    with pytest.raises(ValueError, match="not enabled"):
        prepare(request, ENDPOINT, None, None)
    with pytest.raises(ValueError, match="not enabled"):
        prepare({**request, "anchor": None}, ENDPOINT, grant, PIN)
    with pytest.raises(ValueError, match="endpoint mismatch"):
        prepare(request, "https://other.example.test/azure", None, None)
    with pytest.raises(ValueError, match="pinned"):
        prepare({**request, "text": SCRIPT + "\n", "expect": 7}, ENDPOINT, grant, PIN)
    with pytest.raises(ValueError, match="Expectation"):
        prepare({**request, "expect": 7}, ENDPOINT, grant, PIN)


@pytest.mark.parametrize("raw", ["=x", "x", "  =x", "a\nb=x", "a=x\r", "a" * 1025 + "=x"])
def test_invalid_expectations(raw: str) -> None:
    with pytest.raises(ValueError, match="Expectation"):
        transient_reload.parse_expectation(raw)


def test_last_separator_and_empty_expected_value() -> None:
    assert transient_reload.parse_expectation("a=b=c") == ("a=b", "c")
    assert transient_reload.parse_expectation("a=") == ("a", "")


def test_cli_requires_explicit_route_and_sends_only_pinned_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "fixture.qvs"
    path.write_text(SCRIPT, encoding="utf-8")
    requests: list[tuple[str, dict[str, Any]]] = []

    def ask(name: str, **request: Any) -> dict[str, bool]:
        requests.append((name, request))
        return {"persisted": False}

    monkeypatch.setattr(broker, "ask", ask)
    prefix = ["script", "reload-transient", str(path)]
    with pytest.raises(SystemExit) as missing:
        cli.main(prefix)
    assert missing.value.code == 2
    assert requests == []
    args = [
        *prefix,
        "--connection",
        "qa",
        "--endpoint",
        ENDPOINT,
        "--anchor-app",
        ANCHOR,
        "--sha256",
        PIN,
    ]
    assert cli.main([*args, "--expect", "invalid"]) == 1
    assert requests == []
    assert cli.main([*args, "--expect", "=".join(EXPECT)]) == 0
    assert requests == [
        (
            "qa",
            {
                "op": "reload_transient",
                "endpoint": ENDPOINT,
                "anchor": ANCHOR,
                "text": SCRIPT,
                "expect": "=".join(EXPECT),
                "timeout": 150,
            },
        )
    ]
    path.write_text(SCRIPT + "\n", encoding="utf-8")
    assert cli.main(args) == 1
    assert len(requests) == 1
