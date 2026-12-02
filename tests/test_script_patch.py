import hashlib
import json

import pytest

from qlik_ctl.cli import main
from qlik_ctl.script_patch import patch_script


def change(before, after):
    return {"name": "reviewed", "before": before, "after": after}


def test_edits_resolve_against_original_not_previous_replacement():
    changes = [change("A", "B"), change("B", "C")]
    assert patch_script("A B", changes) == ("B C", 2)
    assert patch_script("A B", changes[::-1]) == ("B C", 2)


@pytest.mark.parametrize(
    "source,changes,message",
    [
        ("aaaa", [change("aaa", "x")], "exactly one"),
        ("ABCD", [change("ABC", "x"), change("CD", "y")], "overlap"),
        ("ABCD", [change("Z", "x")], "exactly one"),
        ("ABCD", [change("", "x")], "nonempty before"),
        ("ABCD", [], "nonempty changes"),
    ],
)
def test_ambiguous_or_malformed_changes_fail_closed(source, changes, message):
    with pytest.raises(ValueError, match=message):
        patch_script(source, changes)


def test_cli_preserves_crlf_and_never_clobbers(tmp_path, capsys):
    src, manifest, output = (tmp_path / name for name in ("source.qvs", "patch.json", "out.qvs"))
    before, after = b"LET v = 1;\r\n", b"LET v = 2;\r\n"
    src.write_bytes(before)
    manifest.write_text(json.dumps({"scope": "fixture", "changes": [change("= 1", "= 2")]}))
    arguments = ["script", "patch", str(src), "--manifest", str(manifest), "--output", str(output)]
    assert main(arguments) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["sourceSha256"] == hashlib.sha256(before).hexdigest()
    assert report["candidateSha256"] == hashlib.sha256(after).hexdigest()
    assert output.read_bytes() == after
    assert output.stat().st_mode & 0o777 == 0o600
    assert main(arguments) == 1
    assert output.read_bytes() == after
    assert main([*arguments[:-1], str(src)]) == 1
    assert src.read_bytes() == before


def test_invalid_manifest_never_creates_artifact_or_prints_fragments(tmp_path, capsys):
    src, manifest, output = (tmp_path / name for name in ("source.qvs", "patch.json", "out.qvs"))
    src.write_text("LET a = 1;")
    manifest.write_text(json.dumps({"changes": [change("sensitive fragment", "x")]}))
    assert (
        main(["script", "patch", str(src), "--manifest", str(manifest), "--output", str(output)])
        == 1
    )
    assert "sensitive fragment" not in capsys.readouterr().err
    assert not output.exists()
