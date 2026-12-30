"""Resolve a tracked target request through trusted local or CI policy.

One resolver answers every target-aware command. The tracked manifest only
requests a target name and a logical connection; policy — never the checkout —
decides which transport is used, which endpoint it points at, which app UUIDs
the target may touch, and which capabilities are granted.

Authorization and transport support are checked independently. Policy and
referenced direct profiles must live outside the authoring checkout.
"""

from __future__ import annotations

import asyncio
import os
import re
import tomllib
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager, contextmanager
from dataclasses import dataclass
from ipaddress import ip_address
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol
from urllib.parse import urlsplit
from uuid import UUID

from . import broker
from .direct_config import DirectProfile, direct_config_path, load_direct_profile
from .engine.certificate import canonical_engine_endpoint
from .engine.client import EngineSession

if TYPE_CHECKING:
    from .dsl.spec import FrontendSpec

POLICY_FILE_ENV = "QLIX_POLICY_FILE"
SUPPORTED_POLICY_VERSION = 1

CREATE = "create"
READ = "read"
SCRIPT_SAVE = "script_save"
SCRIPT_SYNTAX = "script_syntax"
RELOAD = "reload"
FRONTEND_APPLY = "frontend_apply"
FRONTEND_RETIRE = "frontend_retire"
VARIABLE_CREATE = "variable_create"
KNOWN_CAPABILITIES = frozenset(
    {
        READ,
        SCRIPT_SAVE,
        SCRIPT_SYNTAX,
        RELOAD,
        FRONTEND_APPLY,
        FRONTEND_RETIRE,
        CREATE,
        VARIABLE_CREATE,
    }
)
PREFLIGHT_OPERATIONS = frozenset({READ})
TRANSPORTS = ("sso", "direct")

# Operations implemented by the target-aware adapters, not permission grants.
ADAPTER_OPERATIONS: dict[str, frozenset[str]] = {
    "sso": PREFLIGHT_OPERATIONS | {SCRIPT_SYNTAX},
    "direct": PREFLIGHT_OPERATIONS
    | {SCRIPT_SAVE, SCRIPT_SYNTAX, RELOAD, FRONTEND_APPLY, FRONTEND_RETIRE, VARIABLE_CREATE},
}

_CONNECTION_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}")
_TARGET_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_POLICY_KEYS = frozenset({"version", "targets"})
_TARGET_KEYS = frozenset(
    {
        "transport",
        "connection",
        "endpoint",
        "apps",
        "app",
        "capabilities",
        "create_name",
        "variable_create_sha256",
        "profile",
        "engine_url",
        "cert_dir",
        "user_directory",
        "user_id",
        "connect_ip",
    }
)
_INLINE_DIRECT_KEYS = frozenset(
    {"engine_url", "cert_dir", "user_directory", "user_id", "connect_ip"}
)


class PolicyError(ValueError):
    """The target request is missing, unknown, or not permitted by policy."""


class UnsupportedOperationError(ValueError):
    """The selected adapter does not implement an authorized operation."""


class DirectWriteBusyError(ValueError):
    """Local contention refused a direct writer before it opened an Engine session."""


@dataclass(frozen=True)
class PolicyTarget:
    """One trusted policy binding for a tracked target name."""

    name: str
    transport: Literal["sso", "direct"]
    connection: str
    capabilities: frozenset[str]
    app_ids: tuple[UUID, ...]
    default_app: UUID | None = None
    endpoint: str | None = None
    direct: DirectProfile | None = None
    create_name: str | None = None
    variable_create_sha256: str | None = None


@dataclass(frozen=True)
class Policy:
    """A parsed policy file with its trusted path."""

    path: Path
    version: int
    targets: dict[str, PolicyTarget]


@dataclass(frozen=True)
class TargetRequest:
    """What the tracked manifest asks for; policy must confirm it."""

    name: str
    connection: str
    app: str | None = None


