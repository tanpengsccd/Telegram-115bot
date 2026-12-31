# -*- coding: utf-8 -*-
"""全项目唯一版本与构建元信息真源（零外网、带内存缓存、容错不抛异常）。"""

from functools import lru_cache
import os
from pathlib import Path
import re
from typing import Dict, Optional, Tuple

# 独立增强版语义版本（与上游 v3.5.3 明确区隔，避免版本号混淆）
APP_VERSION = "v4.0.0"
BOT_VERSION = APP_VERSION
UPSTREAM_BASE_VERSION = "v3.5.3"

_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_REPO_ROOT = Path(__file__).resolve().parent.parent


def get_version() -> str:
    """返回当前应用语义版本号。"""
    return APP_VERSION


def _normalize_branch_channel(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    for prefix in ("refs/heads/", "refs/remotes/origin/", "origin/"):
        if text.startswith(prefix):
            text = text[len(prefix):]
    text = text.strip()
    if not text:
        return ""
    if text.lower() in ("main", "master"):
        return "stable"
    return text


def _normalize_commit(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if _HEX_SHA_RE.match(text) and len(text) >= 16:
        return text[:7].lower()
    return text


def _resolve_git_dirs(repo_root: Path) -> Tuple[Optional[Path], Optional[Path]]:
    """支持标准 .git 目录与 worktree/submodule 的 .git 指针文件，零子进程、纯文件读取。"""
    dot_git = repo_root / ".git"
    try:
        if dot_git.is_dir():
            git_dir = dot_git
        elif dot_git.is_file():
            content = dot_git.read_text(encoding="utf-8", errors="ignore").strip()
            if not content.lower().startswith("gitdir:"):
                return None, None
            raw_dir = content.split(":", 1)[1].strip()
            if not raw_dir:
                return None, None
            git_dir = Path(raw_dir)
            if not git_dir.is_absolute():
                git_dir = (repo_root / git_dir).resolve()
        else:
            return None, None

        commondir = git_dir
        commondir_file = git_dir / "commondir"
        if commondir_file.is_file():
            rel_common = commondir_file.read_text(encoding="utf-8", errors="ignore").strip()
            if rel_common:
                cand = Path(rel_common)
                commondir = cand if cand.is_absolute() else (git_dir / cand).resolve()
        return git_dir, commondir
    except Exception:
        return None, None


def _lookup_git_ref_sha(git_dir: Path, commondir: Path, ref_name: str) -> str:
    rel_ref = Path(*[p for p in ref_name.split("/") if p and p not in (".", "..")])
    if not rel_ref.parts:
        return ""
    for base in (git_dir, commondir):
        ref_file = base / rel_ref
        try:
            if ref_file.is_file():
                sha = ref_file.read_text(encoding="utf-8", errors="ignore").strip()
                if _HEX_SHA_RE.match(sha):
                    return sha[:7].lower()
        except Exception:
            continue

    packed = commondir / "packed-refs"
    try:
        if packed.is_file():
            for line in packed.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if not line or line.startswith(("#", "^")):
                    continue
                parts = line.split(None, 1)
                if len(parts) == 2 and parts[1].strip() == ref_name and _HEX_SHA_RE.match(parts[0]):
                    return parts[0][:7].lower()
    except Exception:
        pass
    return ""


@lru_cache(maxsize=1)
def _read_git_head_info() -> Tuple[str, str]:
    """只读解析本地 .git/HEAD 获取 `(channel, short_commit)`，任何异常均安全降级。"""
    try:
        git_dir, commondir = _resolve_git_dirs(_REPO_ROOT)
        if git_dir is None or commondir is None:
            return "", ""
        head_file = git_dir / "HEAD"
        if not head_file.is_file():
            return "", ""
        head_text = head_file.read_text(encoding="utf-8", errors="ignore").strip()
        if not head_text:
            return "", ""
        if head_text.startswith("ref:"):
            ref_name = head_text[4:].strip()
            channel = _normalize_branch_channel(ref_name)
            commit = _lookup_git_ref_sha(git_dir, commondir, ref_name)
            return channel, commit
        if _HEX_SHA_RE.match(head_text):
            return "", head_text[:7].lower()
    except Exception:
        pass
    return "", ""


@lru_cache(maxsize=16)
def _build_meta_cached(
    env_channel: str,
    env_branch: str,
    env_commit: str,
    env_sha: str,
) -> Tuple[str, str, str, str]:
    git_channel, git_commit = _read_git_head_info()

    channel = (
        env_channel.strip()
        or _normalize_branch_channel(env_branch)
        or git_channel
        or "stable"
    )
    commit = (
        _normalize_commit(env_commit)
        or _normalize_commit(env_sha)
        or git_commit
        or "unknown"
    )
    return APP_VERSION, UPSTREAM_BASE_VERSION, channel, commit


def clear_build_meta_cache() -> None:
    """清空构建元信息内存缓存（供测试或热重载后调用）。"""
    _read_git_head_info.cache_clear()
    _build_meta_cached.cache_clear()


def get_build_meta(*, refresh: bool = False) -> Dict[str, str]:
    """
    返回统一构建元信息字典：
    - version: 当前增强版语义版本（APP_VERSION）
    - upstream_base_version: 对齐的上游基线版本（UPSTREAM_BASE_VERSION）
    - build_channel: 优先 APP_BUILD_CHANNEL / GIT_BRANCH，其次 .git/HEAD，回退 "stable"
    - git_commit: 优先 APP_GIT_COMMIT / GIT_SHA，其次 .git 短哈希，回退 "unknown"
    """
    if refresh:
        clear_build_meta_cache()
    try:
        version, upstream_base, channel, commit = _build_meta_cached(
            os.getenv("APP_BUILD_CHANNEL", ""),
            os.getenv("GIT_BRANCH", ""),
            os.getenv("APP_GIT_COMMIT", ""),
            os.getenv("GIT_SHA", ""),
        )
        return {
            "version": version,
            "upstream_base_version": upstream_base,
            "build_channel": channel,
            "git_commit": commit,
        }
    except Exception:
        return {
            "version": APP_VERSION,
            "upstream_base_version": UPSTREAM_BASE_VERSION,
            "build_channel": "stable",
            "git_commit": "unknown",
        }
