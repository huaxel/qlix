"""Offline manifest checks and a read-only live preflight for one Qlik target.

``qlix app check`` never modifies, reloads, or saves a persistent app. Offline checks need no
credentials and deliberately do not claim Qlik script syntax, reload, or render
acceptance. A live preflight resolves through :mod:`qlix.policy`, opens the
policy's app UUID, compares the tracked QVS digest with the live script, and
audits fields, variables, bookmarks, and expressions.

Missing fields, variables, and bad-field expression findings depend on what the
last reload produced, so they are always ``not_verified``: a matching stored
script does not prove the app was reloaded with it, and a differing script
proves a reload is still pending. Findings a reload cannot fix — expression
syntax errors, dangerous field references, missing bookmarks — and script drift
itself are hard failures.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any

from .dsl.bookmark_audit import collect_bookmarks
from .dsl.compiler import compile_spec_to_dict
from .dsl.expression_audit import collect_expressions, collect_variables
from .dsl.expression_structure import ExpressionStructureError
from .dsl.field_audit import collect_fields
from .dsl.spec import FrontendSpec, QlikSpecError, parse_spec
from .engine.client import Document, EngineSession, QlikEngineError
from .engine.load_script import get_script
from .exit_codes import EXIT_CHECK_FAILED, EXIT_OK
from .lint_config import LintConfig, load_lint_config
from .manifest import ManifestError, ManifestTarget, load_manifest
from .policy import (
    READ,
    SCRIPT_SYNTAX,
    ResolvedTarget,
    TargetRequest,
    broker_script_syntax,
    open_read_only,
    resolve_target,
)
from .qvd_header import QvdHeader
from .qvd_lineage import parse_prefixes, summarize_qvds
from .reference import Reference, load_reference
from .script_lineage import LineageError, analyze_path
from .script_lint import attach_lint_scope, bind_qvd_sources, lint_script
from .script_plan import ScriptSyntaxRejected, check_direct_script_syntax, require_syntax_acceptance

SCHEMA_VERSION = 1
KIND = "qlix/app-check"

_HEX64 = re.compile(r"[0-9a-f]{64}")
_DETAIL_LIMIT = 240


def script_digest(text: str) -> str:
    """Hash a script the way Qlik stores it: BOM removed, line endings LF.

    Normalising here keeps a CRLF checkout from reporting false drift against
    the LF script the Engine returns, while any real character change still
    changes the digest.
    """
    normalized = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    return sha256(normalized.encode("utf-8")).hexdigest()


def _first_line(value: object) -> str:
    line = str(value).strip().splitlines()
    text = line[0].strip() if line else ""
    return text[: _DETAIL_LIMIT - 1] + "…" if len(text) > _DETAIL_LIMIT else text


def _check(check_id: str, detail: str, *, locations: list[str] | None = None) -> dict[str, Any]:
    entry: dict[str, Any] = {"id": check_id, "detail": _first_line(detail)}
    if locations is not None:
        entry["locations"] = list(locations)
    return entry


class Buckets:
    """The three separately reported outcomes of one check."""

    def __init__(self) -> None:
        self.passed: list[dict[str, Any]] = []
        self.failed: list[dict[str, Any]] = []
        self.not_verified: list[dict[str, Any]] = []

    def extend(
        self,
        passed: list[dict[str, Any]],
        failed: list[dict[str, Any]],
        not_verified: list[dict[str, Any]],
    ) -> None:
        self.passed.extend(passed)
        self.failed.extend(failed)
        self.not_verified.extend(not_verified)

    def render(self) -> dict[str, Any]:
        if self.failed:
            status = "failed"
        elif self.not_verified:
            status = "not_verified"
        else:
            status = "passed"
        return {
            "status": status,
            "summary": {
                "passed": len(self.passed),
                "failed": len(self.failed),
                "not_verified": len(self.not_verified),
            },
            "passed": self.passed,
            "failed": self.failed,
            "not_verified": self.not_verified,
        }


def _pending_reason(script_matches: bool) -> str:
    """Explain why a model gap is not a definite failure.

    A matching stored script is not proof that the last reload used it: the
    script may have been saved without a reload, and split save/reload phases
    make that the normal intermediate state. Only a differing script proves a
    pending reload is required; a matching one leaves reload status unknown.
    """
    if script_matches:
        return (
            "the live model does not expose these declarations, and a matching stored "
            "script does not prove the last reload used it"
        )
    return "the tracked script differs from the stored script, so a reload may provide them"


async def _audit(
    document: Any, spec: FrontendSpec, *, script_matches: bool
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Audit the live model; reload-dependent gaps are never hard failures."""
    passed: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    not_verified: list[dict[str, Any]] = []
    pending = not script_matches
    reason = _pending_reason(script_matches)

    field_uses = collect_fields(spec)
    field_names = sorted({use.name for use in field_uses})
    missing_fields = {name for name in field_names if not await document.field_exists(name)}
    if missing_fields:
        not_verified.append(
            _check(
                "fields.pending_reload" if pending else "fields.not_verified",
                f"{len(missing_fields)} declared field(s) absent from the live model; " + reason,
                locations=[use.location for use in field_uses if use.name in missing_fields],
            )
        )
    else:
        passed.append(_check("fields", f"{len(field_names)} declared field reference(s) present"))

    variable_uses = collect_variables(spec)
    variable_names = sorted({use.name for use in variable_uses})
    missing_variables = {
        name for name in variable_names if not await document.variable_exists(name)
    }
    if missing_variables:
        not_verified.append(
            _check(
                "variables.pending_reload" if pending else "variables.not_verified",
                f"{len(missing_variables)} declared variable(s) absent from the live app; "
                + reason,
                locations=[use.location for use in variable_uses if use.name in missing_variables],
            )
        )
    else:
        passed.append(_check("variables", f"{len(variable_names)} declared variable(s) present"))

    # Bookmarks are app objects created by a frontend apply, not by a script
    # reload, so drift never excuses a missing bookmark.
    bookmark_uses = collect_bookmarks(spec)
    bookmark_ids = sorted({use.bookmark_id for use in bookmark_uses})
    missing_bookmarks = {
        bookmark_id
        for bookmark_id in bookmark_ids
        if not await document.bookmark_exists(bookmark_id)
    }
    if missing_bookmarks:
        failed.append(
            _check(
                "bookmarks.missing",
                f"{len(missing_bookmarks)} bookmark(s) not found; bookmarks are applied "
                "with the frontend, not by a script reload",
                locations=[
                    use.location for use in bookmark_uses if use.bookmark_id in missing_bookmarks
                ],
            )
        )
    else:
        passed.append(_check("bookmarks", f"{len(bookmark_ids)} bookmark(s) present"))

    # A reload can define missing fields, so a bad field reference is reported as
    # unverified. A syntax error or a dangerous reference is not fixed by a
    # reload and stays a hard failure even when the tracked script differs.
    expression_uses = collect_expressions(spec)
    syntax_errors: list[str] = []
    dangerous: list[str] = []
    bad_fields: list[str] = []
    for use in expression_uses:
        result = await document.check_expression(use.expression)
        if result["qErrorMsg"]:
            syntax_errors.append(use.location)
        elif result["qDangerousFieldNames"]:
            dangerous.append(use.location)
        elif result["qBadFieldNames"]:
            bad_fields.append(use.location)
    if syntax_errors:
        failed.append(
            _check(
                "expressions.syntax",
                f"{len(syntax_errors)} expression(s) rejected as invalid by the live model; "
                "a reload does not fix syntax errors",
                locations=syntax_errors,
            )
        )
    if dangerous:
        failed.append(
            _check(
                "expressions.dangerous",
                f"{len(dangerous)} expression(s) reference dangerous fields; "
                "a reload does not clear this finding",
                locations=dangerous,
            )
        )
    if bad_fields:
        not_verified.append(
            _check(
                "expressions.pending_reload" if pending else "expressions.not_verified",
                f"{len(bad_fields)} expression(s) reference fields absent from the live model; "
                + reason,
                locations=bad_fields,
            )
        )
    if not (syntax_errors or dangerous or bad_fields):
        passed.append(_check("expressions", f"{len(expression_uses)} expression(s) accepted"))

    return passed, failed, not_verified