@dataclass(frozen=True)
class ResolvedTarget:
    """A request that trusted policy allowed, ready for a transport."""

    name: str
    transport: Literal["sso", "direct"]
    connection: str
    app_id: UUID
    capabilities: frozenset[str]
    policy_path: Path
    endpoint: str | None = None
    direct: DirectProfile | None = None

    variable_create_sha256: str | None = None

    def require_grant(self, operation: str) -> None:
        """Check trusted policy independently of adapter support."""
        if operation not in self.capabilities:
            raise PolicyError(f"Target {self.name!r} does not grant {operation!r}.")

    def require_supported(self, operation: str) -> None:
        """Refuse operations that the selected adapter cannot execute."""
        if operation not in ADAPTER_OPERATIONS.get(self.transport, frozenset()):
            raise UnsupportedOperationError(
                f"The {self.transport} adapter does not support {operation!r}."
            )

    def require_operation(self, operation: str) -> None:
        """Check authorization and adapter support before dispatch."""
        self.require_grant(operation)
        self.require_supported(operation)


def frontend_plan_capabilities(plan: Mapping[str, Any]) -> frozenset[str]:
    """Return the policy capabilities a reviewed frontend plan needs to apply."""
    if not isinstance(plan, Mapping):
        plan = {}
    entities = plan.get("entities")
    actions: set[str] = set()
    if isinstance(entities, list):
        for item in entities:
            if isinstance(item, Mapping):
                action = item.get("action")
                if isinstance(action, str):
                    actions.add(action)
    else:
        summary = plan.get("summary")
        if isinstance(summary, Mapping):
            if summary.get("retire"):
                actions.add("retire")
            if summary.get("create") or summary.get("update"):
                actions |= {"create", "update"}
    if "retire" in actions:
        capabilities = {FRONTEND_RETIRE}
        if actions & {"create", "update"}:
            capabilities.add(FRONTEND_APPLY)
        return frozenset(capabilities)
    return frozenset({FRONTEND_APPLY})


class ReadOnlyApp(Protocol):
    """The only surface a preflight gets: read-only, app-scoped checks."""

    app_id: str

    async def preflight(self, spec_text: str, tracked_sha256: str) -> dict[str, Any]: ...


def policy_path(env: Mapping[str, str] | None = None) -> Path:
    """Return the trusted policy path from the environment or XDG config."""
    values = os.environ if env is None else env
    configured = values.get(POLICY_FILE_ENV, "").strip()
    if configured:
        path = Path(configured).expanduser()
        if not path.is_absolute():
            raise PolicyError(f"{POLICY_FILE_ENV} must be an absolute path.")
        return path
    xdg_root = values.get("XDG_CONFIG_HOME")
    root = Path(xdg_root) if xdg_root else Path.home() / ".config"
    if not root.is_absolute():
        raise PolicyError("XDG_CONFIG_HOME must be an absolute path for qlix policy.")
    return root / "qlix" / "policy.toml"


DEFAULT_POLICY_LABEL = "qlix policy"


class PolicyFileMissing(PolicyError):
    """No policy file where the resolution expected one.

    A distinct type so the terminal presenter can name the next step without
    matching on message text; the message itself is unchanged for JSON callers.
    """

    diagnostic_hint = (
        "Write a policy that binds the target to one connection, endpoint, app UUID "
        "and the operations you grant, then keep it outside the checkout "
        "($XDG_CONFIG_HOME/qlix/policy.toml, or QLIX_POLICY_FILE for CI). "
        "See `Targets, policy, and read-only preflight` in README.md."
    )


class CredentialFileMissing(PolicyError):
    """A PEM credential the resolution expected is absent or unreadable as a file."""

    diagnostic_hint = (
        "Export root.pem, client.pem and client_key.pem from the QMC into a directory "
        "outside this checkout, readable only by you, and point the profile's cert_dir there."
    )


