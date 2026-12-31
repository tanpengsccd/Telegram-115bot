# -*- coding: utf-8 -*-
"""STRM 本地路径安全截断与原子写入工具（移植自上游 v3.5.3 并加固路径穿越校验）。"""

import hashlib
import os
from pathlib import Path
import uuid

# Linux/macOS 常见单级路径名上限为 255 UTF-8 字节，预留 15 字节安全余量
MAX_PATH_COMPONENT_BYTES = 240


def truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    """按 UTF-8 完整字符边界安全截断文本，严禁截断多字节字符，并剥离尾部空格与点号。"""
    if max_bytes <= 0 or not text:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    truncated = encoded[:max_bytes].decode("utf-8", errors="ignore")
    return truncated.rstrip(" .")


def safe_path_component(
    name: str,
    *,
    suffix: str = "",
    max_bytes: int = MAX_PATH_COMPONENT_BYTES,
) -> str:
    """
    保证单个路径分量（含可选后缀，如 `.strm`）不超过 `max_bytes` UTF-8 字节：
    - 拒绝包含路径分隔符、NUL 或为 `.` / `..` 的非法分量；
    - 未超长时原样返回 `f"{name}{suffix}"`，100% 兼容既有短文件名；
    - 超长时使用原始全名的 8 位 SHA-1 哈希（`_<sha1[:8]><suffix>`）防止截断后冲突。
    """
    if not isinstance(name, str) or not name:
        raise ValueError(f"非法的空路径分量: {name!r}")
    if "/" in name or "\\" in name or "\x00" in name or name in (".", ".."):
        raise ValueError(f"路径分量包含非法字符或穿越段: {name!r}")
    if not isinstance(suffix, str) or "/" in suffix or "\\" in suffix or "\x00" in suffix:
        raise ValueError(f"路径后缀包含非法字符: {suffix!r}")

    candidate = f"{name}{suffix}"
    if len(candidate.encode("utf-8")) <= max_bytes:
        return candidate

    digest = hashlib.sha1(candidate.encode("utf-8")).hexdigest()[:8]
    tail = f"_{digest}{suffix}"
    tail_bytes = len(tail.encode("utf-8"))
    allowed_prefix_bytes = max(0, max_bytes - tail_bytes)
    prefix = truncate_utf8_bytes(name, allowed_prefix_bytes) if allowed_prefix_bytes > 0 else ""
    if prefix and prefix not in (".", ".."):
        return f"{prefix}{tail}"

    fallback = f"{digest}{suffix}"
    if len(fallback.encode("utf-8")) <= max_bytes:
        return fallback
    clipped = truncate_utf8_bytes(fallback, max_bytes)
    if not clipped or clipped in (".", ".."):
        raise ValueError(f"路径分量在 max_bytes={max_bytes} 限制下无法生成安全名称")
    return clipped


def safe_relative_path(
    relative_path: Path,
    *,
    max_bytes: int = MAX_PATH_COMPONENT_BYTES,
) -> Path:
    """对相对路径的每一级目录分量应用 `safe_path_component`，同时严禁绝对路径与 `..` 穿越段。"""
    path_obj = Path(relative_path)
    if path_obj.is_absolute() or ".." in path_obj.parts:
        raise ValueError(f"拒绝绝对路径或路径穿越段: {relative_path!r}")
    parts = [
        safe_path_component(part, max_bytes=max_bytes)
        for part in path_obj.parts
        if part not in ("", ".")
    ]
    return Path(*parts) if parts else Path()


def write_strm_atomically(target_path: Path, content: str) -> None:
    """使用短固定长度同目录临时文件 + fsync + os.replace 原子写入 `.strm` 文件。"""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = target_path.with_name(f".tmp.{uuid.uuid4().hex[:12]}.strm")
    try:
        with open(temporary_path, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary_path, target_path)
    finally:
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError:
            pass
