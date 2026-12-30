import json
import os
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import pytest

from qlix import app_apply
from qlix.app_reload import _execute as execute_reload
from qlix.cli import main
from qlix.engine import certificate
from qlix.script_plan import plan_script

APP = UUID("00000000-0000-0000-0000-000000000001")
ENDPOINT = "wss://engine.invalid:4747"
SCRIPT = b"LET x = 1;"


@pytest.fixture
def workflow(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    run = tmp_path / "run"
    run.mkdir(mode=0o700)
    manifest, script, sheets = (
        root / name for name in ("Qlikfile.toml", "load.qvs", "sheets.yaml")
    )
    manifest.write_text(
        'version = 1\n[targets.smoke]\nconnection = "work"\n'
        'script = "load.qvs"\nsheets = "sheets.yaml"\n'
    )
    script.write_bytes(SCRIPT)
    sheets.write_bytes(
        (Path(__file__).resolve().parents[1] / "examples/bi-as-code.yaml").read_bytes()
    )
    for name in ("root.pem", "client.pem", "client_key.pem"):
        (tmp_path / name).touch()
        (tmp_path / name).chmod(0o600)
    policy = tmp_path / "policy.toml"
    text = f'''version = 1
[targets.smoke]
transport = "direct"
connection = "work"
engine_url = "{ENDPOINT}"
cert_dir = "{tmp_path}"
user_directory = "TEST"
user_id = "service"
apps = ["{APP}"]
capabilities = ["script_save", "reload", "frontend_apply"]
'''
    policy.write_text(text)
    monkeypatch.setenv("QLIX_POLICY_FILE", str(policy))
    monkeypatch.setenv("QLIX_RUNTIME_DIR", str(tmp_path / "runtime"))
    calls = []
    failure = set()

    def recorded(name, expected_hash):
        calls.append(name)
        state = json.loads((run / "run.json").read_text())
        assert state["status"] == "started" and state["phase"] == name
        plan = json.loads((run / name / "reviewed-app-plan.json").read_text())
        assert state["planHash"] == plan["planHash"]
        assert expected_hash
        if name in failure:
            raise OSError("lost reply")

    async def script_apply(candidate, plan, directory, target, *, progress, on_leased):
        on_leased()
        assert candidate == SCRIPT and target.app_id == APP and directory == run / "script"
        recorded("script", plan["planHash"])
        return {"status": "verified", "saved": True}

    async def reload(
        target,
        plan,
        fields,
        directory,
        *,
        expected_before,
        first_reload_claim,
        progress,
        on_attempt,
    ):
        on_attempt()
        assert target.app_id == APP and fields == ("SmokeValue",)
        assert expected_before == (None if first_reload_claim else "before")
        recorded("reload", plan["planHash"])
        return {"status": "verified", "saved": True, "lastReloadTime": "after"}

    async def frontend(target, spec, review, directory, *, progress, on_prepared):
        on_prepared()
        recorded("frontend", review["reviewHash"])
        return {"status": "verified", "saved": False}

    monkeypatch.setattr(app_apply.script_apply, "_apply_direct", script_apply)
    monkeypatch.setattr(app_apply.app_reload, "_execute", reload)
    monkeypatch.setattr(app_apply.app_frontend, "_apply", frontend)

    def invoke(phase, *, changed=False, stamp="before", mutate=None, extra=()):
        binding = {"appId": str(APP), "endpoint": ENDPOINT}
        digest = sha256(SCRIPT).hexdigest()
        observed = "0" * 64 if changed else digest
        script_plan = plan_script(SCRIPT, APP, {**binding, "sha256": observed})
        frontend_review = None
        if phase == "frontend":
            spec = app_apply.parse_spec(sheets)
            frontend_review = app_apply.app_frontend.build_frontend_review(
                spec,
                binding,
                digest,
                stamp,
                {
                    "appId": str(APP),
                    "sheets": [],
                    "libraryObjects": [],
                    "modelFields": ["SmokeValue"],
                },
                {"appId": str(APP), "masters": {}, "masterLibraryComplete": True},
                None,
            )
        review = {
            "schemaVersion": 1,
            "kind": "qlix/app-plan",
            "target": binding,
            "sourceSha256": {"script": digest, "sheets": sha256(sheets.read_bytes()).hexdigest()},
            "observed": {"scriptSha256": observed, "lastReloadTime": stamp},
            "scriptPlan": script_plan,
            "frontendReview": frontend_review,
        }
        if mutate:
            mutate(review)
        review["planHash"] = app_apply._hash(review)
        path = tmp_path / "review.json"
        path.write_text(json.dumps(review))
        return main(
            [
                "app",
                "apply",
                str(manifest),
                "--target",
                "smoke",
                "--phase",
                phase,
                "--review-plan",
                str(path),
                "--confirm-plan",
                review["planHash"],
                "--run-dir",
                str(run),
                *extra,
            ]
        )

    return invoke, calls, failure, run, policy, text


def test_guarded_resume_requires_fresh_review_after_reload(workflow):
    invoke, calls, _, run, _, _ = workflow
    assert invoke("reload") == 2
    assert invoke("script", changed=True) == 0
    assert invoke("frontend") == 2
    assert invoke("reload") == 0
    assert invoke("frontend") == 2
    assert invoke("frontend", stamp="after") == 0
    assert invoke("frontend", stamp="after") == 2
    assert calls == ["script", "reload", "frontend"]
    assert json.loads((run / "run.json").read_text())["phase"] == "frontend"


def test_busy_endpoint_preserves_verified_predecessor(workflow, monkeypatch):
    invoke, calls, _, run, _, _ = workflow
    assert invoke("script", changed=True) == 0
    predecessor = (run / "run.json").read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(app_apply.app_reload, "_execute", execute_reload)
        patch.setattr(
            certificate, "certificate_session", lambda *a, **k: pytest.fail("opened Engine")
        )
        lease = app_apply.broker.lock_endpoint(ENDPOINT)
        try:
            assert invoke("reload") == 1
        finally:
            os.close(lease)
    assert (run / "run.json").read_bytes() == predecessor
    assert not (run / "reload").exists()
    assert invoke("reload") == 0
    assert calls == ["script", "reload"]


def test_existing_reload_directory_requires_inspection_before_any_setup(workflow, monkeypatch):
    invoke, _, _, run, _, _ = workflow
    assert invoke("script", changed=True) == 0
    predecessor = (run / "run.json").read_bytes()
    # An interruption may leave the directory before its started state was installed.
    (run / "reload").mkdir(mode=0o700)
    evidence = run / "reload/reviewed-app-plan.json"
    evidence.write_bytes(b"existing private evidence")
    monkeypatch.setattr(app_apply.app_reload, "_execute", execute_reload)
    monkeypatch.setattr(
        certificate, "certificate_session", lambda *a, **k: pytest.fail("opened Engine")
    )
    assert invoke("reload") == 1
    assert (run / "run.json").read_bytes() == predecessor
    assert evidence.read_bytes() == b"existing private evidence"


def test_uncertain_phase_is_not_replayed(workflow):
    invoke, calls, failure, run, _, _ = workflow
    assert invoke("script", changed=True) == 0
    failure.add("reload")
    assert invoke("reload") == 1
    assert invoke("reload") == 2
    assert invoke("frontend", stamp="after") == 2
    assert calls == ["script", "reload"]
    assert json.loads((run / "run.json").read_text())["status"] == "started"


def test_individual_grants_and_bound_inputs_rechecked(workflow):
    invoke, calls, _, _, policy, text = workflow
    policy.write_text(text.replace(', "reload"', ""))
    assert invoke("script", changed=True) == 0
    assert invoke("reload") == 1
    policy.write_text(text)
    assert invoke("reload", mutate=lambda r: r["sourceSha256"].update(sheets="wrong")) == 2
    assert calls == ["script"]


@pytest.mark.parametrize("problem", [None, "wrong_app", "changed_receipt", "no_script_phase"])
def test_first_reload_requires_matching_receipt_and_verified_script(workflow, problem):
    from qlix.artifacts import durable_json

    invoke, calls, _, run, policy, _ = workflow
    directory = policy.with_name(policy.name + ".creation")
    directory.mkdir(mode=0o700)
    receipt_path = directory / "blank.json"
    receipt = {
        "kind": "qlix/app-creation",
        "schemaVersion": 1,
        "target": "blank",
        "endpoint": ENDPOINT,
        "appId": str(APP if problem != "wrong_app" else UUID(int=2)),
        "status": "acknowledged",
    }
    durable_json(receipt_path, receipt)
    digest = sha256(receipt_path.read_bytes()).hexdigest()
    if problem == "changed_receipt":
        durable_json(receipt_path, {**receipt, "appName": "changed"}, replace=True)
    if problem != "no_script_phase":
        assert invoke("script", changed=True, stamp=None) == 0
        assert invoke("reload", stamp=None) == 2

    def first_reload(review):
        review["firstReload"] = {"creationTarget": "blank", "receiptSha256": digest}
        review["phases"] = {"reload": "first_reload"}

    code = invoke("reload", stamp=None, mutate=first_reload)
    if problem is None:
        assert code == 0
        assert json.loads((run / "run.json").read_bytes())["lastReloadTime"] == "after"
        assert invoke("reload", stamp=None, mutate=first_reload) == 2
        assert invoke("frontend", stamp="after") == 0
        assert calls == ["script", "reload", "frontend"]
    else:
        # Receipt or ordering refusals are check failures, never an Engine call.
        assert code == 2 and "reload" not in calls


@pytest.mark.parametrize(
    ("mode", "tty", "visible"),
    [("auto", True, True), ("auto", False, False), ("plain", False, True), ("never", True, False)],
)
def test_apply_progress_is_separate_from_result(workflow, monkeypatch, capsys, mode, tty, visible):
    import sys

    monkeypatch.setattr(sys.stderr, "isatty", lambda: tty)
    invoke, _, failures, *_ = workflow
    assert invoke("script", changed=True, extra=("--progress", mode)) == 0
    out = capsys.readouterr()
    assert json.loads(out.out)["status"] == "verified"
    assert ("Verified script phase; saved" in out.err) == visible
    failures.add("reload")
    assert invoke("reload", extra=("--progress", mode)) == 1
    err = capsys.readouterr().err
    assert ("Running approved reload phase" in err) == visible
    assert "Verified reload" not in err and "lost reply" in err


@pytest.mark.parametrize(
    ("setting", "extra", "visible"),
    [
        ("plain", (), True),
        ("never", ("--progress", "plain"), True),
        ("plain", ("--progress", "auto"), False),
        ("invalid", ("--progress", "never"), False),
    ],
)
def test_progress_environment_is_a_default(workflow, monkeypatch, capsys, setting, extra, visible):
    monkeypatch.setenv("QLIX_PROGRESS", setting)
    invoke, *_ = workflow
    assert invoke("script", changed=True, extra=extra) == 0
    captured = capsys.readouterr()
    assert ("Verified script phase; saved" in captured.err) == visible
    assert json.loads(captured.out)["saved"] is True


def test_invalid_progress_default_refuses_before_phase(workflow, monkeypatch, capsys):
    invoke, calls, _, run, *_ = workflow
    monkeypatch.setenv("QLIX_PROGRESS", "not-a-mode")
    assert invoke("script", changed=True) == 1
    captured = capsys.readouterr()
    assert "QLIX_PROGRESS" in captured.err and not captured.out
    assert calls == [] and not list(run.iterdir())