class ProfileFileMissing(PolicyError):
    """The direct-profile config the policy names is absent."""

    diagnostic_hint = (
        "Add a `[direct.NAME]` table with engine_url, cert_dir, user_directory "
        "and user_id to $XDG_CONFIG_HOME/qlix/config.toml (default ~/.config), or drop "
        "`profile` from the policy target and give it those same four keys inline. "
        "See `Read Engine metadata directly with a client certificate` in README.md."
    )


def assert_trusted_policy_location(
    path: Path,
    manifest_path: Path,
    *,
    label: str = DEFAULT_POLICY_LABEL,
    missing: type[PolicyError] = PolicyFileMissing,
) -> Path:
    """Refuse a policy a checkout could grant itself access with."""
    try:
        resolved = path.resolve(strict=True)
    except FileNotFoundError:
        # Which file is missing decides the next step, so the caller names the
        # type explicitly: a policy and a profile are written, a credential is
        # exported. Inferring it from the label made a profile report as a
        # credential, whose hint is the wrong next step.
        raise missing(f"No {label} file at {path}.") from None
    except OSError as exc:
        raise PolicyError(f"Could not read {label} file {path}: {exc.strerror or exc}.") from None
    if not resolved.is_file():
        raise PolicyError(f"{label.capitalize()} path is not a regular file: {resolved}.")
    manifest_base = manifest_path.resolve().parent
    if resolved.is_relative_to(manifest_base):
        raise PolicyError(
            f"The {label} must live outside the tracked target directory; "
            "a checkout cannot grant itself access."
        )
    manifest_root = _repository_root(manifest_base)
    if manifest_root is not None and resolved.is_relative_to(manifest_root):
        raise PolicyError(
            f"The {label} must live outside the checked-out repository; "
            "a checkout cannot grant itself access."
        )
    info = resolved.stat()
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        raise PolicyError(f"{label.capitalize()} file {resolved} is owned by another user.")
    if label == "PEM credential":
        if info.st_mode & 0o077:
            raise PolicyError(
                f"PEM credential file {resolved} is accessible by group or others; "
                "it must be readable only by its owner."
            )
    elif info.st_mode & 0o022:
        raise PolicyError(f"{label.capitalize()} file {resolved} is writable by group or others.")
    for directory in resolved.parents:
        try:
            directory_info = directory.stat()
        except OSError as exc:
            raise PolicyError(
                f"Could not verify the parent directory of {label} file {resolved}: "
                f"{exc.strerror or exc}."
            ) from None
        # A sticky world-writable directory such as /tmp protects our own entries
        # from unlink/rename; a non-sticky writable directory can swap the file.
        if directory_info.st_mode & 0o022 and not directory_info.st_mode & 0o1000:
            raise PolicyError(
                f"The parent directory {directory} of {label} file {resolved} is writable "
                "by group or others."
            )
    return resolved