async def live_preflight(
    script_text: str, document: Any, spec_text: str, tracked_sha256: str
) -> dict[str, Any]:
    """Compare the live script and audit one app without any write.

    Shared by the direct transport and the SSO broker so both report the same
    buckets. Never returns script text, expressions, field names, or values.
    """
    if _HEX64.fullmatch(tracked_sha256) is None:
        raise ValueError("Tracked script digest must be 64 lowercase hex characters.")
    live_sha256 = script_digest(script_text)
    script_matches = live_sha256 == tracked_sha256
    spec = parse_spec(spec_text)
    passed, failed, not_verified = await _audit(document, spec, script_matches=script_matches)
    if script_matches:
        passed.insert(
            0,
            _check(
                "script.digest",
                "stored script matches the tracked digest; this does not verify that "
                "the last reload used it",
            ),
        )
    else:
        failed.insert(
            0,
            _check(
                "script.digest",
                "live script differs from the tracked digest; review the script change "
                "and reload before treating dependent findings as final",
            ),
        )
    return {
        "appId": document.app_id,
        "scriptSha256": live_sha256,
        "trackedScriptSha256": tracked_sha256,
        "scriptMatch": script_matches,
        "passed": passed,
        "failed": failed,
        "not_verified": not_verified,
    }


async def broker_preflight(
    session: EngineSession,
    document: Document,
    spec_text: object,
    tracked_sha256: object,
) -> dict[str, Any]:
    """Broker-side entry point for ``preflight_app``; reads the script and audits."""
    if not isinstance(spec_text, str):
        raise ValueError("Preflight requires the tracked sheet YAML text.")
    if not isinstance(tracked_sha256, str) or _HEX64.fullmatch(tracked_sha256) is None:
        raise ValueError("Preflight requires a tracked script sha256 digest.")
    script = await get_script(session, document.handle)
    return await live_preflight(script, document, spec_text, tracked_sha256)


