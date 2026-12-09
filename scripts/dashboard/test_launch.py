import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import launch  # noqa: E402


def test_parse_url_finds_first_line():
    assert launch.parse_url("Crew Dashboard: http://127.0.0.1:8943\n") == "http://127.0.0.1:8943"


def test_parse_url_none_when_absent():
    assert launch.parse_url("Traceback...\n") is None


def test_venv_python_windows_layout(tmp_path):
    (tmp_path / "Scripts").mkdir()
    (tmp_path / "Scripts" / "python.exe").write_text("")
    assert launch.venv_python(tmp_path) == tmp_path / "Scripts" / "python.exe"


def test_venv_python_posix_layout(tmp_path):
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "python").write_text("")
    assert launch.venv_python(tmp_path) == tmp_path / "bin" / "python"


def test_default_venv_uses_plugin_root(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(tmp_path))
    assert launch.default_venv() == tmp_path / ".dashboard-venv"
