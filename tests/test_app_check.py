"""Fake-Engine tests for offline manifest checks and the read-only live preflight."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path

import pytest

import qlix.engine.certificate as certificate
from qlix import broker
from qlix.appcheck import broker_preflight, live_preflight, script_digest
from qlix.cli import main

APP = "00000000-0000-0000-0000-000000000001"
ENDPOINT = "https://qlik.example.com/proxy"

QVS = """// tracked fixture
SmokeData:
LOAD * INLINE [
SmokeStep, SmokeValue
1, 1
2, 1
3, 1
];
"""

SHEET = """version: 1
app: preflight
dimensions: {}
measures:
  total:
    expression: "Sum(SmokeValue)"
    label: Total
    format: integer
    field_dependencies: [SmokeValue]
    variable_dependencies: [Period]
sheets:
  pilot:
    title: Pilot
    grid: [24, 12]
    objects:
      total:
        type: kpi
        measure: total
        position: [0, 0, 12, 4]
      reset:
        type: button
        button_label: Reset
        position: [12, 0, 12, 4]
        button_actions:
          - action: apply_bookmark
            bookmark_id: bm1
"""

DIGEST = script_digest(QVS)
OTHER_DIGEST = script_digest(QVS + "// changed\n")


class FakeDocument:
    app_id = APP
    handle = 7

    def __init__(
        self,
        *,
        fields=("SmokeValue",),
        variables=("Period",),
        bookmarks=("bm1",),
        syntax_errors=(),
        dangerous=(),
        bad_fields=(),
    ):
        self.fields = set(fields)
        self.variables = set(variables)
        self.bookmarks = set(bookmarks)
        self.syntax_errors = set(syntax_errors)
        self.dangerous = set(dangerous)
        self.bad_fields = set(bad_fields)
        self.calls = []

    async def field_exists(self, name):
        self.calls.append(("field_exists", name))
        return name in self.fields

    async def variable_exists(self, name):
        self.calls.append(("variable_exists", name))
        return name in self.variables

    async def bookmark_exists(self, bookmark_id):
        self.calls.append(("bookmark_exists", bookmark_id))
        return bookmark_id in self.bookmarks

    async def check_expression(self, expression):
        self.calls.append(("check_expression", expression))
        return {
            "qErrorMsg": "Error in expression" if expression in self.syntax_errors else "",
            "qBadFieldNames": [{"qName": "missing"}] if expression in self.bad_fields else [],
            "qDangerousFieldNames": [{"qName": "danger"}] if expression in self.dangerous else [],
        }


def entry_ids(entries):
    return [entry["id"] for entry in entries]


async def run_preflight(document, *, tracked=DIGEST, script=QVS):
    return await live_preflight(script, document, SHEET, tracked)


async def test_all_declared_dependencies_present_passes_without_failures():
    document = FakeDocument()
    report = await run_preflight(document)
    assert report["scriptMatch"] is True
    assert "script.digest" in entry_ids(report["passed"])
    for check_id in ("fields", "variables", "bookmarks", "expressions"):
        assert check_id in entry_ids(report["passed"])
    assert report["failed"] == []
    assert report["not_verified"] == []


@pytest.mark.parametrize(
    ("script", "expected_id"),
    [
        (QVS, "fields.not_verified"),
        (QVS + "// changed\n", "fields.pending_reload"),
    ],
)
async def test_missing_field_is_never_a_hard_failure(script, expected_id):
    document = FakeDocument(fields=())
    report = await run_preflight(document, script=script)
    assert expected_id in entry_ids(report["not_verified"])
    assert "fields.missing" not in entry_ids(report["failed"])
    entry = next(e for e in report["not_verified"] if e["id"] == expected_id)
    assert entry["locations"] == ["measures.total.field_dependencies[0]"]
    if script == QVS:
        assert "does not prove the last reload" in entry["detail"]


@pytest.mark.parametrize(
    ("script", "expected_id"),
    [
        (QVS, "variables.not_verified"),
        (QVS + "// changed\n", "variables.pending_reload"),
    ],
)
async def test_missing_variable_is_never_a_hard_failure(script, expected_id):
    document = FakeDocument(variables=())
    report = await run_preflight(document, script=script)
    assert expected_id in entry_ids(report["not_verified"])
    assert "variables.missing" not in entry_ids(report["failed"])


async def test_missing_bookmark_is_a_failure_even_when_the_script_differs():
    document = FakeDocument(bookmarks=())
    report = await run_preflight(document, script=QVS + "// changed\n")
    assert "bookmarks.missing" in entry_ids(report["failed"])
    assert "expressions.pending_reload" not in entry_ids(report["not_verified"])


@pytest.mark.parametrize("script", [QVS, QVS + "// changed\n"])
async def test_expression_syntax_error_is_never_downgraded(script):
    document = FakeDocument(syntax_errors={"Sum(SmokeValue)"})
    report = await run_preflight(document, script=script)
    assert "expressions.syntax" in entry_ids(report["failed"])
    assert all("expressions" not in check_id for check_id in entry_ids(report["not_verified"]))


@pytest.mark.parametrize("script", [QVS, QVS + "// changed\n"])
async def test_dangerous_field_reference_is_never_downgraded(script):
    document = FakeDocument(dangerous={"Sum(SmokeValue)"})
    report = await run_preflight(document, script=script)
    assert "expressions.dangerous" in entry_ids(report["failed"])
    assert all("expressions" not in check_id for check_id in entry_ids(report["not_verified"]))


@pytest.mark.parametrize(
    ("script", "expected_id"),
    [
        (QVS, "expressions.not_verified"),
        (QVS + "// changed\n", "expressions.pending_reload"),
    ],
)
async def test_bad_field_reference_is_unverified(script, expected_id):
    document = FakeDocument(bad_fields={"Sum(SmokeValue)"})
    report = await run_preflight(document, script=script)
    assert expected_id in entry_ids(report["not_verified"])
    assert not any(check_id.startswith("expressions.") for check_id in entry_ids(report["failed"]))


async def test_script_drift_itself_is_a_failure():
    document = FakeDocument()
    report = await run_preflight(document, script=QVS + "// changed\n")
    assert "script.digest" in entry_ids(report["failed"])
    assert report["scriptMatch"] is False
    assert report["scriptSha256"] != DIGEST


def test_script_digest_ignores_crlf_and_bom_but_not_content():
    assert script_digest(QVS.replace("\n", "\r\n")) == DIGEST
    assert script_digest("\ufeff" + QVS) == DIGEST
    assert script_digest(QVS + "// changed\n") != DIGEST


async def test_tracked_digest_must_be_canonical_lowercase_hex():
    with pytest.raises(ValueError, match="64 lowercase hex"):
        await run_preflight(FakeDocument(), tracked=DIGEST.upper())


async def test_report_never_contains_script_or_expressions():
    document = FakeDocument(bad_fields={"Sum(SmokeValue)"})
    report = await run_preflight(document)
    payload = json.dumps(report)
    assert "Sum(SmokeValue)" not in payload
    assert "SmokeData" not in payload


class FakeScriptSession:
    def __init__(self, script):
        self.script = script
        self.rpc_methods = []

    async def rpc(self, handle, method, params=None, timeout_ms=None):
        self.rpc_methods.append(method)
        assert method == "GetScript"
        return {"qReturn": {"qScript": self.script}}


async def test_broker_preflight_reads_the_script_and_reuses_the_shared_audit():
    session = FakeScriptSession(QVS)
    document = FakeDocument()
    report = await broker_preflight(session, document, SHEET, DIGEST)
    assert session.rpc_methods == ["GetScript"]
    assert report["appId"] == APP
    assert report["scriptMatch"] is True
    assert report["failed"] == []


@pytest.mark.parametrize(
    ("text", "tracked", "message"),
    [
        (None, DIGEST, "sheet YAML text"),
        (SHEET, None, "sha256 digest"),
        (SHEET, "nothex", "sha256 digest"),
    ],
)
async def test_broker_preflight_validates_its_inputs(text, tracked, message):
    with pytest.raises(ValueError, match=message):
        await broker_preflight(FakeScriptSession(QVS), FakeDocument(), text, tracked)


def test_broker_endpoint_binding_accepts_its_own_endpoint():
    broker.check_preflight_endpoint(ENDPOINT, ENDPOINT)


@pytest.mark.parametrize("expected", ["https://other.example.com", None, 3, ""])
def test_broker_endpoint_binding_refuses_another_endpoint(expected):
    with pytest.raises(ValueError, match="preflight requires|endpoint mismatch"):
        broker.check_preflight_endpoint(expected, ENDPOINT)


# --- CLI: offline checks -------------------------------------------------------


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "repo"
    examples = root / "examples"
    examples.mkdir(parents=True)
    (examples / "load.qvs").write_text(QVS, encoding="utf-8")
    (examples / "sheet.yaml").write_text(SHEET, encoding="utf-8")
    manifest = root / "Qlikfile.toml"
    manifest.write_text(
        'version = 1\n\n[targets.smoke]\nconnection = "work"\n'
        'script = "examples/load.qvs"\nsheets = "examples/sheet.yaml"\n',
        encoding="utf-8",
    )
    return root, manifest


@pytest.fixture(autouse=True)
def no_credentials(monkeypatch, tmp_path):
    monkeypatch.delenv("QLIX_POLICY_FILE", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "empty-config"))


def run_cli(capsys, argv):
    code = main(argv)
    out, err = capsys.readouterr()
    return code, out, err


def test_offline_check_passes_and_never_uses_credentials(project, capsys):
    root, manifest = project
    code, out, err = run_cli(capsys, ["app", "check", str(manifest)])
    report = json.loads(out)
    assert code == 0
    assert err == ""
    assert report["mode"] == "offline"
    assert report["manifest"]["version"] == 1
    assert report["status"] == "not_verified"
    assert report["failed"] == []
    ids = entry_ids(report["not_verified"])
    assert "targets.smoke.script.syntax" in ids
    assert "targets.smoke.render" in ids
    assert "targets.smoke.live" in ids
    assert "targets.smoke.script.digest" in entry_ids(report["passed"])
    assert "targets.smoke.structure" in entry_ids(report["passed"])


def test_offline_check_fails_on_invalid_yaml(project, capsys):
    root, manifest = project
    (root / "examples" / "sheet.yaml").write_text("version: 1\nsheets: [\n", encoding="utf-8")
    code, out, err = run_cli(capsys, ["app", "check", str(manifest)])
    report = json.loads(out)
    assert code == 2
    assert report["status"] == "failed"
    assert "targets.smoke.structure" in entry_ids(report["failed"])


def test_offline_check_fails_on_manifest_version(project, capsys):
    root, manifest = project
    manifest.write_text(
        'version = 2\n\n[targets.smoke]\nconnection = "work"\n'
        'script = "examples/load.qvs"\nsheets = "examples/sheet.yaml"\n',
        encoding="utf-8",
    )
    code, out, _ = run_cli(capsys, ["app", "check", str(manifest)])
    report = json.loads(out)
    assert code == 2
    assert report["failed"][0]["id"] == "manifest"


def test_missing_manifest_is_a_runtime_error(capsys, tmp_path):
    code, out, err = run_cli(capsys, ["app", "check", str(tmp_path / "absent.toml")])
    assert code == 1
    assert out == ""
    assert "No Qlikfile" in json.loads(err)["error"]


def test_unknown_target_is_a_usage_error(project, capsys):
    root, manifest = project
    code, _, err = run_cli(capsys, ["app", "check", str(manifest), "--target", "absent"])
    assert code == 1
    assert "has no target 'absent'" in json.loads(err)["error"]


def test_app_usage_error_exits_one_but_legacy_usage_still_exits_two(capsys):
    code, _, _ = run_cli(capsys, ["app", "check", "--bogus"])
    assert code == 1
    with pytest.raises(SystemExit) as exc:
        main(["direct", "apps", "--bogus"])
    assert exc.value.code == 2


# --- CLI: live preflight through the broker -----------------------------------


def sso_policy(tmp_path, *, body=None):
    directory = tmp_path / "trusted"
    directory.mkdir(exist_ok=True)
    path = directory / "policy.toml"
    path.write_text(
        body
        or f"""version = 1

