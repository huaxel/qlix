"""Policy resolution: trusted config grants access, the checkout never does."""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from uuid import UUID

import pytest

import qlix.policy as policy_mod
from qlix import broker
from qlix.direct_config import DirectProfile
from qlix.engine import certificate
from qlix.policy import (
    POLICY_FILE_ENV,
    CredentialFileMissing,
    PolicyError,
    PolicyFileMissing,
    ResolvedTarget,
    TargetRequest,
    UnsupportedOperationError,
    assert_trusted_policy_location,
    load_policy,
    open_read_only,
    policy_path,
    resolve_target,
)

APP = "00000000-0000-0000-0000-000000000001"
OTHER_APP = "00000000-0000-0000-0000-000000000002"
LETTER_APP = "00000000-0000-0000-0000-0000000000ab"
ENDPOINT = "https://qlik.example.com/proxy"

SSO_POLICY = f"""version = 1

[targets.smoke]
transport = "sso"
connection = "work"
endpoint = "{ENDPOINT}"
apps = ["{APP}"]
capabilities = ["read"]
"""


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    path = root / "Qlikfile.toml"
    path.write_text("version = 1\n", encoding="utf-8")
    return path


@pytest.fixture
def trusted(tmp_path):
    directory = tmp_path / "trusted"
    directory.mkdir()
    return directory / "policy.toml"


def write_policy(path, text, mode=0o600):
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


def resolve(policy, project, *, env=None, request=None, operation="read"):
    return resolve_target(
        request or TargetRequest(name="smoke", connection="work"),
        manifest_path=project,
        env={POLICY_FILE_ENV: str(policy), **(env or {})},
        operation=operation,
    )


def test_resolves_sso_target(trusted, project):
    resolved = resolve(write_policy(trusted, SSO_POLICY), project)
    assert resolved.transport == "sso"
    assert resolved.connection == "work"
    assert str(resolved.app_id) == APP
    assert resolved.endpoint == ENDPOINT
    assert resolved.capabilities == frozenset({"read"})
    assert resolved.policy_path == trusted
    resolved.require_operation("read")


def test_default_app_requires_one_scope(trusted, project):
    body = SSO_POLICY.replace(f'apps = ["{APP}"]', f'apps = ["{APP}", "{OTHER_APP}"]')
    with pytest.raises(PolicyError, match="scopes several apps"):
        resolve(write_policy(trusted, body), project)

    body += f'app = "{OTHER_APP}"\n'
    assert str(resolve(write_policy(trusted, body), project).app_id) == OTHER_APP


def test_manifest_app_must_be_in_scope(trusted, project):
    policy = write_policy(trusted, SSO_POLICY)
    resolved = resolve(
        policy,
        project,
        request=TargetRequest(name="smoke", connection="work", app=APP),
    )
    assert str(resolved.app_id) == APP
    with pytest.raises(PolicyError, match="not in the policy scope"):
        resolve(
            policy,
            project,
            request=TargetRequest(name="smoke", connection="work", app=OTHER_APP),
        )
    with pytest.raises(PolicyError, match="canonical lowercase UUID"):
        resolve(
            policy,
            project,
            request=TargetRequest(name="smoke", connection="work", app=LETTER_APP.upper()),
        )


def test_connection_mismatch_is_refused(trusted, project):
    with pytest.raises(PolicyError, match="requests connection 'other'"):
        resolve(
            write_policy(trusted, SSO_POLICY),
            project,
            request=TargetRequest(name="smoke", connection="other"),
        )


