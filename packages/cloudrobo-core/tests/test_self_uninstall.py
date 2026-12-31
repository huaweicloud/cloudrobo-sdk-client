import os
import subprocess
import sys
import tempfile
from types import SimpleNamespace

from click.testing import CliRunner
from cloudrobo_core.cli import self_cmd


def test_uninstall_does_not_use_shared_temp_dir(tmp_path, monkeypatch):
    shared = tmp_path / "shared"
    shared.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_text("original")
    (shared / "cloudrobo_uninstall.py").symlink_to(victim)
    # Would be imported by a script stored next to it
    (shared / "subprocess.py").write_text("raise SystemExit('hijacked')")
    monkeypatch.setattr(tempfile, "tempdir", str(shared))

    listing = SimpleNamespace(
        returncode=0, stdout="hw-cloudrobo-asset 1.0\nrequests 2.0\n", stderr=""
    )
    popen = []
    monkeypatch.setattr(self_cmd.subprocess, "run", lambda *a, **k: listing)
    monkeypatch.setattr(self_cmd.subprocess, "Popen", lambda argv, **k: popen.append(argv))
    result = CliRunner().invoke(self_cmd.uninstall, ["--yes"])
    monkeypatch.undo()

    assert result.exit_code == 0
    assert victim.read_text() == "original"
    assert sorted(os.listdir(shared)) == ["cloudrobo_uninstall.py", "subprocess.py"]

    # Run the wrapper for real, with a stub interpreter in place of pip
    (argv,) = popen
    assert argv[0] == sys.executable
    script = "import sys; sys.executable = 'echo'\n" + argv[-1].replace(
        "import subprocess, sys", "import subprocess", 1
    )
    done = subprocess.run(
        argv[:-1] + [script], cwd=shared, capture_output=True, text=True, timeout=30
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["-m", "pip", "uninstall", "-y", "hw-cloudrobo-asset"]
