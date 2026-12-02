import hashlib
import json

from qlik_ctl.cli import main


def test_private_offline_diff_preserves_line_endings_and_never_clobbers(tmp_path, capsys):
    before, after, out = (tmp_path / name for name in ("before", "after", "diff"))
    before.write_bytes(b"LET private = 1;\r\n")
    after.write_bytes(b"LET private = 2;")
    args = ["script", "diff", str(before), str(after), "--output", str(out)]
    assert main(args) == 0
    printed = capsys.readouterr().out
    assert "LET private" not in printed
    report = json.loads(printed)
    assert report["changed"]
    assert report["beforeSha256"] == hashlib.sha256(before.read_bytes()).hexdigest()
    assert report["candidateSha256"] == hashlib.sha256(after.read_bytes()).hexdigest()
    diff = out.read_bytes()
    assert b"-LET private = 1;\r\n+LET private = 2;\n\\ No newline at end of file\n" in diff
    assert out.stat().st_mode & 0o777 == 0o600
    assert main(args) == 1
    assert out.read_bytes() == diff