def _lineage_checks(
    target: ManifestTarget,
    buckets: Buckets,
    prefix: str,
    root: Path,
    on_include: Callable[[Path, str], None] | None,
    script_text: str,
) -> dict[str, Any] | None:
    """Report the script's literal tables, sources and outputs, offline.

    A missing or cyclic literal include is a hard failure: the tracked target
    cannot load as written. Variables or tables that nothing in the tracked
    files declares are reported but never fail the check, because Qlik apps
    routinely supply them from an app-level prefix or a deployment override.
    """
    try:
        lineage = analyze_path(target.script, root=root, on_include=on_include, source=script_text)
    except LineageError as exc:
        buckets.failed.append(_check(f"{prefix}.script.lineage", _first_line(exc)))
        return None
    by_code: dict[str, list[dict[str, Any]]] = {}
    for issue in lineage["issues"]:
        by_code.setdefault(issue["code"], []).append(issue)
    for code, issues in by_code.items():
        first = issues[0]
        locations = ", ".join(f"{Path(item['file']).name}:{item['line']}" for item in issues[:3])
        more = f" (+{len(issues) - 3} more)" if len(issues) > 3 else ""
        buckets.failed.append(
            _check(
                f"{prefix}.script.lineage",
                f"{code}: {_first_line(first['detail'])} ({locations}{more})",
            )
        )
    if not lineage["issues"]:
        buckets.passed.append(
            _check(
                f"{prefix}.script.lineage",
                "static lineage: "
                f"{len(lineage['tables'])} table(s), {len(lineage['inputs'])} input(s), "
                f"{len(lineage['outputs'])} output(s), "
                f"{len(lineage['unresolved'])} unresolved reference(s)",
            )
        )
    return lineage


