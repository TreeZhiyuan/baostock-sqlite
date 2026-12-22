"""win_runner 子进程必须以 UTF-8 输出，否则日志里的中文 error_msg 全是乱码。

根因：子进程 stdout 是管道，Python 默认按 locale(cp936) 写出；win_runner 按
utf-8 读入 → 中文被 errors="replace" 打成 U+FFFD。实测复现：
    child=cp936   -> '����� 췢���Ժ����ԡ�'
    child=utf-8   -> '网络异常，请稍后再试。'
"""

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def win_runner():
    spec = importlib.util.spec_from_file_location(
        "win_runner_under_test", ROOT / "scripts" / "win_runner.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_child_env_forces_utf8_io(win_runner, monkeypatch, tmp_path):
    captured = {}

    class _FakeProc:
        returncode = 0
        stdout = iter([])

        def wait(self):
            return 0

    def fake_popen(cmd, **kwargs):
        captured.update(kwargs)
        return _FakeProc()

    monkeypatch.setattr(win_runner.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(win_runner, "LOG_DIR", tmp_path)

    win_runner.run_script(sys.executable, "init_db.py")

    assert captured["encoding"] == "utf-8"
    assert captured["env"]["PYTHONIOENCODING"] == "utf-8"


def test_utf8_child_output_decodes_cleanly():
    """端到端：cp936 子进程输出会被打成乱码，utf-8 子进程不会。"""
    code = 'print("网络异常，请稍后再试。")'
    base = {k: v for k, v in __import__("os").environ.items()
            if k not in ("PYTHONIOENCODING", "PYTHONUTF8")}

    def run(encoding):
        p = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", env={**base, "PYTHONIOENCODING": encoding},
        )
        return p.stdout

    assert "网络异常，请稍后再试。" in run("utf-8")
    assert "网络异常，请稍后再试。" not in run("cp936")
