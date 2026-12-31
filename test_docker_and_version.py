# -*- coding: utf-8 -*-
"""Automated gates for Docker BuildKit .dockerignore, Compose/Dockerfile self-containment,
single-source version metadata (`app/version.py`), and STRM overlong path hardening."""

import importlib.util
import inspect
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
from unittest.mock import patch

import pytest
import yaml

ROOT_DIR = Path(__file__).resolve().parent
APP_DIR = ROOT_DIR / "app"
for _p in (str(ROOT_DIR), str(APP_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import init
from app import version as app_version
from app.core import tg_bot_manager
from app.handlers import download_helpers, menu_state, sync_handler
from app.utils import strm_path


class _QuietLogger:
    def debug(self, *args, **kwargs):
        pass

    def info(self, *args, **kwargs):
        pass

    def warn(self, *args, **kwargs):
        pass

    def warning(self, *args, **kwargs):
        pass

    def error(self, *args, **kwargs):
        pass


# =====================================================================
# BuildKit .dockerignore parser & Dockerfile COPY source extractor
# =====================================================================

def _dockerignore_pattern_to_regex(pattern: str) -> re.Pattern:
    """Compile a BuildKit/moby .dockerignore pattern (supporting **, *, ?, [...]) to regex."""
    norm = pattern.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.strip("/")
    if not norm:
        return re.compile(r"$^")

    parts = norm.split("/")
    regex_parts = []
    i = 0
    while i < len(parts):
        seg = parts[i]
        if seg == "**":
            if i == len(parts) - 1:
                regex_parts.append(r"(?:.*)?")
            else:
                regex_parts.append(r"(?:.+/)?")
            i += 1
            continue

        seg_re = []
        j = 0
        while j < len(seg):
            ch = seg[j]
            if ch == "*":
                seg_re.append(r"[^/]*")
            elif ch == "?":
                seg_re.append(r"[^/]")
            elif ch == "[":
                end = seg.find("]", j + 1)
                if end != -1:
                    cls_body = seg[j + 1 : end]
                    if cls_body.startswith("!"):
                        cls_body = "^" + cls_body[1:]
                    seg_re.append(f"[{cls_body}]")
                    j = end
                else:
                    seg_re.append(re.escape(ch))
            else:
                seg_re.append(re.escape(ch))
            j += 1
        token = "".join(seg_re)
        if i < len(parts) - 1:
            if parts[i + 1] == "**":
                regex_parts.append(token + r"(?:/.*)?")
                i += 2
                continue
            regex_parts.append(token + r"/")
        else:
            regex_parts.append(token)
        i += 1

    # In BuildKit .dockerignore, matching a path also matches all descendants under that path
    full_expr = r"^" + "".join(regex_parts) + r"(?:/.*)?$"
    return re.compile(full_expr)


def _load_dockerignore_rules(dockerignore_path: Path):
    rules = []
    for raw_line in dockerignore_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        negated = line.startswith("!")
        pat = line[1:].strip() if negated else line
        if not pat:
            continue
        rules.append((negated, pat, _dockerignore_pattern_to_regex(pat)))
    return rules


def _is_ignored_by_dockerignore(rel_path: str, rules) -> bool:
    """Evaluate BuildKit .dockerignore inclusion/exclusion for a repository-relative path."""
    norm = rel_path.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.strip("/")
    if not norm:
        return False

    ignored = False
    for negated, _pat, regex in rules:
        if regex.match(norm):
            ignored = not negated
    return ignored


def _parse_dockerfile_copy_sources(dockerfile_path: Path):
    """Extract all build-context COPY/ADD source paths (excluding --from=... stage copies)."""
    raw_lines = dockerfile_path.read_text(encoding="utf-8").splitlines()
    logical_lines = []
    buf = ""
    for line in raw_lines:
        stripped = line.strip()
        if not buf and (not stripped or stripped.startswith("#")):
            continue
        if stripped.endswith("\\"):
            buf += stripped[:-1] + " "
        else:
            buf += stripped
            logical_lines.append(buf.strip())
            buf = ""
    if buf.strip():
        logical_lines.append(buf.strip())

    sources = []
    for stmt in logical_lines:
        upper = stmt.upper()
        if not (upper.startswith("COPY ") or upper.startswith("ADD ")):
            continue
        tokens = shlex.split(stmt)
        args = []
        from_stage = False
        for tok in tokens[1:]:
            if tok.startswith("--from="):
                from_stage = True
            elif tok.startswith("--"):
                continue
            else:
                args.append(tok)
        if from_stage or len(args) < 2:
            continue
        for src in args[:-1]:
            norm = src.replace("\\", "/")
            while norm.startswith("./"):
                norm = norm[2:]
            sources.append(norm.rstrip("/"))
    return sources


# =====================================================================
# 1. BuildKit .dockerignore & Dockerfile / Compose / build.sh Gates
# =====================================================================

def test_dockerignore_allows_all_dockerfile_copy_sources_and_blocks_secrets():
    dockerignore_path = ROOT_DIR / ".dockerignore"
    dockerfile_path = ROOT_DIR / "Dockerfile"
    dockerfile_base_path = ROOT_DIR / "Dockerfile.base"

    assert dockerignore_path.is_file()
    rules = _load_dockerignore_rules(dockerignore_path)

    # Every COPY source in Dockerfile & Dockerfile.base MUST resolve to real files and NOT be ignored
    for df_path in (dockerfile_path, dockerfile_base_path):
        copy_sources = _parse_dockerfile_copy_sources(df_path)
        assert copy_sources, f"No context COPY instructions parsed from {df_path.name}"
        for src in copy_sources:
            if any(ch in src for ch in "*?["):
                matched = sorted(ROOT_DIR.glob(src))
                assert matched, f"{df_path.name} COPY glob '{src}' matched no files in repo"
                for m in matched:
                    rel = m.relative_to(ROOT_DIR).as_posix()
                    assert not _is_ignored_by_dockerignore(rel, rules), (
                        f"{df_path.name} COPY source '{rel}' is wrongly excluded by .dockerignore"
                    )
            else:
                target = ROOT_DIR / src
                assert target.exists(), f"{df_path.name} COPY source '{src}' does not exist"
                assert not _is_ignored_by_dockerignore(src, rules), (
                    f"{df_path.name} COPY source '{src}' is wrongly excluded by .dockerignore"
                )

    # Explicitly verify critical build inputs across backend and dual themes are allowed
    required_allowed = [
        "requirements.txt",
        "app/115bot.py",
        "app/version.py",
        "app/init.py",
        "app/config.yaml.example",
        "app/web/app.py",
        "app/utils/strm_path.py",
        "web-themes/package.json",
        "web-themes/package-lock.json",
        "web-themes/obsidian-prism/vite.config.ts",
        "web-themes/emerald-command/vite.config.ts",
        "web-themes/shared/api/client.ts",
    ]
    for rel in required_allowed:
        assert (ROOT_DIR / rel).exists(), f"Expected build input missing on disk: {rel}"
        assert not _is_ignored_by_dockerignore(rel, rules), f"Critical build file wrongly ignored: {rel}"

    # Verify all sensitive runtime files, local DBs, sessions, caches & prebuilt outputs are blocked
    required_blocked = [
        "config/config.yaml",
        "config/db.db",
        "config/p115_cookie.txt",
        "config/.web_initial_password",
        "tmp/115bot.log",
        "tmp/scratch.txt",
        "data.db",
        "app/local.db-wal",
        "app/local.db-shm",
        "app/local.db-journal",
        "tg.session",
        "tg.session-journal",
        ".env",
        ".env.local",
        ".env.production",
        "privkey.pem",
        "secret.key",
        "web-themes/node_modules/react/index.js",
        "web-themes/obsidian-prism/node_modules/vite/index.js",
        "web-themes/.vite/deps.json",
        "app/web/themes/obsidian-prism/index.html",
        ".git/HEAD",
        ".venv/bin/python",
        "app/__pycache__/115bot.cpython-313.pyc",
        "test_docker_and_version.py",
        "docs/DEPLOY.md",
    ]
    for rel in required_blocked:
        assert _is_ignored_by_dockerignore(rel, rules), f"Sensitive/runtime path MUST be blocked by .dockerignore: {rel}"


def test_docker_compose_and_dockerfile_self_contained_config():
    compose_path = ROOT_DIR / "docker-compose.yaml"
    compose_raw = compose_path.read_text(encoding="utf-8")
    assert "qiqiandfei/115-bot" not in compose_raw
    assert not compose_raw.lstrip().startswith("version:")

    compose = yaml.safe_load(compose_raw)
    assert isinstance(compose, dict) and isinstance(compose.get("services"), dict)
    assert "telegram-115bot" in compose["services"]
    svc = compose["services"]["telegram-115bot"]

    assert svc.get("build"), "docker-compose.yaml must build the local enhanced edition via `build`"
    assert svc.get("image") == "telegram-115bot:local"

    ports = [str(p) for p in (svc.get("ports") or [])]
    assert any("8115:8115" in p for p in ports), f"Expected 8115:8115 port mapping, got {ports}"

    volumes = [str(v) for v in (svc.get("volumes") or [])]
    assert any(v.endswith(":/config") for v in volumes), f"Expected /config volume mount, got {volumes}"
    assert any(v.endswith(":/tmp") for v in volumes), f"Expected /tmp volume mount, got {volumes}"
    assert "./config:/config" in volumes
    assert "./tmp:/tmp" in volumes

    env = svc.get("environment") or {}
    if isinstance(env, list):
        env_map = dict(item.split("=", 1) for item in env if "=" in item)
    else:
        env_map = {str(k): str(v) for k, v in env.items()}
    assert env_map.get("TZ") == "Asia/Shanghai"
    assert env_map.get("DATA_DIR") == "/config"
    assert env_map.get("TEMP_DIR") == "/tmp"
    assert env_map.get("WEB_PORT") == "8115"

    # Self-contained multi-stage Dockerfile validation
    dockerfile_raw = (ROOT_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM node:22-alpine AS themes-builder" in dockerfile_raw
    assert "FROM python:3.13-slim" in dockerfile_raw
    assert "ARG INSTALL_PLAYWRIGHT=false" in dockerfile_raw
    assert "ARG APP_BUILD_CHANNEL=stable" in dockerfile_raw
    assert "ARG APP_GIT_COMMIT=unknown" in dockerfile_raw
    assert "ARG BASE_IMAGE=115bot:base" not in dockerfile_raw
    assert "COPY requirements.txt /srv/app/requirements.txt" in dockerfile_raw
    assert "7zip" in dockerfile_raw and "unar" in dockerfile_raw
    assert "HEALTHCHECK" in dockerfile_raw and "http://127.0.0.1:8115/api/v1/health" in dockerfile_raw

    # build.sh syntax check (pure static `bash -n`, never executes docker build)
    build_sh = ROOT_DIR / "build.sh"
    assert build_sh.is_file()
    res = subprocess.run(["bash", "-n", str(build_sh)], capture_output=True, text=True, check=False)
    assert res.returncode == 0, f"build.sh syntax error: {res.stderr}"
    build_sh_raw = build_sh.read_text(encoding="utf-8")
    assert "INSTALL_PLAYWRIGHT" in build_sh_raw
    assert "APP_BUILD_CHANNEL" in build_sh_raw
    assert "APP_GIT_COMMIT" in build_sh_raw


# =====================================================================
# 2. Single-Source Version Truth (`app/version.py`)
# =====================================================================

def test_single_source_version_consistency_and_zero_legacy_hardcodes():
    assert app_version.APP_VERSION == "v4.0.0"
    assert app_version.BOT_VERSION == app_version.APP_VERSION
    assert app_version.UPSTREAM_BASE_VERSION == "v3.5.3"
    assert app_version.get_version() == app_version.APP_VERSION

    # 1. All core entrypoints share the exact same version constant
    spec = importlib.util.spec_from_file_location("bot_entry_version_check", str(APP_DIR / "115bot.py"))
    bot_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bot_mod)

    assert bot_mod.get_version() == app_version.APP_VERSION
    assert bot_mod.get_version(md_format=True).replace("\\", "") == app_version.APP_VERSION
    assert menu_state.BOT_VERSION == app_version.APP_VERSION

    sig = inspect.signature(tg_bot_manager.send_start_message)
    assert sig.parameters["version"].default == app_version.APP_VERSION

    from app.web.app import create_web_app

    init.bot_config = {}
    web_app = create_web_app()
    assert web_app.version == app_version.APP_VERSION
    assert web_app.state.build_meta["version"] == app_version.APP_VERSION
    assert web_app.state.build_meta["upstream_base_version"] == app_version.UPSTREAM_BASE_VERSION

    # 2. Zero residual hardcoded "v3.2.13" anywhere under app/ Python source
    offenders = []
    for py_file in APP_DIR.rglob("*.py"):
        if "__pycache__" in py_file.parts:
            continue
        text = py_file.read_text(encoding="utf-8")
        if "v3.2.13" in text or "3.2.13" in text:
            offenders.append(py_file.relative_to(ROOT_DIR).as_posix())
    assert offenders == [], f"Residual legacy version hardcodes found: {offenders}"


def test_get_build_meta_env_priority_git_fallback_and_fault_tolerance():
    app_version.clear_build_meta_cache()

    # 1. Explicit APP_BUILD_CHANNEL & APP_GIT_COMMIT take top priority
    with patch.dict(
        os.environ,
        {
            "APP_BUILD_CHANNEL": "canary",
            "GIT_BRANCH": "beta",
            "APP_GIT_COMMIT": "1234567890abcdef1234567890abcdef12345678",
            "GIT_SHA": "fedcba9876543210",
        },
        clear=False,
    ):
        meta = app_version.get_build_meta()
        assert meta == {
            "version": "v4.0.0",
            "upstream_base_version": "v3.5.3",
            "build_channel": "canary",
            "git_commit": "1234567",
        }
        # Returned dict must be a fresh copy so callers cannot corrupt the cache
        meta["build_channel"] = "mutated"
        assert app_version.get_build_meta()["build_channel"] == "canary"

    # 2. GIT_BRANCH & GIT_SHA fallback (main -> stable)
    with patch.dict(
        os.environ,
        {
            "APP_BUILD_CHANNEL": "",
            "GIT_BRANCH": "refs/heads/main",
            "APP_GIT_COMMIT": "",
            "GIT_SHA": "abcdef1234567890abcdef1234567890abcdef12",
        },
        clear=False,
    ):
        meta2 = app_version.get_build_meta()
        assert meta2["build_channel"] == "stable"
        assert meta2["git_commit"] == "abcdef1"

    # 3. Local .git/HEAD fallback when no env vars are set
    with tempfile.TemporaryDirectory() as td:
        repo = Path(td)
        git_dir = repo / ".git"
        (git_dir / "refs" / "heads").mkdir(parents=True)
        (git_dir / "HEAD").write_text("ref: refs/heads/beta\n", encoding="utf-8")
        (git_dir / "refs" / "heads" / "beta").write_text("9876543210abcdef9876543210abcdef98765432\n", encoding="utf-8")

        with patch.object(app_version, "_REPO_ROOT", repo), patch.dict(
            os.environ,
            {"APP_BUILD_CHANNEL": "", "GIT_BRANCH": "", "APP_GIT_COMMIT": "", "GIT_SHA": ""},
            clear=False,
        ):
            meta3 = app_version.get_build_meta(refresh=True)
            assert meta3["build_channel"] == "beta"
            assert meta3["git_commit"] == "9876543"

    # 4. Missing .git directory degrades cleanly without raising
    with tempfile.TemporaryDirectory() as empty_td:
        with patch.object(app_version, "_REPO_ROOT", Path(empty_td)), patch.dict(
            os.environ,
            {"APP_BUILD_CHANNEL": "", "GIT_BRANCH": "", "APP_GIT_COMMIT": "", "GIT_SHA": ""},
            clear=False,
        ):
            meta4 = app_version.get_build_meta(refresh=True)
            assert meta4 == {
                "version": "v4.0.0",
                "upstream_base_version": "v3.5.3",
                "build_channel": "stable",
                "git_commit": "unknown",
            }

    app_version.clear_build_meta_cache()


# =====================================================================
# 3. STRM Overlong UTF-8 Path Truncation, Collision Guard & Confinement
# =====================================================================

def test_strm_path_truncation_collision_safety_and_traversal_rejection():
    # Short names remain completely unchanged
    assert strm_path.safe_path_component("NormalMovie", suffix=".strm") == "NormalMovie.strm"
    assert strm_path.safe_path_component("星际穿越 4K", suffix=".strm") == "星际穿越 4K.strm"

    # Overlong Chinese stems (>240 UTF-8 bytes) truncate cleanly on UTF-8 boundary with deterministic 8-hex SHA-1
    prefix_cn = "中" * 90  # 270 UTF-8 bytes
    s1 = strm_path.safe_path_component(prefix_cn + "甲", suffix=".strm")
    s2 = strm_path.safe_path_component(prefix_cn + "乙", suffix=".strm")
    assert s1.endswith(".strm") and s2.endswith(".strm")
    assert len(s1.encode("utf-8")) <= strm_path.MAX_PATH_COMPONENT_BYTES
    assert len(s2.encode("utf-8")) <= strm_path.MAX_PATH_COMPONENT_BYTES
    assert s1 != s2, "Distinct overlong Chinese names sharing first 240 bytes must not collide"
    assert re.search(r"_[0-9a-f]{8}\.strm$", s1)
    assert re.search(r"_[0-9a-f]{8}\.strm$", s2)

    # Overlong ASCII stems (>240 bytes) truncate without collisions
    prefix_ascii = "A" * 260
    a1 = strm_path.safe_path_component(prefix_ascii + "_EP01", suffix=".strm")
    a2 = strm_path.safe_path_component(prefix_ascii + "_EP02", suffix=".strm")
    assert len(a1.encode("utf-8")) <= strm_path.MAX_PATH_COMPONENT_BYTES
    assert len(a2.encode("utf-8")) <= strm_path.MAX_PATH_COMPONENT_BYTES
    assert a1 != a2

    # Illegal components & traversal segments raise ValueError
    for bad in ("", ".", "..", "a/b", "a\\b", "bad\x00name"):
        with pytest.raises(ValueError):
            strm_path.safe_path_component(bad, suffix=".strm")
    with pytest.raises(ValueError):
        strm_path.safe_relative_path(Path("../escape"))
    with pytest.raises(ValueError):
        strm_path.safe_relative_path(Path("/abs/path"))

    # Atomic write leaves no temporary .tmp.*.strm files behind
    with tempfile.TemporaryDirectory() as td:
        target = Path(td) / "sub" / "demo.strm"
        strm_path.write_strm_atomically(target, "/CloudNAS/115/demo.mkv")
        assert target.read_text(encoding="utf-8") == "/CloudNAS/115/demo.mkv"
        leftovers = list(target.parent.glob(".tmp.*.strm"))
        assert leftovers == []


def test_sync_handler_and_create_strm_file_handle_overlong_names_safely():
    init.logger = _QuietLogger()

    with tempfile.TemporaryDirectory() as base:
        strm_root = Path(base) / "strm"
        mount_root = Path(base) / "mount"
        strm_root.mkdir()
        mount_root.mkdir()

        long_dir_cn = "超长合集目录_" + ("影" * 90)
        long_file_cn_1 = "超长中文标题_" + ("片" * 90) + "_第一集.mkv"
        long_file_cn_2 = "超长中文标题_" + ("片" * 90) + "_第二集.mkv"
        long_file_ascii_1 = ("LongMovieTitle_" * 20) + "Part1.mp4"
        long_file_ascii_2 = ("LongMovieTitle_" * 20) + "Part2.mp4"

        # A. sync_handler._stage_and_swap_strm_files
        sync_target = (strm_root / "Movies" / "Foreign").resolve()
        video_list = [
            f"{long_dir_cn}/{long_file_cn_1}",
            f"{long_dir_cn}/{long_file_cn_2}",
            f"{long_dir_cn}/{long_file_ascii_1}",
            f"{long_dir_cn}/{long_file_ascii_2}",
        ]
        created = sync_handler._stage_and_swap_strm_files(
            strm_root.resolve(),
            mount_root.resolve(),
            sync_target,
            Path("Movies/Foreign"),
            video_list,
        )
        assert created == 4

        written_files = sorted(sync_target.rglob("*.strm"))
        assert len(written_files) == 4
        contents = set()
        for wf in written_files:
            assert wf.resolve().is_relative_to(sync_target)
            for part in wf.relative_to(sync_target).parts:
                assert len(part.encode("utf-8")) <= strm_path.MAX_PATH_COMPONENT_BYTES
            contents.add(wf.read_text(encoding="utf-8"))

        # .strm contents MUST preserve the original un-truncated mount_root paths
        for rel_v in video_list:
            expected_mount = str((mount_root / "Movies" / "Foreign" / rel_v).resolve())
            assert expected_mount in contents

        # Traversal entry in sync still aborts without touching existing files
        with pytest.raises(ValueError, match="路径穿越|非法"):
            sync_handler._stage_and_swap_strm_files(
                strm_root.resolve(),
                mount_root.resolve(),
                sync_target,
                Path("Movies/Foreign"),
                [f"{long_dir_cn}/{long_file_cn_1}", "../../escape.mp4"],
            )

        # B. download_helpers.create_strm_file
        init.bot_config = {
            "create_strm": True,
            "strm_root": str(strm_root),
            "mount_root": str(mount_root),
        }
        dl_dir = f"/Series/{long_dir_cn}"
        download_helpers.create_strm_file(
            dl_dir,
            [long_file_cn_1, long_file_cn_2, long_file_ascii_1, long_file_ascii_2, "../../evil_escape.mp4"],
        )

        series_root = (strm_root / "Series").resolve()
        dl_strm_files = sorted(series_root.rglob("*.strm"))
        assert len(dl_strm_files) == 4
        assert not (Path(base) / "evil_escape.strm").exists()
        dl_contents = set()
        for wf in dl_strm_files:
            assert wf.resolve().is_relative_to(strm_root.resolve())
            for part in wf.relative_to(series_root).parts:
                assert len(part.encode("utf-8")) <= strm_path.MAX_PATH_COMPONENT_BYTES
            dl_contents.add(wf.read_text(encoding="utf-8"))

        for fname in (long_file_cn_1, long_file_cn_2, long_file_ascii_1, long_file_ascii_2):
            expected_dl_mount = str((mount_root / "Series" / long_dir_cn / fname).resolve())
            assert expected_dl_mount in dl_contents


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
