"""验证桌面 sidecar 打包脚本的解释器选择与无关重依赖排除。"""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys


def _load_build_runtime():
    script_path = (
        Path(__file__).resolve().parents[1] / "desktop" / "scripts" / "build_runtime.py"
    )
    spec = importlib.util.spec_from_file_location("desktop_build_runtime", script_path)
    module = importlib.util.module_from_spec(spec)
    assert spec is not None and spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_find_python_prefers_env_then_project_venv(tmp_path, monkeypatch):
    mod = _load_build_runtime()
    fake_root = tmp_path / "repo"
    venv_python = fake_root / ".venv" / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_text("", encoding="utf-8")
    monkeypatch.setattr(mod, "PROJECT_ROOT", fake_root)

    monkeypatch.delenv("AUTOMATION_AGENT_PYTHON", raising=False)
    assert mod.find_python() == venv_python.absolute()

    custom_python = tmp_path / "custom-python"
    custom_python.write_text("", encoding="utf-8")
    monkeypatch.setenv("AUTOMATION_AGENT_PYTHON", str(custom_python))
    assert mod.find_python() == custom_python.absolute()

    monkeypatch.delenv("AUTOMATION_AGENT_PYTHON", raising=False)
    venv_python.unlink()
    assert mod.find_python() == Path(sys.executable).absolute()


def test_build_pyinstaller_args_keeps_runtime_assets_and_excludes_heavy_deps():
    mod = _load_build_runtime()
    args = mod.build_pyinstaller_args(Path("/tmp/python"))

    assert "--onefile" in args
    assert any("agent/skills" in item for item in args)
    assert "rfc3987_syntax" in args
    assert "langchain_deepseek" in args
    assert "langchain_openai" in args

    excluded = {
        args[idx + 1]
        for idx, token in enumerate(args)
        if token == "--exclude-module" and idx + 1 < len(args)
    }
    for name in ("torch", "cv2", "transformers", "scipy", "numpy", "pandas", "pytest"):
        assert name in excluded