def _offline_checks(
    target: ManifestTarget, root: Path, *, on_include: Callable[[Path, str], None] | None = None
) -> tuple[Buckets, str | None, str | None, dict[str, Any] | None]:
    """Check tracked files offline; return decoded sources when they are usable."""
    buckets = Buckets()
    prefix = f"targets.{target.name}"
    lineage: dict[str, Any] | None = None
    script_text: str | None = None
    try:
        raw_script = target.script.read_bytes()
    except OSError as exc:
        buckets.failed.append(_check(f"{prefix}.script.read", _first_line(exc)))
    else:
        try:
            script_text = raw_script.decode("utf-8")
        except UnicodeDecodeError:
            buckets.failed.append(_check(f"{prefix}.script.read", "script is not valid UTF-8"))
        else:
            if not script_text.strip():
                buckets.failed.append(_check(f"{prefix}.script.read", "script is empty"))
                script_text = None
            else:
                buckets.passed.append(
                    _check(
                        f"{prefix}.script.digest",
                        f"tracked sha256 {script_digest(script_text)}",
                    )
                )

    if script_text is not None:
        lineage = _lineage_checks(target, buckets, prefix, root, on_include, script_text)

    sheet_text: str | None = None
    try:
        sheet_text = target.sheets.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        buckets.failed.append(_check(f"{prefix}.sheets.read", _first_line(exc)))
    if sheet_text is not None:
        try:
            spec = parse_spec(sheet_text)
            compile_spec_to_dict(spec)
        except QlikSpecError as exc:
            locations = list(exc.locations) if isinstance(exc, ExpressionStructureError) else None
            buckets.failed.append(
                _check(f"{prefix}.structure", _first_line(exc), locations=locations)
            )
        else:
            buckets.passed.append(
                _check(
                    f"{prefix}.structure",
                    "sheet YAML compiles and its chart structure is supported",
                )
            )
    buckets.not_verified.append(
        _check(
            f"{prefix}.script.syntax",
            "offline checks cannot verify Qlik script syntax; run a live syntax check",
        )
    )
    buckets.not_verified.append(
        _check(
            f"{prefix}.render",
            "offline checks cannot verify a reload or rendering",
        )
    )
    return buckets, script_text, sheet_text, lineage