[targets.smoke]
transport = "sso"
connection = "work"
endpoint = "{ENDPOINT}"
apps = ["{APP}"]
capabilities = ["read"]
""",
        encoding="utf-8",
    )
    return path


def preflight_reply(
    *, app_id=APP, live=DIGEST, match=True, passed=None, failed=None, not_verified=None
):
    return {
        "appId": app_id,
        "scriptSha256": live,
        "trackedScriptSha256": DIGEST,
        "scriptMatch": match,
        "passed": passed or [{"id": "script.digest", "detail": "ok"}],
        "failed": failed or [],
        "not_verified": not_verified or [],
    }


class FakeBroker:
    """A receiving broker that enforces the endpoint binding like the real one."""

    def __init__(self, *, status_url=ENDPOINT, served_url=ENDPOINT, reply=None, state="ready"):
        self.status_url = status_url
        self.served_url = served_url
        self.reply = reply
        self.state = state
        self.calls = []

    def __call__(self, name, *, timeout=75, **request):
        self.calls.append(request)
        if request["op"] == "status":
            return {"url": self.status_url, "state": self.state}
        if request["op"] == "preflight_app":
            broker.check_preflight_endpoint(request.get("endpoint"), self.served_url)
            return self.reply
        raise AssertionError(f"unexpected broker op {request['op']!r}")


def enable_policy(monkeypatch, path):
    monkeypatch.setenv("QLIX_POLICY_FILE", str(path))


def test_live_preflight_reports_target_and_script(project, capsys, monkeypatch, tmp_path):
    root, manifest = project
    enable_policy(monkeypatch, sso_policy(tmp_path))
    fake = FakeBroker(reply=preflight_reply())
    monkeypatch.setattr(broker, "ask", fake)
    code, out, err = run_cli(capsys, ["app", "check", str(manifest), "--target", "smoke"])
    report = json.loads(out)
    assert code == 0
    assert err == ""
    assert report["mode"] == "live"
    assert report["target"] == {
        "name": "smoke",
        "transport": "sso",
        "connection": "work",
        "appId": APP,
        "capabilities": ["read"],
    }
    assert report["script"] == {"liveSha256": DIGEST, "trackedSha256": DIGEST, "match": True}
    assert [call["op"] for call in fake.calls] == ["status", "preflight_app"]
    assert fake.calls[1]["app"] == APP
    assert fake.calls[1]["endpoint"] == ENDPOINT
    assert fake.calls[1]["tracked_sha256"] == DIGEST
    assert fake.calls[1]["text"] == SHEET


def test_live_preflight_exits_two_on_drift(project, capsys, monkeypatch, tmp_path):
    root, manifest = project
    enable_policy(monkeypatch, sso_policy(tmp_path))
    fake = FakeBroker(
        reply=preflight_reply(
            live=OTHER_DIGEST,
            match=False,
            passed=[],
            failed=[{"id": "script.digest", "detail": "differs"}],
            not_verified=[{"id": "fields.pending_reload", "detail": "pending"}],
        )
    )
    monkeypatch.setattr(broker, "ask", fake)
    code, out, _ = run_cli(capsys, ["app", "check", str(manifest), "--target", "smoke"])
    report = json.loads(out)
    assert code == 2
    assert report["status"] == "failed"
    assert "script.digest" in entry_ids(report["failed"])
    assert "fields.pending_reload" in entry_ids(report["not_verified"])


def test_live_preflight_refuses_a_reconnected_other_endpoint(
    project, capsys, monkeypatch, tmp_path
):
    root, manifest = project
    enable_policy(monkeypatch, sso_policy(tmp_path))
    # The status reply still names the policy endpoint, then the connection is
    # re-bound before the preflight request reaches the broker.
    fake = FakeBroker(served_url="https://other.example.com", reply=preflight_reply())
    monkeypatch.setattr(broker, "ask", fake)
    code, out, err = run_cli(capsys, ["app", "check", str(manifest), "--target", "smoke"])
    assert code == 1
    assert out == ""
    assert "endpoint mismatch" in json.loads(err)["error"]


def test_live_preflight_refuses_an_inconsistent_broker_reply(
    project, capsys, monkeypatch, tmp_path
):
    root, manifest = project
    enable_policy(monkeypatch, sso_policy(tmp_path))
    fake = FakeBroker(reply=preflight_reply(app_id="00000000-0000-0000-0000-000000000009"))
    monkeypatch.setattr(broker, "ask", fake)
    code, _, err = run_cli(capsys, ["app", "check", str(manifest), "--target", "smoke"])
    assert code == 1
    assert "another app identity" in json.loads(err)["error"]


def test_live_preflight_stays_read_only_with_a_write_grant(project, capsys, monkeypatch, tmp_path):
    root, manifest = project
    policy = sso_policy(
        tmp_path,
        body=f"""version = 1

