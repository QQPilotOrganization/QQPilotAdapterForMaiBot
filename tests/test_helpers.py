"""QQPilot 可选辅助程序的发现与调用测试。"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any, List

import asyncio

from QQPilotAdapter import helpers
from QQPilotAdapter.helpers import (
    HelperRunner,
    _chat_name_from_json,
    _usable_chat_name,
    find_helpers,
)


def test_helper_discovery_prefers_platform_location(tmp_path: Path, monkeypatch: Any) -> None:
    data_dir = tmp_path / "data"
    scripts_dir = tmp_path / "scripts"
    data_dir.mkdir()
    scripts_dir.mkdir()
    (data_dir / "get_chat_name2.exe").write_bytes(b"")
    (data_dir / "UploadFiles.exe").write_bytes(b"")
    (scripts_dir / "get_chat_name.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (scripts_dir / "UploadFiles.sh").write_text("#!/bin/sh\n", encoding="utf-8")

    monkeypatch.setattr(helpers, "_is_windows", lambda: True)
    assert find_helpers(tmp_path, "get_chat_name")[0] == (data_dir / "get_chat_name2.exe").resolve()
    assert find_helpers(tmp_path, "upload_files")[0] == (data_dir / "UploadFiles.exe").resolve()

    monkeypatch.setattr(helpers, "_is_windows", lambda: False)
    assert find_helpers(tmp_path, "get_chat_name")[0] == (scripts_dir / "get_chat_name.sh").resolve()
    assert find_helpers(tmp_path, "upload_files")[0] == (scripts_dir / "UploadFiles.sh").resolve()


def test_chat_name_normalization_and_json_output() -> None:
    assert _usable_chat_name('  "测试群"  \n') == "测试群"
    assert _usable_chat_name("不存在配置文件，自动生成。\n测试群") == "测试群"
    assert _usable_chat_name("不存在配置文件，自动生成。") == ""
    assert _chat_name_from_json('debug\n{"name": "测试群 (8)"}') == "测试群 (8)"


def test_get_chat_name2_reads_stdout(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr(helpers, "_is_windows", lambda: True)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    executable = data_dir / "get_chat_name2.exe"
    executable.write_bytes(b"")
    runner = HelperRunner(tmp_path)
    seen: dict[str, Any] = {}

    def fake_run(argv: List[str], **kwargs: Any) -> SimpleNamespace:
        seen["argv"] = argv
        seen["cwd"] = kwargs["cwd"]
        return SimpleNamespace(returncode=0, stdout="测试群 (12)\n".encode("utf-8"), stderr=b"")

    monkeypatch.setattr(helpers.subprocess, "run", fake_run)
    assert runner.get_chat_name() == "测试群 (12)"
    assert seen["argv"] == [str(executable.resolve())]
    assert Path(seen["cwd"]) == data_dir.resolve()


def test_get_chat_name_v1_uses_output_file(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr(helpers, "_is_windows", lambda: True)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    executable = data_dir / "get_chat_name.exe"
    executable.write_bytes(b"")
    runner = HelperRunner(tmp_path)

    def fake_run(argv: List[str], **kwargs: Any) -> SimpleNamespace:
        del kwargs
        assert argv[0] == str(executable.resolve())
        output_index = argv.index("-o") + 1
        Path(argv[output_index]).write_text("OCR 群名\n", encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(helpers.subprocess, "run", fake_run)
    assert runner.get_chat_name() == "OCR 群名"


def test_get_chat_name_linux_script_json(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr(helpers, "_is_windows", lambda: False)
    monkeypatch.setattr(helpers.shutil, "which", lambda name: "/bin/bash" if name == "bash" else None)
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    script = scripts_dir / "get_chat_name.sh"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    runner = HelperRunner(tmp_path)
    seen: dict[str, Any] = {}

    def fake_run(argv: List[str], **kwargs: Any) -> SimpleNamespace:
        seen["argv"] = argv
        seen["cwd"] = kwargs["cwd"]
        return SimpleNamespace(returncode=0, stdout='{"name": "Linux 群 (20)"}'.encode("utf-8"), stderr=b"")

    monkeypatch.setattr(helpers.subprocess, "run", fake_run)
    assert runner.get_chat_name() == "Linux 群 (20)"
    assert seen["argv"] == ["/bin/bash", str(script.resolve()), "--json"]
    assert Path(seen["cwd"]) == tmp_path.resolve()


def test_upload_files_invokes_helper_with_batch(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr(helpers, "_is_windows", lambda: True)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    executable = data_dir / "UploadFiles.exe"
    executable.write_bytes(b"")
    upload = tmp_path / "报告.txt"
    upload.write_text("内容", encoding="utf-8")
    runner = HelperRunner(tmp_path)
    seen: dict[str, Any] = {}

    def fake_run(argv: List[str], **kwargs: Any) -> SimpleNamespace:
        seen["argv"] = argv
        seen["cwd"] = kwargs["cwd"]
        return SimpleNamespace(returncode=0, stdout="ok\n".encode("utf-8"), stderr=b"")

    monkeypatch.setattr(helpers.subprocess, "run", fake_run)
    ok, detail = asyncio.run(runner.upload_files([upload]))

    assert ok is True
    assert detail == "ok"
    assert seen["argv"] == [str(executable.resolve()), str(upload.resolve())]
    assert Path(seen["cwd"]) == data_dir.resolve()


def test_upload_files_without_existing_file_fails(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr(helpers, "_is_windows", lambda: True)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "UploadFiles.exe").write_bytes(b"")
    runner = HelperRunner(tmp_path)

    ok, detail = asyncio.run(runner.upload_files([tmp_path / "missing.txt"]))

    assert ok is False
    assert "没有可上传" in detail
