"""One-shot creation of a blank Enterprise app, without opening or initializing it."""

from __future__ import annotations

import argparse
import json
import re
import stat
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID

from .artifacts import durable_json
from .broker import private_dir
from .engine.certificate import canonical_engine_endpoint, certificate_session
from .engine.client import QlikEngineError
from .manifest import load_manifest
from .policy import (
    PolicyTarget,
    ResolvedTarget,
    TargetRequest,
    direct_endpoint,
    resolve_creation_target,
)
from .stoppable import StopRequested, run_stoppable


class CreationReceiptError(ValueError):
    """A creation receipt or first-reload claim refuses the requested step."""


def first_reload_claim(target: ResolvedTarget, source: str) -> Path:
    """Use a fixed claim beside the receipt, never a caller-selected run path."""
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", source) is None:
        raise ValueError("Invalid creation target name.")
    directory = target.policy_path.with_name(target.policy_path.name + ".creation")
    return directory / f"{source}.first-reload.json"


def creation_evidence(target: ResolvedTarget, source: str) -> dict[str, str]:
    """Bind bootstrap to an acknowledged receipt under the same trusted policy."""
    claim = first_reload_claim(target, source)
    directory = claim.parent
    path = directory / f"{source}.json"
    if not directory.exists():
        raise CreationReceiptError("No trusted creation receipt directory.")
    private_dir(directory)
    if claim.exists() or claim.is_symlink():
        raise CreationReceiptError(
            "First reload already attempted. Inspect the receipt directory; no retry attempted."
        )
    metadata = path.lstat()
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != directory.stat().st_uid
        or metadata.st_mode & 0o077
    ):
        raise CreationReceiptError("Creation receipt must be an owner-only regular file.")
    data = path.read_bytes()
    receipt = json.loads(data)
    expected = {
        "kind": "qlix/app-creation",
        "schemaVersion": 1,
        "target": source,
        "endpoint": direct_endpoint(target),
        "appId": str(target.app_id),
        "status": "acknowledged",
    }
    if not isinstance(receipt, dict) or any(
        receipt.get(key) != value for key, value in expected.items()
    ):
        raise CreationReceiptError("Creation receipt does not acknowledge this app and endpoint.")
    return {"creationTarget": source, "receiptSha256": sha256(data).hexdigest()}


async def create_blank_app(target: PolicyTarget, policy_path: Path) -> dict[str, Any]:
    direct, name = target.direct, target.create_name
    assert direct is not None and name is not None  # resolved dedicated creation target
    directory = private_dir(policy_path.with_name(policy_path.name + ".creation"))
    receipt = directory / f"{target.name}.json"
    if receipt.exists() or receipt.is_symlink():
        raise ValueError(f"Creation already attempted. Inspect {receipt}; no retry attempted.")
    endpoint = canonical_engine_endpoint(direct.engine_url)
    record = {
        "kind": "qlix/app-creation",
        "schemaVersion": 1,
        "target": target.name,
        "endpoint": endpoint,
        "appName": name,
        "status": "attempted",
    }
    async with certificate_session(
        endpoint,
        direct.cert_dir,
        user_directory=direct.user_directory,
        user_id=direct.user_id,
        connect_ip=direct.connect_ip,
    ) as session:
        # Atomic no-clobber claim before the RPC: concurrent commands cannot both create.
        try:
            durable_json(receipt, record)
        except FileExistsError:
            raise ValueError(
                f"Creation already attempted. Inspect {receipt}; no retry attempted."
            ) from None
        try:
            reply = await session.rpc(-1, "CreateApp", [name])
            value = reply.get("qAppId") if isinstance(reply, dict) else None
            if not isinstance(value, str) or reply.get("qSuccess") is not True:
                raise ValueError("Missing creation confirmation.")
            app = UUID(value)
            if app.int == 0:
                raise ValueError("Missing app UUID.")
            durable_json(
                receipt, {**record, "status": "acknowledged", "appId": str(app)}, replace=True
            )
        except (OSError, ValueError, QlikEngineError) as exc:
            raise ValueError(
                f"Creation outcome uncertain. Inspect {receipt}; no retry attempted."
            ) from exc
    return {"appId": str(app), "receipt": str(receipt), "status": "acknowledged"}


def run(args: argparse.Namespace) -> dict[str, Any]:
    manifest = load_manifest(args.manifest)
    requested = manifest.targets.get(args.target)
    if requested is None:
        raise ValueError(f"Qlikfile has no target {args.target!r}.")
    path, target = resolve_creation_target(
        TargetRequest(requested.name, requested.connection, requested.app),
        manifest_path=manifest.path,
    )
    if args.confirm_name != target.create_name:
        raise ValueError("Creation requires the exact app name from trusted policy.")
    try:
        return run_stoppable(create_blank_app(target, path))
    except (QlikEngineError, StopRequested) as exc:
        raise ValueError(
            f"Creation interrupted or connection refused. Inspect {path}.creation/{target.name}.json before retrying."
        ) from exc