[targets.smoke]
transport = "sso"
connection = "work"
endpoint = "{ENDPOINT}"
apps = ["{APP}"]
capabilities = ["read", "frontend_apply"]
""",
    )
    enable_policy(monkeypatch, policy)
    fake = FakeBroker(reply=preflight_reply())
    monkeypatch.setattr(broker, "ask", fake)
    code, out, err = run_cli(capsys, ["app", "check", str(manifest), "--target", "smoke"])
    assert code == 0
    assert err == ""
    assert json.loads(out)["target"]["capabilities"] == ["frontend_apply", "read"]
    assert [request["op"] for request in fake.calls] == ["status", "preflight_app"]


def test_live_preflight_refuses_an_unknown_policy_target(project, capsys, monkeypatch, tmp_path):
    root, manifest = project
    policy = sso_policy(
        tmp_path,
        body=f"""version = 1

[targets.other]
transport = "sso"
connection = "work"
endpoint = "{ENDPOINT}"
apps = ["{APP}"]
capabilities = ["read"]
""",
    )
    enable_policy(monkeypatch, policy)
    fake = FakeBroker(reply=preflight_reply())
    monkeypatch.setattr(broker, "ask", fake)
    code, _, err = run_cli(capsys, ["app", "check", str(manifest), "--target", "smoke"])
    assert code == 1
    assert "has no target 'smoke'" in json.loads(err)["error"]
    assert fake.calls == []


# --- CLI: live preflight through direct certificates --------------------------


class FakeDocumentSession:
    def __init__(self, document, script):
        self.document = document
        self.script = script
        self.opened = []
        self.rpc_methods = []

    async def open_doc(self, app_id):
        self.opened.append(app_id)
        return self.document

    async def rpc(self, handle, method, params=None, timeout_ms=None):
        self.rpc_methods.append(method)
        assert method == "GetScript"
        return {"qReturn": {"qScript": self.script}}


def direct_policy(tmp_path, cert_dir, *, credentials=True):
    if credentials:
        # Policy resolution now proves the PEM files exist for reads too.
        cert_dir.mkdir(parents=True, exist_ok=True)
        for name in ("root.pem", "client.pem", "client_key.pem"):
            (cert_dir / name).touch()
            (cert_dir / name).chmod(0o600)
    directory = tmp_path / "trusted"
    directory.mkdir(exist_ok=True)
    path = directory / "policy.toml"
    path.write_text(
        f"""version = 1

