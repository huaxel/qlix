"""Exercise the installed qlix CLI in the wheel smoke test's private directory."""

import json
import subprocess
import sys
from hashlib import sha256
from pathlib import Path
from typing import Any


def require(condition: bool, message: str) -> None:
    if not condition:
        raise SystemExit(message)


def main(qlix: str) -> None:
    def run(*args: str, expected: int = 0, stdin: str | None = None) -> str:
        process = subprocess.run(
            [qlix, *args], input=stdin, capture_output=True, text=True, timeout=30, check=False
        )
        require(
            process.returncode == expected,
            f"{args[:2]} exited {process.returncode}, expected {expected}: {process.stderr}",
        )
        return process.stdout

    def report(*args: str, expected: int = 0) -> dict[str, Any]:
        return dict(json.loads(run(*args, expected=expected)))

    Path("capture.json").write_text(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "qFunctions": [{"qName": "fAbs", "qGroup": "NUM", "qSignature": "num fAbs (x)"}]
                },
            }
        ),
        encoding="utf-8",
    )
    imported = report("ref", "import", "capture.json", "--engine-version", "fixture")
    require(imported["functionCount"] == 1, "Incorrect function catalogue count")
    lookup = report("ref", "fn", "Abs", "--ref", "qlix-functions.json")
    require(lookup["suggestions"][0]["name"] == "fAbs", "Missing imported function suggestion")

    qvd = Path("fixture.qvd")
    qvd.write_bytes(
        b"<QvdTableHeader><Fields>"
        b"<QvdFieldHeader><FieldName>Amount</FieldName><NumberFormat><Type>REAL</Type>"
        b"</NumberFormat></QvdFieldHeader>"
        b"<QvdFieldHeader><FieldName>Day</FieldName><NumberFormat><Type>DATE</Type>"
        b"</NumberFormat></QvdFieldHeader>"
        b"</Fields></QvdTableHeader>\r\n\x00fixture binary content"
    )
    exported = report("qvd", "schema", str(qvd), "-o", "schema.json")
    require(exported["fieldCount"] == 2, "Incorrect field count in QVD export")
    require(
        b"fixture binary" not in Path("schema.json").read_bytes(), "QVD data leaked into schema"
    )
    qvd.unlink()  # Subsequent checks must work from metadata alone.

    Path("Qlikfile.toml").write_text(
        'version = 1\n[targets.fixture]\nconnection = "fixture"\n'
        'script = "load.qvs"\nsheets = "sheets.yaml"\n',
        encoding="utf-8",
    )
    Path("load.qvs").write_text("INCLUDE [module.qvs];\n", encoding="utf-8")
    module = Path("module.qvs")
    module.write_text(
        "LOAD Num#(Amount), Date#(Day) FROM [$(vFixture)source.qvd] (qvd);\n", encoding="utf-8"
    )
    args = ("app", "check", "Qlikfile.toml", "--lint-scripts", "--require-qvd-evidence")
    missing = report(*args, expected=2)["scriptLint"]["fixture"]["qvdEvidence"]
    require(
        missing["missingPrefixes"][0]["variable"] == "vFixture", "Lint did not follow the include"
    )
    options = (
        "--qvd-prefix",
        "fixture.vFixture=lib://Fixtures/",
        "--qvd-source",
        "fixture=lib://Fixtures/source.qvd=schema.json",
    )
    wrong = report(*args, *options, expected=2)["scriptLint"]["fixture"]["includes"][0]
    require(
        [entry["code"] for entry in wrong["findings"]] == ["redundant_type_interpretation"] * 2,
        "Installed lint did not catch both type errors",
    )
    Path("lint-evidence.toml").write_text(
        'version = 1\nreference = "qlix-functions.json"\n'
        '[targets.fixture.prefixes]\nvFixture = "lib://Fixtures/"\n'
        '[targets.fixture.qvds]\n"lib://Fixtures/source.qvd" = "schema.json"\n',
        encoding="utf-8",
    )
    manifest = Path("Qlikfile.toml")
    manifest.write_text(
        'lint_evidence = "lint-evidence.toml"\n' + manifest.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    project_check = ("app", "check", "Qlikfile.toml")
    configured_wrong = report(*project_check, expected=2)["scriptLint"]["fixture"]["includes"][0]
    require(
        [entry for entry in configured_wrong["findings"] if entry["severity"] == "error"]
        == wrong["findings"],
        "Manifest check did not report the same script lint errors",
    )
    module.write_text(
        "LOAD Num(Amount), Date(Day) FROM [$(vFixture)source.qvd] (qvd);\n", encoding="utf-8"
    )
    corrected = report(*project_check)
    require(
        corrected["failed"] == [] and corrected["status"] == "not_verified",
        "Incorrect corrected check verdict",
    )

    checked_module = corrected["scriptLint"]["fixture"]["includes"][0]
    require(
        checked_module["qvdInputs"][0]["sha256"]
        == sha256(Path("schema.json").read_bytes()).hexdigest(),
        "Installed lint did not identify exact QVD schema bytes",
    )
    require(
        checked_module["reference"]["sha256"]
        == sha256(Path("qlix-functions.json").read_bytes()).hexdigest(),
        "Installed lint did not identify exact catalogue bytes",
    )
    sheet = Path("sheets.yaml")
    good_sheet = sheet.read_text(encoding="utf-8")
    bad_sheet = good_sheet.replace('expression: "1"', 'expression: "1 +"', 1)
    require(bad_sheet != good_sheet, "The synthetic measure fixture changed")
    sheet.write_text(bad_sheet, encoding="utf-8")
    bad_formula = report(*project_check, expected=2)
    require(
        any(
            failure["id"] == "targets.fixture.structure"
            and "measures.constant.expression" in failure.get("locations", [])
            for failure in bad_formula["failed"]
        ),
        "Installed compiler did not flag the broken measure formula",
    )

    messages = (
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18"},
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "ref_fn", "arguments": {"name": "fAbs"}},
        },
    )
    replies = run(
        "mcp",
        "--ref",
        "qlix-functions.json",
        stdin="".join(json.dumps(msg) + "\n" for msg in messages),
    )
    initialized, lookup_reply = (json.loads(row) for row in replies.splitlines())
    require(
        initialized["result"]["protocolVersion"] == "2025-06-18", "Incorrect packaged MCP handshake"
    )
    payload = json.loads(lookup_reply["result"]["content"][0]["text"])
    require(
        payload["found"] and payload["name"] == "fAbs", "Packaged MCP did not read the catalogue"
    )
    print("Installed wheel: catalogue, QVD schema, offline CI lint and MCP checks passed.")


if __name__ == "__main__":
    main(sys.argv[1])