def _repository_root(path: Path) -> Path | None:
    """Return the nearest ancestor that looks like a Git worktree root."""
    for candidate in (path, *path.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def load_policy(path: Path, *, manifest_path: Path | None = None) -> Policy:
    """Read and strictly validate a policy file."""
    policy_file = Path(path)
    try:
        text = policy_file.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise PolicyFileMissing(f"No qlix policy file at {policy_file}.") from None
    except UnicodeDecodeError:
        raise PolicyError(f"Policy {policy_file} is not valid UTF-8.") from None
    except OSError as exc:
        raise PolicyError(
            f"Could not read qlix policy file {policy_file}: {exc.strerror or exc}."
        ) from None
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        raise PolicyError(f"Invalid TOML in qlix policy file {policy_file}.") from None

    unknown = set(data) - _POLICY_KEYS
    if unknown:
        raise PolicyError("Policy has unsupported top-level keys: " + ", ".join(sorted(unknown)))
    version = data.get("version")
    if type(version) is not int or version != SUPPORTED_POLICY_VERSION:
        raise PolicyError(
            f"Unsupported policy version {version!r}; expected {SUPPORTED_POLICY_VERSION}."
        )
    raw_targets = data.get("targets")
    if not isinstance(raw_targets, dict) or not raw_targets:
        raise PolicyError("Policy requires a non-empty [targets] table.")
    targets: dict[str, PolicyTarget] = {}
    for name, raw in raw_targets.items():
        if not isinstance(name, str) or _TARGET_NAME_RE.fullmatch(name) is None:
            raise PolicyError(f"Invalid policy target name {name!r}.")
        targets[name] = _parse_target(name, raw, manifest_path=manifest_path)
    return Policy(path=policy_file, version=version, targets=targets)


def _parse_target(name: str, raw: object, *, manifest_path: Path | None) -> PolicyTarget:
    if not isinstance(raw, dict):
        raise PolicyError(f"Policy target {name!r} must be a TOML table.")
    unknown = set(raw) - _TARGET_KEYS
    if unknown:
        raise PolicyError(
            f"Policy target {name!r} has unsupported keys: " + ", ".join(sorted(unknown))
        )
    transport = raw.get("transport")
    if transport not in TRANSPORTS:
        raise PolicyError(f"Policy target {name!r} requires transport 'sso' or 'direct'.")
    capabilities = _capabilities(name, raw.get("capabilities"))
    connection = _connection(name, raw.get("connection"))
    create_name = None
    app_ids: tuple[UUID, ...]
    default_app: UUID | None
    if "create_name" in raw:
        value = raw["create_name"]
        if (
            not isinstance(value, str)
            or not value
            or value != value.strip()
            or len(value) > 160
            or not value.isprintable()
        ):
            raise PolicyError(f"Policy target {name!r} has an invalid create_name.")
        if (
            transport != "direct"
            or capabilities != {CREATE}
            or raw.get("apps") != []
            or "app" in raw
        ):
            raise PolicyError(
                "A creation target requires direct transport, only create, and apps = []."
            )
        create_name = value
        app_ids, default_app = (), None
    else:
        app_ids, default_app = _apps(name, raw.get("apps"), raw.get("app"))

    digest = raw.get("variable_create_sha256")
    if VARIABLE_CREATE in capabilities:
        if (
            transport != "direct"
            or len(app_ids) != 1
            or not isinstance(digest, str)
            or re.fullmatch(r"[0-9a-f]{64}", digest) is None
        ):
            raise PolicyError(
                "Variable creation requires one direct app and an exact payload SHA-256."
            )
    elif digest is not None:
        raise PolicyError("Unexpected variable_create_sha256 without variable_create grant.")

    if transport == "sso":
        if raw.keys() & _INLINE_DIRECT_KEYS or "profile" in raw:
            raise PolicyError(
                f"Policy target {name!r} is an SSO target; direct settings are not allowed."
            )
        endpoint = _endpoint(name, raw.get("endpoint"))
        return PolicyTarget(
            name=name,
            transport="sso",
            connection=connection,
            capabilities=capabilities,
            app_ids=app_ids,
            default_app=default_app,
            endpoint=endpoint,
        )

    if "endpoint" in raw:
        raise PolicyError(f"Policy target {name!r} is a direct target; endpoint is not allowed.")
    profile = raw.get("profile")
    if profile is not None:
        if raw.keys() & _INLINE_DIRECT_KEYS:
            raise PolicyError(
                f"Policy target {name!r} cannot combine profile with inline direct settings."
            )
        profile_name = _connection(name, profile)
        if connection != profile_name:
            raise PolicyError(
                f"Policy target {name!r} connection {connection!r} must match its "
                f"direct profile {profile_name!r}."
            )
        try:
            profile_path = direct_config_path()
            if manifest_path is not None:
                profile_path = assert_trusted_policy_location(
                    profile_path,
                    manifest_path,
                    label="qlix profile",
                    missing=ProfileFileMissing,
                )
            direct = load_direct_profile(profile_name, path=profile_path)
        except PolicyError:
            # A location or missing-file refusal already names its own next step;
            # re-wrapping it into PolicyError would drop the type the presenter needs.
            raise
        except ValueError as exc:
            raise PolicyError(f"Policy target {name!r}: {exc}") from None
    else:
        direct = _inline_direct(name, raw)
    return PolicyTarget(
        name=name,
        transport="direct",
        connection=connection,
        capabilities=capabilities,
        app_ids=app_ids,
        default_app=default_app,
        direct=direct,
        create_name=create_name,
        variable_create_sha256=digest,
    )


def _capabilities(name: str, raw: object) -> frozenset[str]:
    if (
        not isinstance(raw, list)
        or not raw
        or not all(isinstance(item, str) and item for item in raw)
    ):
        raise PolicyError(
            f"Policy target {name!r} requires a non-empty array of capability strings."
        )
    unknown = sorted(set(raw) - KNOWN_CAPABILITIES)
    if unknown:
        raise PolicyError(
            f"Policy target {name!r} names unknown capabilities: " + ", ".join(unknown)
        )
    return frozenset(raw)


def _connection(name: str, value: object) -> str:
    if not isinstance(value, str) or value != value.strip() or not value:
        raise PolicyError(f"Policy target {name!r} requires a non-empty connection name.")
    if _CONNECTION_NAME_RE.fullmatch(value) is None:
        raise PolicyError(f"Policy target {name!r} connection name is invalid.")
    return value


def _canonical_uuid(value: object, label: str) -> UUID:
    if not isinstance(value, str) or not value:
        raise PolicyError(f"{label} must be a UUID string.")
    try:
        parsed = UUID(value)
    except ValueError:
        raise PolicyError(f"{label} is not a valid UUID.") from None
    if str(parsed) != value:
        raise PolicyError(f"{label} must use the canonical lowercase UUID {parsed}.")
    return parsed


def _apps(name: str, apps_raw: object, app_raw: object) -> tuple[tuple[UUID, ...], UUID | None]:
    if not isinstance(apps_raw, list) or not apps_raw:
        raise PolicyError(f"Policy target {name!r} requires a non-empty apps array.")
    app_ids: list[UUID] = []
    for item in apps_raw:
        parsed = _canonical_uuid(item, f"Policy target {name!r} app")
        if parsed in app_ids:
            raise PolicyError(f"Policy target {name!r} has a duplicate app UUID.")
        app_ids.append(parsed)
    default_app = None
    if app_raw is not None:
        default_app = _canonical_uuid(app_raw, f"Policy target {name!r} app")
        if default_app not in app_ids:
            raise PolicyError(f"Policy target {name!r} app is not in its apps scope.")
    return tuple(app_ids), default_app


def _endpoint(name: str, value: object) -> str:
    if not isinstance(value, str) or not value:
        raise PolicyError(f"Policy target {name!r} requires a non-empty endpoint.")
    try:
        return broker.endpoint(value)
    except ValueError as exc:
        raise PolicyError(f"Policy target {name!r} has an invalid endpoint: {exc}") from None


def _inline_direct(name: str, raw: Mapping[str, Any]) -> DirectProfile:
    missing = sorted(key for key in _INLINE_DIRECT_KEYS - {"connect_ip"} if key not in raw)
    if missing:
        raise PolicyError(
            f"Policy target {name!r} requires a profile or the inline keys: " + ", ".join(missing)
        )
    engine_url = _engine_url(name, raw["engine_url"])
    cert_dir = Path(_plain_string(name, raw["cert_dir"], "cert_dir")).expanduser()
    if not cert_dir.is_absolute():
        raise PolicyError(f"Policy target {name!r} requires an absolute cert_dir.")
    user_directory = _plain_string(name, raw["user_directory"], "user_directory")
    user_id = _plain_string(name, raw["user_id"], "user_id")
    connect_ip = raw.get("connect_ip")
    if connect_ip is not None:
        if not isinstance(connect_ip, str) or not connect_ip.strip():
            raise PolicyError(f"Policy target {name!r} connect_ip must be a non-empty string.")
        try:
            ip_address(connect_ip)
        except ValueError:
            raise PolicyError(f"Policy target {name!r} connect_ip is not an IP address.") from None
    return DirectProfile(
        engine_url=engine_url,
        cert_dir=cert_dir,
        user_directory=user_directory,
        user_id=user_id,
        connect_ip=connect_ip,
    )


def _plain_string(name: str, value: object, key: str) -> str:
    if not isinstance(value, str) or value != value.strip() or not value:
        raise PolicyError(f"Policy target {name!r} requires a non-empty string for {key}.")
    return value


def _engine_url(name: str, value: object) -> str:
    text = _plain_string(name, value, "engine_url")
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        raise PolicyError(f"Policy target {name!r} engine_url is invalid.") from None
    if (
        parts.scheme != "wss"
        or not parts.hostname
        or port is None
        or parts.username is not None
        or parts.password is not None
        or parts.path not in {"", "/"}
        or parts.query
        or parts.fragment
        or any(char in text for char in "?#\\%")
    ):
        raise PolicyError(
            f"Policy target {name!r} engine_url must be wss://HOST:PORT "
            "without a path, credentials, or parameters."
        )
    return text


def resolve_creation_target(
    request: TargetRequest, *, manifest_path: Path
) -> tuple[Path, PolicyTarget]:
    """Resolve a blank-app target without granting access to any existing UUID."""
    path = assert_trusted_policy_location(policy_path(), manifest_path)
    target = load_policy(path, manifest_path=manifest_path).targets.get(request.name)
    if target is None or CREATE not in target.capabilities:
        raise PolicyError("The target does not grant app creation.")
    if request.app is not None or request.connection != target.connection:
        raise PolicyError("Creation requires the policy-bound connection and no manifest app UUID.")
    if target.create_name is None or target.direct is None:
        raise UnsupportedOperationError("Creation requires a dedicated direct create-only target.")
    for name in ("root.pem", "client.pem", "client_key.pem"):
        assert_trusted_policy_location(
            target.direct.cert_dir / name,
            manifest_path,
            label="PEM credential",
            missing=CredentialFileMissing,
        )
    return path, target


def resolve_target(
    request: TargetRequest,
    *,
    manifest_path: Path,
    env: Mapping[str, str] | None = None,
    operation: str = READ,
) -> ResolvedTarget:
    """Bind a manifest request to the first policy that is allowed to grant it."""
    path = assert_trusted_policy_location(policy_path(env), manifest_path)
    policy = load_policy(path, manifest_path=manifest_path)
    target = policy.targets.get(request.name)
    if target is None:
        raise PolicyError(f"Policy {path} has no target {request.name!r}.")
    if request.connection != target.connection:
        raise PolicyError(
            f"Target {request.name!r} requests connection {request.connection!r}, "
            f"but policy binds it to {target.connection!r}."
        )
    if target.create_name is not None:
        raise PolicyError("A create-only target cannot open or update an app.")
    if request.app is None:
        if target.default_app is not None:
            app_id = target.default_app
        elif len(target.app_ids) == 1:
            app_id = target.app_ids[0]
        else:
            raise PolicyError(
                f"Policy target {request.name!r} scopes several apps and sets no default; "
                "name the app in the Qlikfile."
            )
    else:
        app_id = _canonical_uuid(request.app, f"Target {request.name!r} app")
        if app_id not in target.app_ids:
            raise PolicyError(
                f"App {app_id} is not in the policy scope for target {request.name!r}."
            )
    resolved = ResolvedTarget(
        name=target.name,
        transport=target.transport,
        connection=target.connection,
        app_id=app_id,
        capabilities=target.capabilities,
        policy_path=policy.path,
        endpoint=target.endpoint,
        direct=target.direct,
        variable_create_sha256=target.variable_create_sha256,
    )
    resolved.require_operation(operation)
    if resolved.direct is not None:
        # The credential decides which identity an operation acts as, so reads use
        # the same rule as writes: a checkout cannot name its own PEM files.
        for name in ("root.pem", "client.pem", "client_key.pem"):
            assert_trusted_policy_location(
                resolved.direct.cert_dir / name,
                manifest_path,
                label="PEM credential",
                missing=CredentialFileMissing,
            )
    return resolved


class ReadOnlyDocument:
    """The document surface a check may use; write handles are not exposed."""

    def __init__(self, document: Any) -> None:
        self._document = document
        self.app_id: str = document.app_id
        self.handle: int = document.handle

    async def field_exists(self, name: str) -> bool:
        return bool(await self._document.field_exists(name))

    async def variable_exists(self, name: str) -> bool:
        return bool(await self._document.variable_exists(name))

    async def bookmark_exists(self, bookmark_id: str) -> bool:
        return bool(await self._document.bookmark_exists(bookmark_id))

    async def check_expression(self, expression: str) -> dict[str, Any]:
        return dict(await self._document.check_expression(expression))


class _DirectApp:
    def __init__(self, session: Any, document: ReadOnlyDocument) -> None:
        self._session = session
        self._document = document
        self.app_id = document.app_id

    async def preflight(self, spec_text: str, tracked_sha256: str) -> dict[str, Any]:
        from .appcheck import live_preflight
        from .engine.load_script import get_script

        script = await get_script(self._session, self._document.handle)
        return await live_preflight(script, self._document, spec_text, tracked_sha256)


class _BrokerApp:
    """The allowlisted operations for a policy-bound browser read."""

    ALLOWED_OPS = frozenset({"preflight_app", "export_app", "adopt_app"})

    def __init__(self, connection: str, app_id: str, endpoint: str) -> None:
        self.connection = connection
        self.app_id = app_id
        self.endpoint = endpoint

    async def preflight(self, spec_text: str, tracked_sha256: str) -> dict[str, Any]:
        return await self._read("preflight_app", text=spec_text, tracked_sha256=tracked_sha256)

    async def export_frontend(self) -> dict[str, Any]:
        from .app_export import validate_broker_export

        return validate_broker_export(await self._read("export_app"), self.app_id, self.endpoint)

    async def adopt_frontend(self, spec: FrontendSpec) -> dict[str, Any]:
        from .app_adopt import validate_broker_adoption

        reply = await self._read("adopt_app", spec=spec.model_dump(mode="json"))
        return validate_broker_adoption(reply, self.app_id, self.endpoint, spec)

    async def _read(self, operation: str, **params: Any) -> Any:
        if operation not in self.ALLOWED_OPS:
            raise PolicyError(f"Broker operation {operation!r} is not read-only.")
        return await asyncio.to_thread(
            broker.ask,
            self.connection,
            op=operation,
            app=self.app_id,
            endpoint=self.endpoint,
            timeout=300,
            **params,
        )


async def open_broker_read_only(target: ResolvedTarget) -> _BrokerApp:
    """Resolve a named, ready broker after the caller validates command options."""
    target.require_operation(READ)
    if target.transport != "sso":
        raise UnsupportedOperationError("This operation requires a browser SSO adapter.")
    if target.connection is None or target.endpoint is None:
        raise PolicyError(f"Target {target.name!r} has no SSO connection or endpoint.")
    status = await asyncio.to_thread(broker.ask, target.connection, timeout=5, op="status")
    if not isinstance(status, dict):
        raise ValueError(f"Connection {target.connection!r} returned an invalid status.")
    if status.get("url") != target.endpoint:
        raise PolicyError(
            f"Connection {target.connection!r} is bound to another endpoint; "
            "no Engine call was made."
        )
    state = status.get("state")
    if state != "ready":
        raise ValueError(f"Connection {target.connection!r} is {state!r}; connect it first.")
    return _BrokerApp(target.connection, str(target.app_id), target.endpoint)


async def _broker_script_evidence(
    target: ResolvedTarget,
    operation: Literal["check_script_for_target", "script_plan_for_target"],
    text: str | None,
) -> dict[str, Any]:
    if text is not None:
        target.require_operation(SCRIPT_SYNTAX)
    selected = await open_broker_read_only(target)
    result = await asyncio.to_thread(
        broker.ask,
        selected.connection,
        op=operation,
        app=selected.app_id,
        endpoint=selected.endpoint,
        timeout=120,
        **({"text": text} if text is not None else {}),
    )
    if (
        not isinstance(result, dict)
        or result.get("appId") != selected.app_id
        or result.get("endpoint") != selected.endpoint
    ):
        raise ValueError("Broker script reply does not match the policy endpoint and app route.")
    return result


async def broker_script_syntax(target: ResolvedTarget, text: str) -> object:
    """Check syntax on a policy-bound browser route, without a persistent app handle."""
    result = await _broker_script_evidence(target, "check_script_for_target", text)
    return result.get("syntax")


async def broker_script_plan_basis(target: ResolvedTarget, text: str | None) -> dict[str, Any]:
    """Read the script hash only, or require syntax before reading it."""
    return await _broker_script_evidence(target, "script_plan_for_target", text)


@asynccontextmanager
async def open_read_only(target: ResolvedTarget) -> AsyncIterator[ReadOnlyApp]:
    """Open one app through the resolved transport, read-only and app-scoped."""
    if target.transport == "sso":
        yield await open_broker_read_only(target)
        return

    async with open_direct_session(target, READ) as session:
        document = await session.open_doc(str(target.app_id))
        yield _DirectApp(session, ReadOnlyDocument(document))


def direct_endpoint(target: ResolvedTarget) -> str:
    if target.transport != "direct" or target.direct is None:
        raise UnsupportedOperationError("This operation requires a direct Engine adapter.")
    return canonical_engine_endpoint(target.direct.engine_url)


@contextmanager
def direct_sessions(
    target: ResolvedTarget, operation: str, *, on_acquired: Callable[[], None] | None = None
) -> Iterator[Callable[[], AbstractAsyncContextManager[EngineSession]]]:
    """Bind one operation to an endpoint. Persistent writers hold one lease across all sessions."""
    from .engine.certificate import certificate_session

    target.require_operation(operation)
    endpoint = direct_endpoint(target)
    direct = target.direct
    assert direct is not None
    if not direct.cert_dir.is_dir():
        raise ValueError(f"Certificate directory is missing: {direct.cert_dir}")

    active, in_session = True, False
    lease: int | None = None

    @asynccontextmanager
    async def connect() -> AsyncIterator[EngineSession]:
        nonlocal in_session
        if not active:
            raise RuntimeError("The direct session scope is closed.")
        if in_session:
            raise RuntimeError("A session is already open for this operation.")
        # flock lasts until the last duplicate fd closes. An in-flight session
        # can finish cleanup in another task after the operation scope exits.
        session_lease = os.dup(lease) if lease is not None else None
        in_session = True
        try:
            async with certificate_session(
                endpoint,
                direct.cert_dir,
                user_directory=direct.user_directory,
                user_id=direct.user_id,
                app=target.app_id,
                connect_ip=direct.connect_ip,
            ) as session:
                yield session
        finally:
            in_session = False
            if session_lease is not None:
                os.close(session_lease)

    # New operations are exclusive unless explicitly known not to persist changes.
    if operation in {READ, SCRIPT_SYNTAX}:
        if on_acquired is not None:
            raise ValueError("A nonpersistent operation cannot claim a write phase.")
    else:
        try:
            lease = broker.lock_endpoint(endpoint)
        except BlockingIOError:
            raise DirectWriteBusyError("Endpoint is busy; no write phase started.") from None
    try:
        if on_acquired is not None:
            on_acquired()
        yield connect
    finally:
        active = False
        if lease is not None:
            os.close(lease)


@asynccontextmanager
async def open_direct_session(
    target: ResolvedTarget, operation: str
) -> AsyncIterator[EngineSession]:
    """Single-session form of the same admission policy, including for writes."""
    with direct_sessions(target, operation) as connect:
        async with connect() as session:
            yield session