def test_unknown_target_is_refused(trusted, project):
    with pytest.raises(PolicyError, match="has no target 'missing'"):
        resolve(
            write_policy(trusted, SSO_POLICY),
            project,
            request=TargetRequest(name="missing", connection="work"),
        )


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("version = 2\n", "Unsupported policy version"),
        ("version = 1\nother = true\n", "unsupported top-level keys"),
        ("version = 1\n\ntargets = {}\n", "non-empty \\[targets\\]"),
        (
            SSO_POLICY.replace('capabilities = ["read"]', "capabilities = []"),
            "non-empty array of capability",
        ),
        (
            SSO_POLICY.replace('capabilities = ["read"]', 'capabilities = ["teleport"]'),
            "unknown capabilities",
        ),
        (SSO_POLICY.replace('transport = "sso"', 'transport = "ftp"'), "requires transport"),
        (
            SSO_POLICY.replace(f'endpoint = "{ENDPOINT}"', 'endpoint = "http://x"'),
            "invalid endpoint",
        ),
        (
            SSO_POLICY.replace(f'endpoint = "{ENDPOINT}"', 'endpoint = "https://x/app/abc"'),
            "invalid endpoint",
        ),
        (
            SSO_POLICY.replace('connection = "work"', 'connection = "bad name"'),
            "connection name is invalid",
        ),
        (SSO_POLICY.replace(f'apps = ["{APP}"]', "apps = []"), "non-empty apps"),
        (SSO_POLICY.replace(f'apps = ["{APP}"]', f'apps = ["{APP}", "{APP}"]'), "duplicate app"),
        (SSO_POLICY.replace(f'apps = ["{APP}"]', 'apps = ["nope"]'), "not a valid UUID"),
        (
            SSO_POLICY + 'app = "' + OTHER_APP + '"\n',
            "app is not in its apps scope",
        ),
        (SSO_POLICY + 'profile = "work"\n', "direct settings are not allowed"),
        (
            SSO_POLICY + 'engine_url = "wss://engine.invalid:4747"\n',
            "direct settings are not allowed",
        ),
        (SSO_POLICY + "unexpected = 1\n", "unsupported keys"),
    ],
)
def test_invalid_policy_is_refused(trusted, project, body, message):
    with pytest.raises(PolicyError, match=message):
        resolve(write_policy(trusted, body), project)


def test_policy_inside_the_manifest_directory_is_refused(project):
    policy = write_policy(project.parent / "policy.toml", SSO_POLICY)
    with pytest.raises(PolicyError, match="outside the tracked target directory"):
        resolve(policy, project)


def test_policy_inside_the_same_git_worktree_is_refused(tmp_path):
    root = tmp_path / "repo"
    work = root / "work"
    work.mkdir(parents=True)
    (root / ".git").mkdir()
    manifest = work / "Qlikfile.toml"
    manifest.write_text("version = 1\n", encoding="utf-8")
    config = root / "config"
    config.mkdir()
    policy = write_policy(config / "policy.toml", SSO_POLICY)
    with pytest.raises(PolicyError, match="outside the checked-out repository"):
        resolve(policy, manifest)


def test_policy_group_writable_is_refused(trusted, project):
    policy = write_policy(trusted, SSO_POLICY, mode=0o664)
    with pytest.raises(PolicyError, match="writable by group or others"):
        resolve(policy, project)


def test_relative_policy_override_is_refused(project):
    with pytest.raises(PolicyError, match="must be an absolute path"):
        resolve_target(
            TargetRequest(name="smoke", connection="work"),
            manifest_path=project,
            env={POLICY_FILE_ENV: "policy.toml"},
        )


def test_policy_discovery_uses_xdg_config(trusted, project, monkeypatch):
    (trusted.parent / "qlix").mkdir()
    discovered = write_policy(trusted.parent / "qlix" / "policy.toml", SSO_POLICY)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(trusted.parent))
    monkeypatch.delenv(POLICY_FILE_ENV, raising=False)
    assert policy_path() == discovered
    resolved = resolve_target(TargetRequest(name="smoke", connection="work"), manifest_path=project)
    assert str(resolved.app_id) == APP


