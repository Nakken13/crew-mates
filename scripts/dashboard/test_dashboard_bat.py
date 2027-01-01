"""The launcher that projects receive (crew/dashboard.bat), when it finds no server."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
COPIES = ["crew/dashboard.bat", "template/crew/dashboard.bat"]


def test_both_copies_are_identical():
    first, second = ((REPO / copy).read_bytes() for copy in COPIES)
    assert first == second


@pytest.mark.skipif(sys.platform != "win32", reason="cmd.exe only")
@pytest.mark.parametrize("copy", COPIES)
@pytest.mark.parametrize("folder", ["normal", "a&md INJECTED&b", "x!y"])
def test_double_click_failure_runs_nothing_from_the_path(tmp_path, copy, folder):
    bat = tmp_path / folder / "crew" / "dashboard.bat"
    bat.parent.mkdir(parents=True)
    shutil.copyfile(REPO / copy, bat)
    env = {k: v for k, v in os.environ.items() if k.upper() != "CREW_DASHBOARD_DIR"}
    env["USERPROFILE"] = str(tmp_path)  # no installed plugin: the launch fails

    # The command line Explorer uses for a double-click.
    done = subprocess.run(f'cmd.exe /c ""{bat}" "', stdin=subprocess.DEVNULL, capture_output=True,
                          env=env, cwd=tmp_path, timeout=60)

    assert b"server.py not found" in done.stdout
    assert not (tmp_path / "INJECTED").exists()
    assert done.returncode == 1