[targets.smoke]
transport = "direct"
connection = "work"
engine_url = "wss://engine.invalid:4747"
cert_dir = "{cert_dir}"
user_directory = "corp"
user_id = "job"
apps = ["{APP}"]
capabilities = ["read"]
""",
        encoding="utf-8",
    )
    return path


def test_live_direct_preflight_uses_only_read_rpcs(project, capsys, monkeypatch, tmp_path):
    root, manifest = project
    cert_dir = tmp_path / "certs"
    enable_policy(monkeypatch, direct_policy(tmp_path, cert_dir))
    session = FakeDocumentSession(FakeDocument(), QVS)

    @asynccontextmanager
    async def fake_certificate_session(*_args, **_kwargs):
        yield session

    monkeypatch.setattr(certificate, "certificate_session", fake_certificate_session)
    code, out, err = run_cli(capsys, ["app", "check", str(manifest), "--target", "smoke"])
    report = json.loads(out)
    assert code == 0
    assert err == ""
    assert report["target"]["transport"] == "direct"
    assert report["target"]["appId"] == APP
    # Syntax, reload, and render stay unverified, so a live preflight is never
    # reported as a full pass even when no check fails.
    assert report["status"] == "not_verified"
    assert report["failed"] == []
    assert session.opened == [APP]
    assert session.rpc_methods == ["GetScript"]


def test_live_direct_preflight_reports_missing_field_as_unverified(
    project, capsys, monkeypatch, tmp_path
):
    root, manifest = project
    cert_dir = tmp_path / "certs"
    enable_policy(monkeypatch, direct_policy(tmp_path, cert_dir))
    session = FakeDocumentSession(FakeDocument(fields=()), QVS)

    @asynccontextmanager
    async def fake_certificate_session(*_args, **_kwargs):
        yield session

    monkeypatch.setattr(certificate, "certificate_session", fake_certificate_session)
    code, out, _ = run_cli(capsys, ["app", "check", str(manifest), "--target", "smoke"])
    report = json.loads(out)
    assert code == 0
    assert report["status"] == "not_verified"
    assert "fields.not_verified" in entry_ids(report["not_verified"])


def test_live_direct_preflight_reports_drift_as_failure(project, capsys, monkeypatch, tmp_path):
    root, manifest = project
    cert_dir = tmp_path / "certs"
    enable_policy(monkeypatch, direct_policy(tmp_path, cert_dir))
    session = FakeDocumentSession(FakeDocument(), QVS + "// changed\n")

    @asynccontextmanager
    async def fake_certificate_session(*_args, **_kwargs):
        yield session

    monkeypatch.setattr(certificate, "certificate_session", fake_certificate_session)
    code, out, _ = run_cli(capsys, ["app", "check", str(manifest), "--target", "smoke"])
    report = json.loads(out)
    assert code == 2
    assert "script.digest" in entry_ids(report["failed"])


def test_live_direct_requires_an_existing_certificate_directory(
    project, capsys, monkeypatch, tmp_path
):
    root, manifest = project
    enable_policy(monkeypatch, direct_policy(tmp_path, tmp_path / "absent", credentials=False))
    code, _, err = run_cli(capsys, ["app", "check", str(manifest), "--target", "smoke"])
    assert code == 1
    # A direct read now proves the credential exists before opening a session.
    assert "No PEM credential file at" in json.loads(err)["error"]
    assert "absent/root.pem" in json.loads(err)["error"]


def test_checked_in_example_manifest_passes_offline(capsys):
    examples = Path(__file__).resolve().parents[1] / "examples"
    code, out, err = run_cli(capsys, ["app", "check", str(examples / "Qlikfile.toml")])
    assert code == 0
    assert err == ""
    report = json.loads(out)
    assert report["mode"] == "offline"
    assert report["failed"] == []
    assert "targets.smoke.structure" in entry_ids(report["passed"])


def test_offline_check_reports_static_lineage_per_target(project, capsys):
    _root, manifest = project
    code, out, _err = run_cli(capsys, ["app", "check", str(manifest)])
    report = json.loads(out)
    assert code == 0
    lineage = report["lineage"]["smoke"]
    assert [table["name"] for table in lineage["tables"]] == ["SmokeData"]
    ids = {entry["id"] for entry in report["passed"]}
    assert "targets.smoke.script.lineage" in ids


def test_offline_check_fails_when_the_script_includes_a_missing_file(tmp_path, capsys):
    root = tmp_path / "repo"
    examples = root / "examples"
    examples.mkdir(parents=True)
    (examples / "load.qvs").write_text("INCLUDE [absent.qvs];\n", encoding="utf-8")
    (examples / "sheet.yaml").write_text(SHEET, encoding="utf-8")
    manifest = root / "Qlikfile.toml"
    manifest.write_text(
        'version = 1\n\n[targets.smoke]\nconnection = "work"\n'
        'script = "examples/load.qvs"\nsheets = "examples/sheet.yaml"\n',
        encoding="utf-8",
    )
    code, out, _err = run_cli(capsys, ["app", "check", str(manifest)])
    report = json.loads(out)
    assert code == 2
    assert report["status"] == "failed"
    assert any(entry["id"] == "targets.smoke.script.lineage" for entry in report["failed"])


def test_offline_check_accepts_a_dynamic_include(tmp_path, capsys):
    root = tmp_path / "repo"
    examples = root / "examples"
    examples.mkdir(parents=True)
    (examples / "load.qvs").write_text(
        "SET vFile = 'a.qvs';\n$(Must_Include=$(vFile));\n", encoding="utf-8"
    )
    (examples / "sheet.yaml").write_text(SHEET, encoding="utf-8")
    manifest = root / "Qlikfile.toml"
    manifest.write_text(
        'version = 1\n\n[targets.smoke]\nconnection = "work"\n'
        'script = "examples/load.qvs"\nsheets = "examples/sheet.yaml"\n',
        encoding="utf-8",
    )
    code, out, _err = run_cli(capsys, ["app", "check", str(manifest)])
    report = json.loads(out)
    assert code == 0
    assert any(entry["id"] == "targets.smoke.script.lineage" for entry in report["passed"])


def build_project(root, scripts: dict[str, str], targets: list[str]) -> Path:
    examples = root / "examples"
    examples.mkdir(parents=True, exist_ok=True)
    (examples / "sheet.yaml").write_text(SHEET, encoding="utf-8")
    for name, text in scripts.items():
        (examples / f"{name}.qvs").write_text(text, encoding="utf-8")
    lines = ["version = 1"]
    for name in targets:
        lines += [
            "",
            f"[targets.{name}]",
            'connection = "work"',
            f'script = "examples/{name}.qvs"',
            'sheets = "examples/sheet.yaml"',
        ]
    manifest = root / "Qlikfile.toml"
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return manifest


def test_offline_check_keeps_exit_zero_for_unresolved_references(tmp_path, capsys):
    root = tmp_path / "repo"
    manifest = build_project(
        root, {"one": "T:\nLOAD '$(vInjected)' as X FROM [lib://a.qvd] (qvd);\n"}, ["one"]
    )
    code, out, _err = run_cli(capsys, ["app", "check", str(manifest)])
    report = json.loads(out)
    assert code == 0
    assert report["failed"] == []
    assert [item["name"] for item in report["lineage"]["one"]["unresolved"]] == ["vInjected"]


def test_offline_check_reports_every_target(tmp_path, capsys):
    root = tmp_path / "repo"
    manifest = build_project(
        root,
        {"one": "A:\nLOAD 1 as X;\n", "two": "B:\nLOAD 2 as Y;\n"},
        ["one", "two"],
    )
    code, out, _err = run_cli(capsys, ["app", "check", str(manifest)])
    report = json.loads(out)
    assert code == 0
    assert sorted(report["lineage"]) == ["one", "two"]
    assert [table["name"] for table in report["lineage"]["two"]["tables"]] == ["B"]


def test_offline_check_always_carries_a_lineage_map(tmp_path, capsys):
    root = tmp_path / "repo"
    manifest = build_project(root, {}, ["missing"])
    code, out, _err = run_cli(capsys, ["app", "check", str(manifest)])
    report = json.loads(out)
    assert code == 2
    assert report["lineage"] == {}
    assert [entry["id"] for entry in report["failed"]] == ["manifest"]


def test_offline_check_reports_one_failure_per_issue_code(tmp_path, capsys):
    root = tmp_path / "repo"
    manifest = build_project(
        root, {"one": "INCLUDE [absent-a.qvs];\nINCLUDE [absent-b.qvs];\n"}, ["one"]
    )
    code, out, _err = run_cli(capsys, ["app", "check", str(manifest)])
    report = json.loads(out)
    assert code == 2
    lineage_failures = [
        entry for entry in report["failed"] if entry["id"] == "targets.one.script.lineage"
    ]
    assert len(lineage_failures) == 1
    assert "missing_include" in lineage_failures[0]["detail"]
    assert "one.qvs:1" in lineage_failures[0]["detail"]
    assert "one.qvs:2" in lineage_failures[0]["detail"]


def test_offline_check_does_not_read_includes_outside_the_manifest(tmp_path, capsys):
    root = tmp_path / "repo"
    outside = tmp_path / "outside.qvs"
    outside.write_text("SET vOutside = 1;\n", encoding="utf-8")
    manifest = build_project(root, {"one": "INCLUDE [../../outside.qvs];\n"}, ["one"])
    code, out, _err = run_cli(capsys, ["app", "check", str(manifest)])
    report = json.loads(out)
    assert code == 0
    includes = report["lineage"]["one"]["includes"]
    assert [(entry["status"], entry["resolved"]) for entry in includes] == [("external", None)]
    assert str(outside) not in out


def test_offline_qvd_lineage_reports_candidates_and_never_resolves_paths(tmp_path, capsys):
    manifest = build_project(
        tmp_path,
        {
            "producer": (
                "T:\nLOAD 1 as X;\n"
                "STORE T INTO [lib://Data/shared.qvd] (qvd);\n"
                "STORE T INTO [lib://Data/ambiguous.qvd] (qvd);\n"
                "STORE T INTO [lib://Data/other-connection.qvd] (qvd);\n"
                "STORE T INTO [lib://Data/self.qvd] (qvd);\n"
                "LOAD X FROM [lib://Data/self.qvd] (qvd);\n"
            ),
            "second": "T:\nLOAD 1 as X;\nSTORE T INTO [lib://Data/ambiguous.qvd] (qvd);\n",
            "reader": (
                "LOAD X FROM [lib://Data/shared.qvd] (qvd);\n"
                "LOAD X FROM [lib://Data/ambiguous.qvd] (qvd);\n"
                "LOAD X FROM [lib://data/shared.qvd] (qvd);\n"
                "LOAD X FROM [$(vPath)/shared.qvd] (qvd);\n"
                "LOAD X FROM [lib://Data/*.qvd] (qvd);\n"
                "LOAD X FROM [./shared.qvd] (qvd);\n"
            ),
            "isolated": "LOAD X FROM [lib://Data/other-connection.qvd] (qvd);\n",
        },
        ["reader", "second", "producer", "isolated"],
    )
    manifest.write_text(
        manifest.read_text().replace(
            '[targets.isolated]\nconnection = "work"', '[targets.isolated]\nconnection = "other"'
        )
    )
    code, out, _err = run_cli(capsys, ["app", "check", str(manifest)])
    assert code == 0
    lineage = json.loads(out)["qvdLineage"]
    assert lineage["incompleteTargets"] == []
    assert [item["reason"] for item in lineage["excluded"]] == [
        "dynamic",
        "wildcard",
        "not-library-path",
    ]
    groups = {(item["connection"], item["path"]): item for item in lineage["groups"]}
    assert {key: value["status"] for key, value in groups.items()} == {
        ("work", "lib://Data/shared.qvd"): "cross-target-candidate",
        ("work", "lib://Data/ambiguous.qvd"): "multiple-producer-targets",
        ("work", "lib://Data/other-connection.qvd"): "unmatched",
        ("other", "lib://Data/other-connection.qvd"): "unmatched",
        ("work", "lib://Data/self.qvd"): "same-target-only",
        ("work", "lib://data/shared.qvd"): "unmatched",
    }
    match = groups["work", "lib://Data/shared.qvd"]
    assert [(site["target"], site["line"]) for site in match["producers"]] == [("producer", 3)]
    assert [(site["target"], site["line"]) for site in match["consumers"]] == [("reader", 1)]
    assert match["consumers"][0]["file"].endswith("reader.qvs")


def test_offline_qvd_lineage_excludes_incomplete_script_evidence(tmp_path, capsys):
    manifest = build_project(
        tmp_path,
        {
            "broken": (
                "INCLUDE [absent.qvs];\nT:\nLOAD 1 as X;\n"
                "STORE T INTO [lib://Data/shared.qvd] (qvd);\n"
            ),
            "reader": "LOAD X FROM [lib://Data/shared.qvd] (qvd);\n",
        },
        ["broken", "reader"],
    )
    code, out, _err = run_cli(capsys, ["app", "check", str(manifest)])
    assert code == 2
    lineage = json.loads(out)["qvdLineage"]
    assert lineage["incompleteTargets"] == ["broken"]
    assert len(lineage["groups"]) == 1
    assert lineage["groups"][0]["producers"] == []
    assert lineage["groups"][0]["status"] == "unmatched"


def test_qvd_prefix_assumptions_are_scoped_and_preserve_original_references(tmp_path, capsys):
    manifest = build_project(
        tmp_path,
        {
            "producer": "T:\nLOAD 1 as X;\nSTORE T INTO [$(vMart)ready.qvd] (qvd);\n",
            "reader": (
                "LOAD X FROM [$(vMart)ready.qvd] (qvd);\n"
                "LOAD X FROM [$(vMart)$(vFile).qvd] (qvd);\n"
                "LOAD X FROM [$(vMart)../ready.qvd] (qvd);\n"
            ),
            "other": "LOAD X FROM [$(vMart)ready.qvd] (qvd);\n",
        },
        ["producer", "reader", "other"],
    )
    args = ["app", "check", str(manifest)]
    code, out, _err = run_cli(capsys, args)
    unbound = json.loads(out)
    assert code == 0
    assert unbound["qvdLineage"]["groups"] == []
    code, out, _err = run_cli(
        capsys,
        args
        + [
            "--qvd-prefix",
            "reader.vMart=lib://Shared Data/mart/",
            "--qvd-prefix",
            "producer.vMart=lib://Shared Data/mart/",
        ],
    )
    assert code == 0
    bound = json.loads(out)
    assert {k: v for k, v in bound.items() if k != "qvdLineage"} == {
        k: v for k, v in unbound.items() if k != "qvdLineage"
    }
    report = bound["qvdLineage"]
    assert [item["target"] for item in report["assumedPrefixes"]] == ["producer", "reader"]
    (group,) = report["groups"]
    assert group["status"] == "cross-target-candidate"
    assert group["path"] == "lib://Shared Data/mart/ready.qvd"
    assert group["producers"][0]["originalPath"] == "$(vMart)ready.qvd"
    assert group["consumers"][0]["originalPath"] == "$(vMart)ready.qvd"
    assert [(item["target"], item["line"]) for item in report["excluded"]] == [
        ("other", 1),
        ("reader", 2),
        ("reader", 3),
    ]


@pytest.mark.parametrize(
    "options",
    [
        ["--qvd-prefix", "unknown.vMart=lib://Shared/"],
        ["--qvd-prefix", "smoke.vMart=lib://Shared"],
        ["--qvd-prefix", "smoke.vMart=lib://Shared/*/"],
        ["--qvd-prefix", "smoke.vMart=lib://Shared/../"],
        ["--qvd-prefix", "smoke.vMart=lib://Shared/", "--qvd-prefix", "smoke.vMart=lib://Other/"],
    ],
)
def test_qvd_prefix_rejects_invalid_assumptions(project, capsys, options):
    _, manifest = project
    code, out, err = run_cli(capsys, ["app", "check", str(manifest), *options])
    assert code == 1
    assert not out
    assert "--qvd-prefix" in err


def test_qvd_prefix_is_incompatible_with_live_preflight(tmp_path, capsys):
    manifest = build_project(tmp_path, {"smoke": QVS}, ["smoke"])
    code, out, err = run_cli(
        capsys,
        ["app", "check", str(manifest), "--target", "smoke", "--qvd-prefix", "smoke.v=lib://Data/"],
    )
    assert code == 1
    assert not out
    assert "not allowed with argument --target" in err


def test_manifest_lint_scopes_qvd_evidence_to_the_named_target(tmp_path, capsys):
    uri = "lib://Finance/orders.qvd"
    qvs = f"LOAD Num#(Amount) AS Total FROM [{uri}] (qvd);\n"
    manifest = build_project(tmp_path / "repo", {"one": qvs, "two": qvs}, ["one", "two"])
    qvd = tmp_path / "orders.qvd"
    qvd.write_bytes(
        b"<QvdTableHeader><Fields><QvdFieldHeader><FieldName>Amount</FieldName>"
        b"<NumberFormat><Type>REAL</Type></NumberFormat></QvdFieldHeader>"
        b"</Fields></QvdTableHeader>\r\n\x00"
    )
    args = ["app", "check", str(manifest), "--lint-scripts", "--qvd-source", f"one={uri}={qvd}"]
    code, out, err = run_cli(capsys, args)
    assert code == 2, err
    report = json.loads(out)
    assert report["status"] == "failed"
    assert "targets.one.script.lint" in entry_ids(report["failed"])
    assert "targets.two.script.lint" in entry_ids(report["not_verified"])
    scripts = report["scriptLint"]
    assert scripts["one"]["findings"][0]["code"] == "redundant_type_interpretation"
    assert not scripts["two"]["findings"]
    assert scripts["two"]["notes"][0]["code"] == "qvd_source_unverified"

    # No policy is configured: the same lint failure must occur before policy or live preflight.
    code, out, err = run_cli(capsys, [*args, "--target", "one"])
    assert code == 2, err
    live_report = json.loads(out)
    assert "policy" not in live_report
    assert list(live_report["scriptLint"]) == ["one"]


def test_app_check_lint_uses_explicit_reference_and_preserves_warnings(project, tmp_path, capsys):
    from qlix.reference import build_payload, write_reference

    root, manifest = project
    (root / "examples/load.qvs").write_text("LOAD Abs(1) AS SmokeValue;\n", encoding="utf-8")
    ref = tmp_path / "reference.json"
    write_reference(
        ref,
        build_payload(
            [{"name": "fAbs", "group": "NUM", "signature": "num fAbs (x)"}],
            engine_version="fixture",
        ),
    )
    code, out, err = run_cli(
        capsys, ["app", "check", str(manifest), "--lint-scripts", "--lint-ref", str(ref)]
    )
    assert code == 0, err
    report = json.loads(out)
    assert "targets.smoke.script.lint" in entry_ids(report["not_verified"])
    findings = report["scriptLint"]["smoke"]["findings"]
    assert len(findings) == 1 and findings[0]["code"] == "unknown_function"
    assert "fAbs" in findings[0]["message"]


def test_manifest_lints_nested_local_includes_with_file_and_line(project, capsys):
    root, manifest = project
    entries = root / "examples"
    modules = entries / "modules"
    modules.mkdir()
    (entries / "load.qvs").write_text("INCLUDE [modules/a.qvs];\nINCLUDE [modules/b.qvs];\n")
    (modules / "a.qvs").write_text("INCLUDE [b.qvs];\n")
    (modules / "b.qvs").write_text(
        "// fixture\nLOAD Num#(Amount) AS Total FROM [relative.qvd] (qvd);\n"
    )
    (modules / "relative.qvd").write_bytes(
        b"<QvdTableHeader><Fields><QvdFieldHeader><FieldName>Amount</FieldName>"
        b"<NumberFormat><Type>REAL</Type></NumberFormat></QvdFieldHeader>"
        b"</Fields></QvdTableHeader>\r\n\x00"
    )
    code, out, err = run_cli(capsys, ["app", "check", str(manifest), "--lint-scripts"])
    assert code == 2, err
    report = json.loads(out)
    assert "targets.smoke.script.lint" in entry_ids(report["failed"])
    lint = report["scriptLint"]["smoke"]
    assert not lint["findings"]
    included = lint["includes"]
    assert [Path(item["file"]).name for item in included] == ["a.qvs", "b.qvs"]
    assert included[1]["findings"][0]["code"] == "redundant_type_interpretation"
    assert included[1]["findings"][0]["line"] == 2


def test_manifest_lint_does_not_read_external_includes_or_automatic_qvd(project, tmp_path, capsys):
    root, manifest = project
    outside = tmp_path / "private.qvs"
    outside.write_text("LOAD Num#(PrivateOutside) FROM [data.qvd] (qvd);\n")
    (tmp_path / "data.qvd").write_bytes(b"not a QVD and must not be inspected")
    (root / "examples/link.qvd").symlink_to(tmp_path / "data.qvd")
    (root / "examples/load.qvs").write_text(
        f"INCLUDE [{outside}];\nLOAD Num#(Amount) FROM [link.qvd] (qvd);\n"
    )
    code, out, err = run_cli(capsys, ["app", "check", str(manifest), "--lint-scripts"])
    assert code == 0, err
    assert "PrivateOutside" not in out
    report = json.loads(out)
    lint = report["scriptLint"]["smoke"]
    assert lint["includesNotVerified"] is True
    assert "includes" not in lint
    assert lint["notes"] == [
        {
            "code": "qvd_source_unverified",
            "line": 2,
            "interpretationCalls": [{"function": "Num#", "line": 2, "column": 6}],
        }
    ]


def test_formula_check_reports_property_locations_without_formula_text(project, capsys):
    root, manifest = project
    (root / "examples/sheet.yaml").write_text(
        SHEET.replace("Sum(SmokeValue)", "Sum(PrivateAmount) +"), encoding="utf-8"
    )
    code, out, err = run_cli(capsys, ["app", "check", str(manifest)])
    assert code == 2, err
    report = json.loads(out)
    failure = next(row for row in report["failed"] if row["id"] == "targets.smoke.structure")
    assert failure["locations"] == ["measures.total.expression"]
    assert "missing operand" in failure["detail"]
    assert "PrivateAmount" not in out + err


@pytest.mark.parametrize("rejected", [False, True])
def test_app_check_syntax_is_transient_and_uses_exact_candidate(
    project, tmp_path, monkeypatch, capsys, rejected
):
    root, manifest = project
    candidate = QVS.replace("\n", "\r\n").encode("utf-8")
    (root / "examples/load.qvs").write_bytes(candidate)
    cert_dir = tmp_path / "certs"
    policy = direct_policy(tmp_path, cert_dir)
    policy.write_text(policy.read_text().replace('["read"]', '["read", "script_syntax"]'))
    enable_policy(monkeypatch, policy)
    observed = FakeDocumentSession(FakeDocument(), QVS)
    calls = []
    sessions = []

    class Transient:
        async def rpc(self, handle, method, params=None):
            calls.append((handle, method))
            if method == "CreateSessionApp":
                return {"qHandle": 9, "qGenericId": "SessionApp_syntax"}
            if method == "SetScript":
                self.staged = params[0]
                assert self.staged.encode("utf-8") == candidate
                return {}
            if method == "GetScript":
                return {"qScript": self.staged}
            assert method == "CheckScriptSyntax"
            return {
                "qErrors": [{"qLineInTab": 0, "qColInLine": 1, "privateMessage": "not output"}]
                if rejected
                else []
            }

    @asynccontextmanager
    async def session(*args, **kwargs):
        sessions.append(kwargs["app"])
        yield Transient() if len(sessions) == 1 else observed

    monkeypatch.setattr(certificate, "certificate_session", session)
    args = ["app", "check", str(manifest), "--target", "smoke", "--check-script-syntax"]
    code, out, err = run_cli(capsys, args)
    assert code == (2 if rejected else 0), err
    report = json.loads(out)
    assert "not output" not in out + err
    assert calls == [
        (-1, "CreateSessionApp"),
        (9, "SetScript"),
        (9, "GetScript"),
        (9, "CheckScriptSyntax"),
    ]
    check_id = "targets.smoke.script.syntax"
    assert check_id not in entry_ids(report["not_verified"])
    exact = sha256(candidate).hexdigest()
    normalized = sha256(QVS.encode("utf-8")).hexdigest()
    tracked = next(row for row in report["passed"] if row["id"] == "targets.smoke.script.digest")
    assert exact != normalized and tracked["detail"] == f"tracked sha256 {normalized}"
    assert report["scriptSyntax"]["scriptSha256"] == exact
    if rejected:
        assert observed.opened == [] and len(sessions) == 1
        assert check_id in entry_ids(report["failed"])
        assert report["scriptSyntax"]["syntaxLocations"] == [{"qLineInTab": 0, "qColInLine": 1}]
    else:
        assert observed.opened == [APP] and len(sessions) == 2
        assert report["status"] == "not_verified"  # Neither reload nor rendering was checked.
        assert check_id in entry_ids(report["passed"])


def test_app_check_syntax_requires_explicit_target_and_grant(
    project, tmp_path, monkeypatch, capsys
):
    _, manifest = project
    args = ["app", "check", str(manifest), "--check-script-syntax"]
    code, _, err = run_cli(capsys, args)
    assert code == 1 and "requires a policy-bound --target" in err
    enable_policy(monkeypatch, direct_policy(tmp_path, tmp_path / "certs"))
    code, _, err = run_cli(capsys, [*args, "--target", "smoke"])
    assert code == 1 and "does not grant 'script_syntax'" in err


def test_manifest_applies_qvd_prefix_assumption_only_to_its_target(tmp_path, capsys):
    qvs = "LOAD Num#(Amount) AS Total FROM [$(vRoot)orders.qvd] (qvd);\n"
    manifest = build_project(tmp_path / "repo", {"one": qvs, "two": qvs}, ["one", "two"])
    schema = tmp_path / "orders.schema.json"
    schema.write_text(
        json.dumps(
            {
                "kind": "qlix/qvd-schema",
                "schemaVersion": 1,
                "fields": [{"name": "Amount", "type": "numeric"}],
            }
        ),
        encoding="utf-8",
    )
    code, out, err = run_cli(
        capsys,
        [
            "app",
            "check",
            str(manifest),
            "--lint-scripts",
            "--qvd-prefix",
            "one.vRoot=lib://Finance/",
            "--qvd-source",
            f"one=lib://Finance/orders.qvd={schema}",
            "--qvd-source",
            f"two=lib://Finance/orders.qvd={schema}",
        ],
    )
    assert code == 2, err
    report = json.loads(out)
    assert entry_ids(report["failed"]) == ["targets.one.script.lint"]
    assert report["scriptLint"]["one"]["findings"][0]["code"] == "redundant_type_interpretation"
    assert not report["scriptLint"]["two"]["findings"]
    assert report["scriptLint"]["two"]["notes"][0]["code"] == "qvd_source_unverified"


def test_ci_can_require_qvd_evidence_before_resolving_any_live_policy(project, capsys):
    root, manifest = project
    (root / "examples/load.qvs").write_text("LOAD Amount FROM [lib://Fixture/orders.qvd] (qvd);\n")
    args = [
        "app",
        "check",
        str(manifest),
        "--lint-scripts",
        "--require-qvd-evidence",
        "--target",
        "smoke",
    ]
    code, out, err = run_cli(capsys, args)
    assert code == 2, err
    report = json.loads(out)
    assert "policy" not in report
    assert report["scriptLint"]["smoke"]["findings"][0]["code"] == "qvd_evidence_missing"
    evidence = report["scriptLint"]["smoke"]["qvdEvidence"]
    assert evidence["missingBindings"][0]["uri"] == "lib://Fixture/orders.qvd"
    assert evidence["missingBindings"][0]["firstLocation"]["file"].endswith("/examples/load.qvs")


@pytest.mark.parametrize(
    "mode", ["accepted", "rejected", "wrong_app", "wrong_endpoint", "wrong_digest", "no_grant"]
)
def test_sso_app_check_syntax_is_bound_to_policy_and_candidate(
    mode, project, tmp_path, capsys, monkeypatch
):
    _, manifest = project
    policy = sso_policy(tmp_path)
    if mode != "no_grant":
        policy.write_text(policy.read_text().replace('["read"]', '["read", "script_syntax"]'))
    enable_policy(monkeypatch, policy)
    calls = []

    def ask(connection, **request):
        assert connection == "work"
        calls.append(request["op"])
        if request["op"] == "status":
            return {"url": ENDPOINT, "state": "ready"}
        assert request["app"] == APP and request["endpoint"] == ENDPOINT
        if request["op"] == "check_script_for_target":
            assert request["text"] == QVS
            return {
                "endpoint": ENDPOINT if mode != "wrong_endpoint" else "https://else.invalid",
                "appId": APP if mode != "wrong_app" else "wrong",
                "syntax": {
                    "valid": mode != "rejected",
                    "errorCount": int(mode == "rejected"),
                    "scriptSha256": sha256(QVS.encode()).hexdigest()
                    if mode != "wrong_digest"
                    else "wrong",
                },
            }
        assert request["op"] == "preflight_app"
        return preflight_reply()

    monkeypatch.setattr(broker, "ask", ask)
    code, out, err = run_cli(
        capsys, ["app", "check", str(manifest), "--target", "smoke", "--check-script-syntax"]
    )
    expected = {"accepted": 0, "rejected": 2}.get(mode, 1)
    assert code == expected, err
    if mode == "no_grant":
        assert not calls
    elif mode == "accepted":
        assert calls == ["status", "check_script_for_target", "status", "preflight_app"]
        assert json.loads(out)["scriptSyntax"]["status"] == "accepted"
    else:
        assert calls == ["status", "check_script_for_target"]
        if mode == "rejected":
            assert json.loads(out)["scriptSyntax"]["status"] == "rejected"


def test_lint_config_replays_target_scoped_metadata_from_another_directory(
    project, tmp_path, monkeypatch, capsys
):
    root, manifest = project
    evidence = tmp_path / "metadata"
    evidence.mkdir()
    schema = evidence / "orders.schema.json"
    schema.write_text(
        json.dumps(
            {
                "kind": "qlix/qvd-schema",
                "schemaVersion": 1,
                "fields": [{"name": "Amount", "type": "numeric"}],
            }
        ),
        encoding="utf-8",
    )
    config = evidence / "lint.toml"
    config.write_text(
        'version = 1\n[targets.smoke.prefixes]\nvRoot = "lib://Finance/"\n'
        '[targets.smoke.qvds]\n"lib://Finance/orders.qvd" = "orders.schema.json"\n',
        encoding="utf-8",
    )
    (root / "examples/load.qvs").write_text("LOAD Num#(Amount) FROM [$(vRoot)orders.qvd] (qvd);\n")
    monkeypatch.chdir(root)
    code, out, err = run_cli(
        capsys,
        [
            "app",
            "check",
            str(manifest),
            "--lint-scripts",
            "--require-qvd-evidence",
            "--lint-config",
            str(config),
        ],
    )
    assert code == 2, err
    report = json.loads(out)
    assert report["lintConfig"] == {
        "file": str(config.resolve()),
        "sha256": sha256(config.read_bytes()).hexdigest(),
    }
    lint = report["scriptLint"]["smoke"]
    assert [finding["code"] for finding in lint["findings"]] == ["redundant_type_interpretation"]
    assert "qvdEvidence" not in lint
    assert lint["qvdInputs"] == [
        {"line": 1, "kind": "qvd-schema-json", "sha256": sha256(schema.read_bytes()).hexdigest()}
    ]
    schema.write_text(schema.read_text().replace('"numeric"', '"text"'), encoding="utf-8")
    code, out, err = run_cli(
        capsys,
        [
            "app",
            "check",
            str(manifest),
            "--lint-scripts",
            "--require-qvd-evidence",
            "--lint-config",
            str(config),
        ],
    )
    assert code == 0, err
    second = json.loads(out)
    assert second["lintConfig"] == report["lintConfig"]
    assert second["scriptLint"]["smoke"]["qvdInputs"][0]["sha256"] != lint["qvdInputs"][0]["sha256"]
    assert not second["scriptLint"]["smoke"]["findings"]


@pytest.mark.parametrize(
    "body",
    [
        'version = 1\nendpoint = "https://else.invalid"\n',
        'version = 1\nreference = "../outside.json"\n',
        'version = 1\nreference = "/outside.json"\n',
        "version = 1\n[targets.other]\n",
        'version = 1\n[targets.smoke.qvds]\n"lib://Finance/orders.qvd" = "orders.qvd"\n',
        'version = 1\n[targets.smoke]\ncapabilities = ["script_save"]\n',
        'version = 1\n[targets.smoke.prefixes]\n"v=lib://Foo/" = "lib://Bar/"\n',
    ],
)
def test_lint_config_refuses_paths_or_settings_outside_static_evidence(
    project, tmp_path, capsys, body
):
    _, manifest = project
    evidence = tmp_path / "metadata"
    evidence.mkdir()
    config = evidence / "lint.toml"
    config.write_text(body, encoding="utf-8")
    code, out, err = run_cli(
        capsys, ["app", "check", str(manifest), "--lint-scripts", "--lint-config", str(config)]
    )
    assert code == 1 and not out
    assert "Lint config" in json.loads(err)["error"]


def test_lint_config_refuses_metadata_symlink_outside_its_directory(project, tmp_path, capsys):
    _, manifest = project
    evidence = tmp_path / "metadata"
    evidence.mkdir()
    (tmp_path / "external.json").write_text("{}", encoding="utf-8")
    (evidence / "linked.json").symlink_to(tmp_path / "external.json")
    config = evidence / "lint.toml"
    config.write_text('version = 1\nreference = "linked.json"\n', encoding="utf-8")
    code, out, err = run_cli(
        capsys, ["app", "check", str(manifest), "--lint-scripts", "--lint-config", str(config)]
    )
    assert code == 1 and not out
    assert "stay within its directory" in json.loads(err)["error"]


def test_manifest_lint_checks_bad_fixed_and_missing_evidence(
    project, tmp_path, monkeypatch, capsys
):
    root, manifest = project
    evidence = root / "lint.toml"
    schema = root / "orders.schema.json"
    evidence.write_text(
        'version = 1\n[targets.smoke.qvds]\n"lib://Finance/orders.qvd" = "orders.schema.json"\n'
    )
    schema.write_text(
        json.dumps(
            {
                "kind": "qlix/qvd-schema",
                "schemaVersion": 1,
                "fields": [{"name": "Amount", "type": "numeric"}, {"name": "Day", "type": "date"}],
            }
        )
    )
    manifest.write_text(
        manifest.read_text().replace("version = 1", 'version = 1\nlint_evidence = "lint.toml"')
    )
    script = root / "examples/load.qvs"
    invalid = "LOAD Num#(Amount), Date#(Day) FROM [lib://Finance/orders.qvd] (qvd);\n"
    script.write_text(invalid)
    monkeypatch.chdir(tmp_path)
    argv = ["app", "check", str(manifest)]
    code, out, err = run_cli(capsys, argv)
    assert code == 2, err
    report = json.loads(out)
    assert report["lintConfig"]["sha256"] == sha256(evidence.read_bytes()).hexdigest()
    assert [f["code"] for f in report["scriptLint"]["smoke"]["findings"]] == [
        "redundant_type_interpretation",
        "redundant_type_interpretation",
    ]

    code, out, err = run_cli(capsys, [*argv, "--target", "smoke"])
    assert code == 2, err  # No policy is configured, so lint must run before resolution.
    assert json.loads(out)["failed"][0]["id"] == "targets.smoke.script.lint"

    script.write_text(invalid.replace("#", ""))
    code, out, err = run_cli(capsys, argv)
    assert code == 0, err
    assert json.loads(out)["status"] == "not_verified"

    script.write_text(invalid.replace("orders.qvd", "unmapped.qvd"))
    code, out, err = run_cli(capsys, argv)
    assert code == 2, err
    assert json.loads(out)["scriptLint"]["smoke"]["findings"][0]["code"] == "qvd_evidence_missing"

    code, out, err = run_cli(capsys, [*argv, "--lint-config", str(evidence)])
    assert code == 1 and not out
    assert "lint_evidence" in json.loads(err)["error"]


@pytest.mark.parametrize("path", ["../outside.toml", "linked.toml", "missing.toml"])
def test_manifest_lint_does_not_ignore_invalid_evidence_path(project, tmp_path, capsys, path):
    root, manifest = project
    outside = tmp_path / "outside.toml"
    outside.write_text("version = 1\n")
    (root / "linked.toml").symlink_to(outside)
    manifest.write_text(
        manifest.read_text().replace("version = 1", f'version = 1\nlint_evidence = "{path}"')
    )
    code, out, err = run_cli(capsys, ["app", "check", str(manifest)])
    assert code == 2, err
    assert "lint_evidence" in json.loads(out)["failed"][0]["detail"]


def test_lint_config_refuses_inline_evidence_overrides(project, tmp_path, capsys):
    _, manifest = project
    config = tmp_path / "lint.toml"
    config.write_text("version = 1\n", encoding="utf-8")
    code, _, err = run_cli(
        capsys,
        [
            "app",
            "check",
            str(manifest),
            "--lint-scripts",
            "--lint-config",
            str(config),
            "--lint-ref",
            "other.json",
        ],
    )
    assert code == 1
    assert "Do not combine" in json.loads(err)["error"]