def _validated_live(
    result: object, app_id: str, tracked_sha256: str
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    if not isinstance(result, dict):
        raise ValueError("Live preflight returned an invalid report.")
    if result.get("appId") != app_id:
        raise ValueError("Live preflight returned another app identity.")
    live_sha256 = result.get("scriptSha256")
    if not isinstance(live_sha256, str) or _HEX64.fullmatch(live_sha256) is None:
        raise ValueError("Live preflight returned an invalid script digest.")
    script_match = result.get("scriptMatch")
    if type(script_match) is not bool:
        raise ValueError("Live preflight returned an invalid script comparison.")
    if script_match is not (live_sha256 == tracked_sha256):
        raise ValueError("Live preflight script comparison is inconsistent.")
    buckets: dict[str, list[dict[str, Any]]] = {}
    for name in ("passed", "failed", "not_verified"):
        value = result.get(name)
        if not isinstance(value, list) or not all(
            isinstance(entry, dict)
            and isinstance(entry.get("id"), str)
            and isinstance(entry.get("detail"), str)
            for entry in value
        ):
            raise ValueError(f"Live preflight returned invalid {name} entries.")
        buckets[name] = value
    summary = {
        "liveSha256": live_sha256,
        "trackedSha256": tracked_sha256,
        "match": script_match,
    }
    return summary, buckets["passed"], buckets["failed"], buckets["not_verified"]


@dataclass(frozen=True)
class _ScriptLint:
    reference: Reference | None
    sources: dict[str, dict[str, QvdHeader]]
    prefixes: dict[str, dict[str, str]]
    require_qvd_evidence: bool

    @classmethod
    def from_args(
        cls,
        args: argparse.Namespace,
        targets: Mapping[str, ManifestTarget],
        prefixes: Mapping[tuple[str, str], str],
        config: LintConfig | None,
        *,
        configured: bool,
    ) -> _ScriptLint | None:
        if not args.lint_scripts and not configured:
            if args.lint_ref is not None or args.qvd_source or args.require_qvd_evidence:
                raise ValueError(
                    "--lint-ref, --qvd-source and --require-qvd-evidence require --lint-scripts."
                )
            return None
        grouped: dict[str, list[str]] = {}
        for binding in args.qvd_source:
            target, separator, source = binding.partition("=")
            if not separator or target not in targets or (args.target and target != args.target):
                raise ValueError("--qvd-source requires a selected TARGET=LIB_URI=QVD_OR_SCHEMA.")
            grouped.setdefault(target, []).append(source)
        ref_path = args.lint_ref if config is None else config.reference
        if ref_path is not None and not ref_path.is_file():
            raise ValueError(f"Lint function reference is not a regular file: {ref_path}")
        reference = load_reference(ref_path) if ref_path is not None else None
        if config is not None:
            grouped = {
                name: values
                for name, values in config.sources.items()
                if not args.target or args.target == name
            }
        by_target: dict[str, dict[str, str]] = {}
        for (target, variable), prefix in prefixes.items():
            by_target.setdefault(target, {})[variable] = prefix
        return cls(
            reference,
            {target: bind_qvd_sources(values) for target, values in grouped.items()},
            by_target,
            configured or args.require_qvd_evidence,
        )

    def _lint(self, target: ManifestTarget, path: Path, text: str, root: Path) -> dict[str, object]:
        return lint_script(
            text,
            base_dir=path.parent,
            reference=self.reference,
            qvd_sources=self.sources.get(target.name),
            qvd_prefixes=self.prefixes.get(target.name),
            qvd_root=root,
            require_qvd_evidence=self.require_qvd_evidence,
        )

    def check(
        self,
        target: ManifestTarget,
        root: Path,
        reports: dict[str, Any],
    ) -> tuple[Buckets, str | None, str | None, dict[str, Any] | None]:
        includes: list[dict[str, object]] = []

        def visit_include(path: Path, text: str) -> None:
            includes.append({"file": str(path), **self._lint(target, path, text, root)})

        offline = _offline_checks(target, root, on_include=visit_include)
        buckets, script_text, _, lineage = offline
        if script_text is None:
            return offline  # The associated read failure is already reported.
        result = {
            "file": str(target.script),
            **self._lint(target, target.script, script_text, root),
        }
        # Lineage has its own check bucket; count only lint findings here.
        scope = attach_lint_scope(
            result,
            includes,
            {"includes": (lineage or {}).get("includes", [])},
            require_qvd_evidence=self.require_qvd_evidence,
        )
        reports[target.name] = result
        check_id = f"targets.{target.name}.script.lint"
        if scope == "errors":
            buckets.failed.append(
                _check(check_id, "offline script lint rejected the candidate; see scriptLint")
            )
        elif scope in {"not_verified", "warnings"}:
            buckets.not_verified.append(
                _check(
                    check_id,
                    "warnings, unverified sources/includes, or no function reference; see scriptLint",
                )
            )
        else:
            buckets.passed.append(_check(check_id, "no findings in the offline lint checks"))
        return offline


async def _check_candidate_syntax(
    resolved: ResolvedTarget,
    script_text: str,
    buckets: Buckets,
) -> dict[str, Any]:
    candidate = script_text.encode("utf-8")
    check_id = f"targets.{resolved.name}.script.syntax"
    report: dict[str, Any] = {"scriptSha256": sha256(candidate).hexdigest()}
    try:
        if resolved.transport == "sso":
            verdict = await broker_script_syntax(resolved, script_text)
            require_syntax_acceptance(candidate, verdict)
        else:
            await check_direct_script_syntax(resolved, candidate)
    except ScriptSyntaxRejected as exc:
        report.update(status="rejected", errorCount=exc.count)
        if exc.locations:
            report["syntaxLocations"] = exc.locations
        buckets.failed.append(
            _check(check_id, f"Engine reported {exc.count} script syntax error(s)")
        )
    else:
        report.update(status="accepted", errorCount=0)
        buckets.passed.append(_check(check_id, "exact script accepted in a temporary Engine app"))
    buckets.not_verified = [entry for entry in buckets.not_verified if entry["id"] != check_id]
    return report


async def _run(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    if args.check_script_syntax and args.target is None:
        raise ValueError("--check-script-syntax requires a policy-bound --target.")
    manifest_path: Path = args.manifest
    report: dict[str, Any] = {
        "schemaVersion": SCHEMA_VERSION,
        "kind": KIND,
        "mode": "live" if args.target else "offline",
        "manifest": {"path": str(manifest_path), "version": None, "target": args.target},
        "lineage": {},
    }
    try:
        manifest = load_manifest(manifest_path)
    except ManifestError as exc:
        buckets = Buckets()
        buckets.failed.append(_check("manifest", _first_line(exc)))
        report.update(buckets.render())
        return report, EXIT_CHECK_FAILED
    report["manifest"]["version"] = manifest.version
    configured = manifest.lint_evidence is not None
    if configured and args.lint_config is not None:
        raise ValueError("--lint-config cannot override Qlikfile lint_evidence.")
    config_path = manifest.lint_evidence or args.lint_config
    config = None
    if config_path is not None:
        if not args.lint_scripts and not configured:
            raise ValueError("--lint-config requires --lint-scripts.")
        if args.lint_ref is not None or args.qvd_source or args.qvd_prefix:
            raise ValueError(
                "Do not combine --lint-config with --lint-ref, --qvd-source or --qvd-prefix."
            )
        config = load_lint_config(config_path, manifest.targets)
        report["lintConfig"] = {"file": str(config.path), "sha256": config.sha256}
    prefixes = (
        config.prefixes if config is not None else parse_prefixes(args.qvd_prefix, manifest.targets)
    )
    script_lint = _ScriptLint.from_args(
        args, manifest.targets, prefixes, config, configured=configured
    )
    lint_reports: dict[str, Any] = {}
    if script_lint is not None:
        report["scriptLint"] = lint_reports

    if args.target is None:
        buckets = Buckets()
        lineages: dict[str, Any] = {}
        for target in manifest.targets.values():
            root = manifest_path.parent
            target_buckets, _script, _sheets, lineage = (
                script_lint.check(target, root, lint_reports)
                if script_lint is not None
                else _offline_checks(target, root)
            )
            if lineage is not None:
                lineages[target.name] = lineage
            buckets.extend(
                target_buckets.passed, target_buckets.failed, target_buckets.not_verified
            )
            buckets.not_verified.append(
                _check(
                    f"targets.{target.name}.live",
                    "live preflight not requested; no credentials were used",
                )
            )
        report["lineage"] = lineages
        report["qvdLineage"] = summarize_qvds(manifest.targets, lineages, prefixes)
        report.update(buckets.render())
        return report, EXIT_CHECK_FAILED if buckets.failed else EXIT_OK

    live_target = manifest.targets.get(args.target)
    if live_target is None:
        raise ValueError(f"Qlikfile {manifest_path} has no target {args.target!r}.")
    root = manifest_path.parent
    buckets, script_text, sheet_text, lineage = (
        script_lint.check(live_target, root, lint_reports)
        if script_lint is not None
        else _offline_checks(live_target, root)
    )
    if lineage is not None:
        report["lineage"][live_target.name] = lineage
    if buckets.failed:
        report.update(buckets.render())
        return report, EXIT_CHECK_FAILED
    assert script_text is not None and sheet_text is not None

    tracked_sha256 = script_digest(script_text)
    resolved: ResolvedTarget = resolve_target(
        TargetRequest(
            name=live_target.name, connection=live_target.connection, app=live_target.app
        ),
        manifest_path=manifest_path,
        operation=SCRIPT_SYNTAX if args.check_script_syntax else READ,
    )
    report["policy"] = {"path": str(resolved.policy_path)}
    report["target"] = {
        "name": resolved.name,
        "transport": resolved.transport,
        "connection": resolved.connection,
        "appId": str(resolved.app_id),
        "capabilities": sorted(resolved.capabilities),
    }
    try:
        if args.check_script_syntax:
            report["scriptSyntax"] = await _check_candidate_syntax(resolved, script_text, buckets)
            if buckets.failed:
                buckets.not_verified.append(
                    _check(
                        f"targets.{resolved.name}.live",
                        "persistent app preflight skipped after syntax rejection",
                    )
                )
                report.update(buckets.render())
                return report, EXIT_CHECK_FAILED
        async with open_read_only(resolved) as app:
            result = await app.preflight(sheet_text, tracked_sha256)
    except QlikEngineError as exc:
        raise ValueError(str(exc)) from exc
    summary, passed, failed, not_verified = _validated_live(
        result, str(resolved.app_id), tracked_sha256
    )
    buckets.extend(passed, failed, not_verified)
    report["script"] = summary
    report.update(buckets.render())
    return report, EXIT_CHECK_FAILED if buckets.failed else EXIT_OK


def run(args: argparse.Namespace) -> int:
    """Run the check, print one report (human summary in a TTY, JSON otherwise), and return its exit code."""
    report, code = asyncio.run(_run(args))
    if not getattr(args, "json", False) and sys.stdout.isatty():
        from .terminal import format_app_check, use_color

        print(format_app_check(report, color=use_color()))
    else:
        print(json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False))
    return code