def test_relative_xdg_is_refused(monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative/config")
    monkeypatch.delenv(POLICY_FILE_ENV, raising=False)
    with pytest.raises(PolicyError, match="XDG_CONFIG_HOME must be an absolute path"):
        policy_path()


def test_missing_policy_is_refused(project, tmp_path):
    with pytest.raises(PolicyError, match="No qlix policy file"):
        resolve(tmp_path / "trusted" / "policy.toml", project)


DIRECT_PROFILE = f"""version = 1

[targets.smoke]
transport = "direct"
connection = "work"
profile = "work"
apps = ["{APP}"]
capabilities = ["read"]
"""


@pytest.fixture
def direct_config(tmp_path, monkeypatch):
    config = tmp_path / "config"
    (config / "qlix").mkdir(parents=True)
    (config / "qlix" / "config.toml").write_text(
        """[direct.work]
engine_url = "wss://engine.invalid:4747"
cert_dir = "~/private/qlix"
user_directory = "corp"
user_id = "job"
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return config


def test_direct_profile_policy_resolves(trusted, project, direct_config, tmp_path):
    cert_dir = tmp_path / "home/private/qlix"
    cert_dir.mkdir(parents=True)
    for name in ("root.pem", "client.pem", "client_key.pem"):
        (cert_dir / name).touch()
        (cert_dir / name).chmod(0o600)
    resolved = resolve(write_policy(trusted, DIRECT_PROFILE), project)
    assert resolved.transport == "direct"
    assert isinstance(resolved.direct, DirectProfile)
    assert resolved.direct.cert_dir == tmp_path / "home/private/qlix"
    assert resolved.endpoint is None


def test_direct_connection_must_match_profile(trusted, project, direct_config):
    body = DIRECT_PROFILE.replace('connection = "work"', 'connection = "other"')
    with pytest.raises(PolicyError, match="must match its direct profile"):
        resolve(write_policy(trusted, body), project)


def test_direct_profile_cannot_combine_inline_settings(trusted, project, direct_config):
    body = DIRECT_PROFILE + 'user_id = "job"\n'
    with pytest.raises(PolicyError, match="cannot combine profile"):
        resolve(write_policy(trusted, body), project)


def test_unknown_direct_profile_is_refused(trusted, project, direct_config):
    body = DIRECT_PROFILE.replace('profile = "work"', 'profile = "missing"').replace(
        'connection = "work"', 'connection = "missing"'
    )
    with pytest.raises(PolicyError, match="No direct profile"):
        resolve(write_policy(trusted, body), project)


def test_missing_profile_config_is_typed_as_a_profile_not_a_credential(
    trusted, project, direct_config
):
    """A missing config.toml needs a profile written, not a certificate exported.

    The type used to be inferred from the `label` string, so a policy naming a
    profile reported the PEM-credential hint, and the surrounding
    `except ValueError` re-wrapped it into a plain PolicyError, which dropped the
    hint altogether.
    """
    from qlix.policy import ProfileFileMissing

    (direct_config / "qlix" / "config.toml").unlink()
    with pytest.raises(ProfileFileMissing) as raised:
        resolve(write_policy(trusted, DIRECT_PROFILE), project)
    assert "No qlix profile file at" in str(raised.value)
    assert not isinstance(raised.value, CredentialFileMissing)


INLINE_DIRECT = f"""version = 1

[targets.smoke]
transport = "direct"
connection = "work"
engine_url = "wss://engine.invalid:4747"
cert_dir = "/srv/qlix/certs"
user_directory = "corp"
user_id = "job"
apps = ["{APP}"]
capabilities = ["read"]
"""


def test_inline_direct_policy_resolves(trusted, project, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(project.parent / "no-config"))
    cert_dir = trusted.parent / "certs"
    cert_dir.mkdir()
    for name in ("root.pem", "client.pem", "client_key.pem"):
        (cert_dir / name).touch()
        (cert_dir / name).chmod(0o600)
    body = INLINE_DIRECT.replace("/srv/qlix/certs", str(cert_dir))
    resolved = resolve(write_policy(trusted, body), project)
    assert resolved.direct is not None
    assert resolved.direct.cert_dir == cert_dir


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (
            INLINE_DIRECT.replace(
                'engine_url = "wss://engine.invalid:4747"', 'engine_url = "https://engine.invalid"'
            ),
            "engine_url must be wss",
        ),
        (
            INLINE_DIRECT.replace(
                'engine_url = "wss://engine.invalid:4747"', 'engine_url = "wss://engine.invalid"'
            ),
            "engine_url must be wss",
        ),
        (
            INLINE_DIRECT.replace(
                'engine_url = "wss://engine.invalid:4747"',
                'engine_url = "wss://engine.invalid:4747/app/x"',
            ),
            "engine_url must be wss",
        ),
        (
            INLINE_DIRECT.replace('cert_dir = "/srv/qlix/certs"', 'cert_dir = "relative"'),
            "absolute cert_dir",
        ),
        (INLINE_DIRECT.replace('user_id = "job"\n', ""), "inline keys: user_id"),
        (INLINE_DIRECT.replace('user_id = "job"', 'user_id = ""'), "non-empty string for user_id"),
        (INLINE_DIRECT + 'connect_ip = "not-an-ip"\n', "not an IP address"),
        (INLINE_DIRECT + 'endpoint = "https://qlik.example.com"\n', "endpoint is not allowed"),
    ],
)
def test_invalid_inline_direct_is_refused(trusted, project, body, message):
    with pytest.raises(PolicyError, match=message):
        resolve(write_policy(trusted, body), project)


@pytest.mark.parametrize(("body", "transport"), [(SSO_POLICY, "sso"), (INLINE_DIRECT, "direct")])
@pytest.mark.parametrize("operation", ["script_save", "reload", "frontend_apply", "create"])
def test_transport_support_and_grants_are_independent(
    trusted, project, monkeypatch, body, transport, operation
):
    if transport == "direct":
        cert_dir = trusted.parent / "certs"
        cert_dir.mkdir()
        for name in ("root.pem", "client.pem", "client_key.pem"):
            (cert_dir / name).touch()
            (cert_dir / name).chmod(0o600)
        body = body.replace("/srv/qlix/certs", str(cert_dir))
    read_only = write_policy(trusted, body)
    with pytest.raises(PolicyError, match="does not grant"):
        resolve(read_only, project, operation=operation)

    expanded = body.replace('capabilities = ["read"]', f'capabilities = ["read", "{operation}"]')
    with_grant = write_policy(trusted, expanded)
    assert resolve(with_grant, project).capabilities == {"read", operation}
    monkeypatch.setitem(policy_mod.ADAPTER_OPERATIONS, transport, frozenset({"read"}))
    with pytest.raises(UnsupportedOperationError, match="does not support"):
        resolve(with_grant, project, operation=operation)

    monkeypatch.setitem(policy_mod.ADAPTER_OPERATIONS, transport, frozenset({"read", operation}))
    assert resolve(with_grant, project, operation=operation).transport == transport
    with pytest.raises(PolicyError, match="does not grant"):
        resolve(write_policy(trusted, body), project, operation=operation)


@pytest.mark.parametrize("body", [SSO_POLICY, INLINE_DIRECT])
def test_write_grant_does_not_imply_read(trusted, project, body):
    write_only = body.replace('capabilities = ["read"]', 'capabilities = ["create"]')
    with pytest.raises(PolicyError, match="does not grant 'read'"):
        resolve(write_policy(trusted, write_only), project)


@pytest.fixture
def direct_target(tmp_path, monkeypatch):
    monkeypatch.setenv("QLIX_RUNTIME_DIR", str(tmp_path / "runtime"))
    return ResolvedTarget(
        name="smoke",
        transport="direct",
        connection="work",
        app_id=UUID(APP),
        capabilities=policy_mod.ADAPTER_OPERATIONS["direct"],
        policy_path=tmp_path / "policy.toml",
        direct=DirectProfile("wss://ENGINE.invalid:4747/", tmp_path, "TEST", "user"),
    )


def writer_can_enter():
    try:
        lease = broker.lock_endpoint("wss://engine.invalid:4747")
    except BlockingIOError:
        return False
    os.close(lease)
    return True


@pytest.mark.parametrize("operation", sorted(policy_mod.ADAPTER_OPERATIONS["direct"]))
async def test_single_session_admits_competing_writer_only_for_nonpersistent_operations(
    direct_target, monkeypatch, operation
):
    observations = []

    @asynccontextmanager
    async def transport(*args, **kwargs):
        observations.append(writer_can_enter())
        try:
            yield object()
        finally:
            observations.append(writer_can_enter())

    monkeypatch.setattr(certificate, "certificate_session", transport)
    async with policy_mod.open_direct_session(direct_target, operation):
        observations.append(writer_can_enter())
    assert observations == [operation in {"read", "script_syntax"}] * 3
    assert writer_can_enter()


async def test_direct_write_scope_remains_exclusive_between_sessions(direct_target, monkeypatch):
    events = []

    @asynccontextmanager
    async def transport(*args, **kwargs):
        events.append("open")
        yield object()
        events.append("close")

    def start_phase():
        assert not writer_can_enter()
        events.append("phase")

    monkeypatch.setattr(certificate, "certificate_session", transport)
    with policy_mod.direct_sessions(direct_target, "reload", on_acquired=start_phase) as connect:
        async with connect():
            events.append("reload")
            with pytest.raises(RuntimeError, match="already open"):
                async with connect():
                    pytest.fail("overlapping sessions in one write phase")
        assert not writer_can_enter()  # No handoff gap before reopen.
        async with connect():
            events.append("verify")
        deferred = connect()
    assert writer_can_enter()
    with pytest.raises(RuntimeError, match="scope is closed"):
        async with deferred:
            pytest.fail("stale session factory opened the Engine")
    assert events == ["phase", "open", "reload", "close", "open", "verify", "close"]


async def test_writer_keeps_lease_until_inflight_session_cleanup_finishes(
    direct_target, monkeypatch
):
    closing, finish = asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def transport(*args, **kwargs):
        try:
            yield object()
        finally:
            closing.set()
            await finish.wait()

    async def use(connect):
        async with connect():
            pass

    monkeypatch.setattr(certificate, "certificate_session", transport)
    with policy_mod.direct_sessions(direct_target, "reload") as connect:
        session_task = asyncio.create_task(use(connect))
        await asyncio.wait_for(closing.wait(), timeout=3)
    try:
        assert not writer_can_enter()
    finally:
        finish.set()
        await session_task
    assert writer_can_enter()


def test_failed_phase_claim_releases_lease_without_connecting(direct_target, monkeypatch):
    def fail_claim():
        assert not writer_can_enter()
        raise OSError("cannot journal")

    monkeypatch.setattr(certificate, "certificate_session", lambda *a, **kw: pytest.fail("opened"))
    with pytest.raises(OSError, match="cannot journal"):
        with policy_mod.direct_sessions(direct_target, "script_save", on_acquired=fail_claim):
            pytest.fail("failed claim admitted a writer")
    assert writer_can_enter()


class FakeAsk:
    def __init__(self, status, preflight=None):
        self.status = status
        self.preflight = preflight
        self.calls = []

    def __call__(self, name, *, timeout=75, **request):
        self.calls.append((name, request))
        if request["op"] == "status":
            if isinstance(self.status, Exception):
                raise self.status
            return self.status
        if request["op"] == "preflight_app":
            return self.preflight
        raise AssertionError(f"unexpected broker op {request['op']!r}")


@pytest.fixture
def requested(tmp_path):
    return ResolvedTarget(
        name="smoke",
        transport="sso",
        connection="work",
        app_id=UUID(APP),
        capabilities=frozenset({"read"}),
        policy_path=tmp_path / "policy.toml",
        endpoint=ENDPOINT,
    )


async def test_open_sso_read_only_sends_only_status_and_preflight(requested, monkeypatch):
    fake = FakeAsk({"url": ENDPOINT, "state": "ready"}, preflight={"appId": APP})
    monkeypatch.setattr(broker, "ask", fake)
    async with open_read_only(requested) as app:
        assert await app.preflight("spec", "0" * 64) == {"appId": APP}
    assert [request["op"] for _name, request in fake.calls] == ["status", "preflight_app"]
    assert fake.calls[1][1]["app"] == APP
    assert fake.calls[1][1]["endpoint"] == ENDPOINT
    assert fake.calls[1][1]["text"] == "spec"
    assert fake.calls[1][1]["tracked_sha256"] == "0" * 64


async def test_open_sso_refuses_endpoint_mismatch_before_preflight(requested, monkeypatch):
    fake = FakeAsk({"url": "https://other.example.com", "state": "ready"}, preflight={})
    monkeypatch.setattr(broker, "ask", fake)
    with pytest.raises(PolicyError, match="bound to another endpoint"):
        async with open_read_only(requested):
            raise AssertionError("no session should open")
    assert [request["op"] for _name, request in fake.calls] == ["status"]


async def test_open_sso_refuses_unready_connection(requested, monkeypatch):
    fake = FakeAsk({"url": ENDPOINT, "state": "signing-in"})
    monkeypatch.setattr(broker, "ask", fake)
    with pytest.raises(ValueError, match="connect it first"):
        async with open_read_only(requested):
            raise AssertionError("no session should open")


async def test_open_sso_propagates_missing_connection(requested, monkeypatch):
    fake = FakeAsk(ConnectionError("no active connection named 'work'"))
    monkeypatch.setattr(broker, "ask", fake)
    with pytest.raises(ConnectionError):
        async with open_read_only(requested):
            raise AssertionError("no session should open")


def test_load_policy_rejects_non_table_target(trusted):
    write_policy(trusted, 'version = 1\n\n[targets]\nsmoke = "work"\n')
    with pytest.raises(PolicyError, match="must be a TOML table"):
        load_policy(trusted)


def test_policy_file_must_be_a_regular_file(project, tmp_path):
    directory = tmp_path / "trusted"
    directory.mkdir()
    with pytest.raises(PolicyError, match="not a regular file"):
        assert_trusted_policy_location(directory, project)


def test_policy_in_writable_non_sticky_parent_is_refused(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    policy = shared / "policy.toml"
    policy.write_text("version = 1\n")
    policy.chmod(0o600)
    with pytest.raises(PolicyError, match="parent directory"):
        assert_trusted_policy_location(policy, project / "Qlikfile.toml")


def test_policy_in_sticky_world_writable_parent_is_allowed(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o1777)
    policy = shared / "policy.toml"
    policy.write_text("version = 1\n")
    policy.chmod(0o600)
    assert assert_trusted_policy_location(policy, project / "Qlikfile.toml") == policy.resolve()


def test_resolution_is_synchronous(trusted, project):
    # Guard the contract: resolution must not open a transport or an event loop.
    resolved = resolve(write_policy(trusted, SSO_POLICY), project)
    assert asyncio.iscoroutine(resolved) is False


def _pem_set(directory, *, mode=0o600):
    directory.mkdir(parents=True, exist_ok=True)
    for name in ("root.pem", "client.pem", "client_key.pem"):
        path = directory / name
        path.touch()
        path.chmod(mode)
    return directory


def test_read_refuses_a_credential_directory_inside_the_checkout(trusted, project):
    cert_dir = _pem_set(project.parent / "certs")
    body = INLINE_DIRECT.replace("/srv/qlix/certs", str(cert_dir))
    with pytest.raises(PolicyError, match="PEM credential"):
        resolve(write_policy(trusted, body), project)


def test_read_refuses_a_credential_inside_the_same_git_worktree(tmp_path):
    root = tmp_path / "repo"
    work = root / "work"
    work.mkdir(parents=True)
    (root / ".git").mkdir()
    (root / ".git").chmod(0o600)
    manifest = work / "Qlikfile.toml"
    manifest.write_text("version = 1\n", encoding="utf-8")
    cert_dir = _pem_set(root / "certs")
    trusted = tmp_path / "trusted"
    trusted.mkdir()
    body = INLINE_DIRECT.replace("/srv/qlix/certs", str(cert_dir))
    policy = write_policy(trusted / "policy.toml", body)
    with pytest.raises(PolicyError, match="PEM credential"):
        resolve(policy, manifest)


def test_read_refuses_a_group_writable_credential_file(trusted, project, tmp_path):
    cert_dir = _pem_set(tmp_path / "private").resolve()
    (cert_dir / "client_key.pem").chmod(0o666)
    body = INLINE_DIRECT.replace("/srv/qlix/certs", str(cert_dir))
    with pytest.raises(PolicyError, match="(?i)PEM credential"):
        resolve(write_policy(trusted, body), project)


def test_read_refuses_a_group_readable_credential_file(trusted, project, tmp_path):
    cert_dir = _pem_set(tmp_path / "private").resolve()
    (cert_dir / "client_key.pem").chmod(0o644)
    body = INLINE_DIRECT.replace("/srv/qlix/certs", str(cert_dir))
    with pytest.raises(PolicyError, match="(?i)PEM credential"):
        resolve(write_policy(trusted, body), project)


def test_read_accepts_trusted_owner_only_credentials(trusted, project, tmp_path):
    cert_dir = _pem_set(tmp_path / "private").resolve()
    body = INLINE_DIRECT.replace("/srv/qlix/certs", str(cert_dir))
    resolved = resolve(write_policy(trusted, body), project)
    assert resolved.direct is not None
    assert resolved.direct.cert_dir == cert_dir


def test_a_missing_credential_is_raised_as_its_own_type(trusted, project, tmp_path):
    """The type carries the next step: a policy is written, a credential is exported."""
    empty = tmp_path / "private"
    empty.mkdir()
    body = INLINE_DIRECT.replace("/srv/qlix/certs", str(empty))
    with pytest.raises(CredentialFileMissing, match="No PEM credential file"):
        resolve(write_policy(trusted, body), project)


def test_a_missing_policy_is_raised_as_its_own_type(project, tmp_path):
    with pytest.raises(PolicyFileMissing, match="No qlix policy file"):
        resolve(tmp_path / "absent-policy.toml", project)
