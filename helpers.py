"""QQPilot 可选辅助程序：读取聊天名称与上传文件。

辅助程序不是 MaiBot 依赖项。找不到、未启用、超时或执行失败时，调用方应
继续使用历史归类，或把文件放回 ChatCompletion 响应的 ``files`` 字段。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import asyncio
import json
import logging
import os
import shutil
import subprocess
import tempfile

_HELPER_NAMES: Dict[str, Dict[str, Tuple[str, ...]]] = {
    "get_chat_name": {
        "nt": (
            "get_chat_name2.exe",
            "get_chat_name.exe",
            "get_chat_name2.sh",
            "get_chat_name.sh",
            "get_chat_name2",
            "get_chat_name",
        ),
        "posix": (
            "get_chat_name.sh",
            "get_chat_name2.sh",
            "get_chat_name",
            "get_chat_name2",
            "get_chat_name2.exe",
            "get_chat_name.exe",
        ),
    },
    "upload_files": {
        "nt": (
            "UploadFiles.exe",
            "UploadFiles.sh",
            "upload_files.sh",
            "UploadFiles",
            "upload_files",
        ),
        "posix": (
            "UploadFiles.sh",
            "upload_files.sh",
            "UploadFiles",
            "upload_files",
            "UploadFiles.exe",
        ),
    },
}

_UPLOAD_BATCH_SIZE = 8
_UNUSABLE_CHAT_NAMES = (
    "不存在配置文件",
    "截图后读取指定位置的群聊名称",
)


def _is_windows() -> bool:
    return os.name == "nt"


def _roots(directory: Path) -> Tuple[Path, ...]:
    """按平台优先级返回辅助程序的常见位置。"""

    if _is_windows():
        return (directory / "data", directory, directory / "scripts")
    return (directory / "scripts", directory, directory / "data")


def find_helpers(directory: str | Path, kind: str) -> List[Path]:
    """返回 configured directory 下可用的辅助程序，按优先顺序排列。"""

    if kind not in _HELPER_NAMES:
        raise ValueError(f"未知辅助程序类型：{kind}")
    text = str(directory or "").strip()
    if not text:
        return []
    try:
        base = Path(text).expanduser().resolve()
    except OSError:
        return []
    if not base.is_dir():
        return []

    variant = "nt" if _is_windows() else "posix"
    found: List[Path] = []
    for root in _roots(base):
        for name in _HELPER_NAMES[kind][variant]:
            candidate = (root / name).resolve()
            try:
                exists = candidate.is_file()
            except OSError:
                continue
            if exists and candidate not in found:
                found.append(candidate)
    return found


def _is_script(path: Path) -> bool:
    return path.suffix.lower() in {".sh", ".bash"}


def _command_for(path: Path, args: Sequence[str]) -> Optional[List[str]]:
    if _is_script(path):
        bash = shutil.which("bash")
        return [bash, str(path), *args] if bash else None
    return [str(path), *args]


def _working_directory(path: Path) -> Path:
    # Linux-Next 的 scripts/ 包装器需要以仓库根目录为工作目录。
    if path.parent.name.lower() == "scripts":
        return path.parent.parent
    return path.parent


def _decode(data: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-16", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _read_text(path: Path) -> str:
    try:
        return _decode(path.read_bytes())
    except OSError:
        return ""


def _usable_chat_name(raw: str) -> str:
    """提取可用的聊天标题，过滤辅助程序的帮助/初始化提示。"""

    text = (raw or "").replace("\ufeff", "").strip()
    if not text:
        return ""
    for line in text.splitlines():
        candidate = " ".join(line.strip().strip("\"'“”").split())
        if not candidate:
            continue
        if any(marker in candidate for marker in _UNUSABLE_CHAT_NAMES):
            continue
        return candidate[:200]
    return ""


def _chat_name_from_json(stdout: str) -> str:
    text = (stdout or "").strip()
    start = text.find("{")
    while start != -1:
        try:
            payload, _ = json.JSONDecoder().raw_decode(text[start:])
        except (ValueError, TypeError):
            start = text.find("{", start + 1)
            continue
        if isinstance(payload, dict):
            name = payload.get("name")
            if isinstance(name, str):
                return _usable_chat_name(name)
        break
    return ""


class HelperRunner:
    """定位并调用 QQPilot 的可选辅助程序。"""

    def __init__(
        self,
        directory: str = "",
        *,
        use_get_chat_name: bool = True,
        use_upload_files: bool = True,
        timeout_sec: float = 90.0,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.directory = str(directory or "").strip()
        self.use_get_chat_name = bool(use_get_chat_name)
        self.use_upload_files = bool(use_upload_files)
        self.timeout_sec = max(float(timeout_sec), 1.0)
        self.logger = logger or logging.getLogger(__name__)
        self._chat_name_paths: List[Path] = []
        self._upload_files_paths: List[Path] = []
        self.refresh()

    def refresh(self) -> None:
        """重新扫描配置目录中的辅助程序。"""

        self._chat_name_paths = find_helpers(self.directory, "get_chat_name")
        self._upload_files_paths = find_helpers(self.directory, "upload_files")

    @property
    def get_chat_name_path(self) -> Optional[Path]:
        return self._chat_name_paths[0] if self._chat_name_paths else None

    @property
    def upload_files_path(self) -> Optional[Path]:
        return self._upload_files_paths[0] if self._upload_files_paths else None

    @property
    def has_get_chat_name(self) -> bool:
        return bool(self.use_get_chat_name and self._chat_name_paths)

    @property
    def has_upload_files(self) -> bool:
        return bool(self.use_upload_files and self._upload_files_paths)

    def describe(self) -> Dict[str, Any]:
        """返回可用于 /health 的非敏感辅助程序状态。"""

        return {
            "directory": self.directory,
            "enabled": {
                "get_chat_name": self.use_get_chat_name,
                "upload_files": self.use_upload_files,
            },
            "get_chat_name": {
                "available": bool(self._chat_name_paths),
                "paths": [str(path) for path in self._chat_name_paths],
            },
            "upload_files": {
                "available": bool(self._upload_files_paths),
                "path": str(self.upload_files_path or ""),
                "paths": [str(path) for path in self._upload_files_paths],
            },
        }

    def _run_with_options(
        self,
        path: Path,
        args: Sequence[str],
        options: Dict[str, Any],
    ) -> Optional[Tuple[int, str, str]]:
        argv = _command_for(path, args)
        if argv is None:
            self.logger.warning("无法运行辅助脚本 %s：PATH 中没有 bash", path)
            return None
        kwargs: Dict[str, Any] = {
            "cwd": str(_working_directory(path)),
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "check": False,
            "timeout": self.timeout_sec,
            **options,
        }
        if _is_windows():
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            result = subprocess.run(argv, **kwargs)
        except subprocess.TimeoutExpired:
            self.logger.warning("辅助程序超时（%.0f 秒）：%s", self.timeout_sec, path)
            return None
        except OSError as exc:
            self.logger.warning("无法启动辅助程序 %s：%s", path, exc)
            return None
        return (
            int(result.returncode),
            _decode(result.stdout or b""),
            _decode(result.stderr or b""),
        )

    def _run(self, path: Path, args: Sequence[str]) -> Optional[Tuple[int, str, str]]:
        return self._run_with_options(path, args, {})

    def _get_chat_name_from_script(self, path: Path) -> str:
        result = self._run(path, ["--json"])
        if result is None:
            return ""
        code, stdout, stderr = result
        if code != 0:
            self.logger.warning(
                "get_chat_name 失败（退出码 %s）：%s",
                code,
                (stderr or stdout).strip()[:500],
            )
            return ""
        return _chat_name_from_json(stdout) or _usable_chat_name(stdout)

    def _get_chat_name_from_executable(self, path: Path) -> str:
        if path.stem.lower().startswith("get_chat_name2"):
            result = self._run(path, [])
            if result is None:
                return ""
            code, stdout, stderr = result
            name = _usable_chat_name(stdout)
            if name:
                return name
            self.logger.warning(
                "get_chat_name2 未返回聊天名称（退出码 %s）：%s",
                code,
                (stderr or stdout).strip()[:500],
            )
            return ""

        with tempfile.TemporaryDirectory(prefix="qqpilot-chat-name-") as temp_dir:
            temp_path = Path(temp_dir) / "chat-name.txt"
            attempts = (
                ["-l", "zh-Hans-CN", "-o", str(temp_path)],
                ["-o", str(temp_path)],
                [],
            )
            for args in attempts:
                temp_path.unlink(missing_ok=True)
                result = self._run(path, args)
                if result is None:
                    return ""
                code, stdout, stderr = result
                # get_chat_name2 常被改名为 get_chat_name.exe；它把结果写到
                # stdout，不认识 -o 参数，因此每轮都同时检查文件和 stdout。
                name = _usable_chat_name(_read_text(temp_path)) or _usable_chat_name(stdout)
                if name:
                    return name
                if args and code != 0:
                    self.logger.debug(
                        "get_chat_name 尝试参数 %s 失败（退出码 %s）：%s",
                        args,
                        code,
                        (stderr or stdout).strip()[:300],
                    )
        return ""

    def get_chat_name(self) -> Optional[str]:
        """调用 OCR 辅助程序，失败时返回 ``None`` 让调用方回退到历史归类。"""

        if not self.use_get_chat_name:
            return None
        for path in self._chat_name_paths:
            try:
                name = (
                    self._get_chat_name_from_script(path)
                    if _is_script(path)
                    else self._get_chat_name_from_executable(path)
                )
            except Exception:
                self.logger.exception("调用 get_chat_name 时发生异常：%s", path)
                continue
            if name:
                return name
        if not self._chat_name_paths:
            self.logger.debug("未找到 get_chat_name 辅助程序，使用历史消息归类")
        else:
            self.logger.warning("get_chat_name 未返回可用聊天名称，回退到历史消息归类")
        return None

    async def upload_files(self, files: Sequence[str | Path]) -> Tuple[bool, str]:
        """用 UploadFiles 把文件发送到当前 QQ 聊天。

        返回值中的 ``False`` 表示调用方应把文件保留在 ChatCompletion 响应里。
        多个文件按批调用，避免一次向 QQ 文件选择框填入过多路径。
        """

        if not self.use_upload_files:
            return False, "UploadFiles 未启用"
        path = self.upload_files_path
        if path is None:
            return False, "未找到 UploadFiles 辅助程序"

        resolved: List[str] = []
        for item in files:
            candidate = Path(item).expanduser()
            try:
                if candidate.is_file():
                    resolved.append(str(candidate.resolve()))
            except OSError:
                continue
        if not resolved:
            return False, "没有可上传的本地文件"

        details: List[str] = []
        for start in range(0, len(resolved), _UPLOAD_BATCH_SIZE):
            batch = resolved[start : start + _UPLOAD_BATCH_SIZE]
            result = await asyncio.to_thread(self._run, path, batch)
            if result is None:
                return False, "UploadFiles 未能启动或超时"
            code, stdout, stderr = result
            detail = (stdout or stderr).strip()[:500]
            if code != 0:
                return False, detail or f"UploadFiles 退出码 {code}"
            if detail:
                details.append(detail)
        return True, "\n".join(details)[:500]
