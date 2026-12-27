# -*- coding: utf-8 -*-
"""Comprehensive tests for MCP file upload/parse/download tools, 3-end parity (1A + 2A + 3A),
folder_strategy ('auto' | 'always' | 'none') with single-link force_subfolder execution,
archive whitelist extraction + password priority + zero leak, live task & cloud extract progress MCP tools,
and Web REST `/api/v1/files/parse` + `/api/v1/files/submit` parity."""

import base64
import hashlib
import io
import json
import os
import struct
import sys
import tarfile
import time
import zipfile
import zlib
from unittest.mock import MagicMock, patch

import py7zr
import pytest

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.join(ROOT_DIR, "app")
for p in (ROOT_DIR, APP_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import init

M1 = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=AlphaMovie2026"
M2 = "magnet:?xt=urn:btih:fedcba9876543210fedcba9876543210fedcba98&dn=BetaEpisode2026"
M3 = "magnet:?xt=urn:btih:11223344556677889900aabbccddeeff11223344&dn=GammaDoc2026"
ED2K1 = "ed2k://|file|SecretEpisodeS01E01.mkv|104857600|0123456789ABCDEF0123456789ABCDEF|/"
THUNDER1 = "thunder://QUFodHRwOi8vZXhhbXBsZS5jb20vZGVtby5tcDRaWg=="


class _RecordingLogger:
    def __init__(self):
        self.messages = []

    def _rec(self, level, msg):
        self.messages.append(f"{level}: {msg}")

    def debug(self, msg, *a, **kw): self._rec("DEBUG", msg)
    def info(self, msg, *a, **kw): self._rec("INFO", msg)
    def warn(self, msg, *a, **kw): self._rec("WARN", msg)
    def warning(self, msg, *a, **kw): self._rec("WARN", msg)
    def error(self, msg, *a, **kw): self._rec("ERROR", msg)


def _make_fake_115():
    fake = MagicMock()
    fake.access_token = "tok_access_test_115"
    fake.refresh_token = "tok_refresh_test_115"
    fake.get_quota_info.return_value = {
        "count": 5000,
        "used": 100,
        "surplus": 4900,
        "max_size": 500,
    }
    fake.create_dir_for_file_with_status.return_value = (True, True)
    fake.create_dir_for_file.return_value = True
    fake.offline_download_specify_path_batch.return_value = True
    fake.get_offline_tasks_for_links.return_value = []
    fake.del_faild_offline_task.return_value = True
    fake.clear_cloud_task.return_value = True
    return fake


def _create_official_theme(parent_dir: str, theme_id: str, title: str):
    tdir = os.path.join(parent_dir, theme_id)
    os.makedirs(tdir, exist_ok=True)
    with open(os.path.join(tdir, "index.html"), "w", encoding="utf-8") as f:
        f.write(f"<!doctype html><html><head><title>{title}</title></head><body>{theme_id}</body></html>")
    with open(os.path.join(tdir, "theme.json"), "w", encoding="utf-8") as f:
        json.dump({"id": theme_id, "name": title, "title": title, "version": "1.0.0"}, f, ensure_ascii=False)


# ── Binary Test Fixture Builders (Zero External Binaries Required) ───────────

def _bencode(obj) -> bytes:
    if isinstance(obj, int):
        return f"i{obj}e".encode("ascii")
    if isinstance(obj, bytes):
        return f"{len(obj)}:".encode("ascii") + obj
    if isinstance(obj, str):
        b = obj.encode("utf-8")
        return f"{len(b)}:".encode("ascii") + b
    if isinstance(obj, list):
        return b"l" + b"".join(_bencode(x) for x in obj) + b"e"
    if isinstance(obj, dict):
        items = sorted(
            ((k.encode("utf-8") if isinstance(k, str) else k, v) for k, v in obj.items()),
            key=lambda kv: kv[0],
        )
        return b"d" + b"".join(_bencode(k) + _bencode(v) for k, v in items) + b"e"
    raise TypeError(type(obj))


def _build_torrent_bytes(name: str = "SampleRelease2026") -> tuple[bytes, str]:
    info = {
        b"length": 1048576,
        b"name": name.encode("utf-8"),
        b"piece length": 262144,
        b"pieces": b"\xab" * 20,
    }
    info_raw = _bencode(info)
    expected_hash = hashlib.sha1(info_raw).hexdigest()
    torrent = _bencode({b"announce": b"http://tracker.example.com/announce", b"info": info})
    return torrent, expected_hash


def _build_xlsx_bytes(links: list[str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        si_items = "".join(f"<si><t>{lnk.replace('&', '&amp;')}</t></si>" for lnk in links)
        zf.writestr(
            "xl/sharedStrings.xml",
            f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">{si_items}</sst>',
        )
        rows = "".join(
            f'<row r="{idx + 1}"><c r="A{idx + 1}" t="s"><v>{idx}</v></c></row>'
            for idx in range(len(links))
        )
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f"<sheetData>{rows}</sheetData></worksheet>",
        )
    return buf.getvalue()


def _zipcrypto_encrypt(data: bytes, password: str, crc32_val: int) -> bytes:
    """Pure-Python PKWARE ZipCrypto encryption compatible with Python stdlib zipfile.ZipFile.open(pwd=...)."""
    crc_table = []
    for i in range(256):
        c = i
        for _ in range(8):
            c = ((c >> 1) ^ 0xEDB88320) if (c & 1) else (c >> 1)
        crc_table.append(c)

    keys = [0x12345678, 0x23456789, 0x34567890]

    def update_keys(byte_val: int) -> None:
        keys[0] = ((keys[0] >> 8) ^ crc_table[(keys[0] ^ byte_val) & 0xFF]) & 0xFFFFFFFF
        keys[1] = ((keys[1] + (keys[0] & 0xFF)) * 134775813 + 1) & 0xFFFFFFFF
        keys[2] = ((keys[2] >> 8) ^ crc_table[(keys[2] ^ ((keys[1] >> 24) & 0xFF)) & 0xFF]) & 0xFFFFFFFF

    def decrypt_byte() -> int:
        temp = (keys[2] | 2) & 0xFFFF
        return ((temp * (temp ^ 1)) >> 8) & 0xFF

    for b in password.encode("utf-8"):
        update_keys(b)

    # 12-byte encryption header ending with high byte of CRC-32
    header = bytes([0x11, 0x22, 0x33, 0x44, 0x55, 0x66, 0x77, 0x88, 0x99, 0xAA, 0xBB, (crc32_val >> 24) & 0xFF])
    out = bytearray()
    for b in header + data:
        k = decrypt_byte()
        update_keys(b)
        out.append(b ^ k)
    return bytes(out)


def _build_encrypted_zip_bytes(
    entries: list[tuple[str, bytes, bool]],
    password: str,
) -> bytes:
    """
    Build a valid ZIP archive where entries with `encrypted=True` use standard ZipCrypto
    (and `encrypted=False` are stored plaintext), with zero external CLI dependencies.
    """
    local_parts = bytearray()
    central_parts = bytearray()
    offset = 0

    for name, raw_data, is_enc in entries:
        name_bytes = name.encode("utf-8")
        crc = zlib.crc32(raw_data) & 0xFFFFFFFF
        flags = 0x800 | (0x1 if is_enc else 0x0)  # UTF-8 flag + optional encryption bit
        payload = _zipcrypto_encrypt(raw_data, password, crc) if is_enc else raw_data
        comp_size = len(payload)
        uncomp_size = len(raw_data)

        local_hdr = struct.pack(
            "<IHHHHHIIIHH",
            0x04034B50,
            20,
            flags,
            0,  # store
            0,
            0,
            crc,
            comp_size,
            uncomp_size,
            len(name_bytes),
            0,
        )
        local_parts.extend(local_hdr + name_bytes + payload)

        central_hdr = struct.pack(
            "<IHHHHHHIIIHHHHHII",
            0x02014B50,
            20,
            20,
            flags,
            0,
            0,
            0,
            crc,
            comp_size,
            uncomp_size,
            len(name_bytes),
            0,
            0,
            0,
            0,
            0,
            offset,
        )
        central_parts.extend(central_hdr + name_bytes)
        offset = len(local_parts)

    eocd = struct.pack(
        "<IHHHHIIH",
        0x06054B50,
        0,
        0,
        len(entries),
        len(entries),
        len(central_parts),
        len(local_parts),
        0,
    )
    return bytes(local_parts + central_parts + eocd)


def _build_tar_gz_bytes(entries: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in entries:
            ti = tarfile.TarInfo(name=name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def _build_encrypted_7z_bytes(entries: list[tuple[str, bytes]], password: str, tmp_path) -> bytes:
    archive_path = tmp_path / f"enc_{time.monotonic_ns()}.7z"
    with py7zr.SevenZipFile(str(archive_path), "w", password=password) as zf:
        for name, data in entries:
            zf.writestr(data, name)
    return archive_path.read_bytes()


# ── Shared Fixture ───────────────────────────────────────────────────────────

@pytest.fixture
def parity_env(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "config"
    tmp_dir = tmp_path / "tmp"
    official_dir = tmp_path / "official_themes"
    cfg_dir.mkdir()
    tmp_dir.mkdir()
    official_dir.mkdir()

    _create_official_theme(str(official_dir), "obsidian-prism", "Obsidian Prism")
    _create_official_theme(str(official_dir), "emerald-command", "Emerald Command")

    old = (
        init.CONFIG,
        init.TEMP,
        init.CONFIG_FILE,
        init.DB_FILE,
        init.TOKEN_FILE,
        init.LOG_FILE,
        getattr(init, "COOKIE_FILE", os.path.join("config", "115_cookie.json")),
        init.bot_config,
        getattr(init, "bot_session", {}),
        init.openapi_115,
        init.logger,
    )

    init.CONFIG = str(cfg_dir)
    init.TEMP = str(tmp_dir)
    init.CONFIG_FILE = str(cfg_dir / "config.yaml")
    init.DB_FILE = str(cfg_dir / "db.db")
    init.TOKEN_FILE = str(cfg_dir / "115_tokens.json")
    init.LOG_FILE = str(tmp_dir / "115bot.log")
    init.COOKIE_FILE = str(cfg_dir / "115_cookie.json")
    init.bot_session = {}
    logger = _RecordingLogger()
    init.logger = logger
    fake_115 = _make_fake_115()
    init.openapi_115 = fake_115

    from app.core.config_store import build_default_config, save_config_atomic
    from app.utils import task_tracker
    from app.web import themes as themes_mod
    from app.web.app import create_web_app
    from app.web.auth import hash_password
    from app.web.services import reset_web_caches
    from fastapi.testclient import TestClient

    monkeypatch.setattr(themes_mod, "OFFICIAL_THEMES_DIR", str(official_dir))

    web_api_key = "t115_parity_master_key_abcdef1234567890"
    mcp_token = "t115_mcp_parity_test_token_abcdef123456"
    cfg = build_default_config()
    cfg.update({
        "allowed_user": [777888999],
        "bot_token": "123456789:TEST_BOT_TOKEN_FOR_PARITY_ONLY",
        "115_app_id": "100199999",
        "access_token": "tok_access_test_115",
        "refresh_token": "tok_refresh_test_115",
        "default_save_path": "/SecretVault/Movies",
        "category_folder": [
            {
                "name": "movies",
                "display_name": "影视",
                "path_map": [
                    {"name": "电影", "path": "/SecretVault/Movies"},
                    {"name": "剧集", "path": "/SecretVault/Series"},
                ],
            }
        ],
    })
    cfg["web"].update({
        "enabled": True,
        "username": "admin",
        "password": "",
        "password_hash": hash_password("admin_parity_pass_123"),
        "session_secret": "c" * 64,
        "api_key": web_api_key,
        "initialized": True,
        "active_theme": "obsidian-prism",
    })
    cfg["mcp"].update({
        "enabled": True,
        "mode": "full",
        "allow_destructive": False,
        "mask_sensitive": False,
        "token": mcp_token,
    })
    cfg["cloud_extract"].update({
        "enabled": True,
        "qr_app": "alipaymini",
        "min_interval_seconds": 1,
    })
    save_config_atomic(cfg, config_file=init.CONFIG_FILE)
    init.init_db()
    task_tracker.clear_tasks()
    reset_web_caches()

    client = TestClient(create_web_app())
    web_headers = {"X-API-Key": web_api_key}

    try:
        yield {
            "client": client,
            "token": mcp_token,
            "web_api_key": web_api_key,
            "web_headers": web_headers,
            "fake_115": fake_115,
            "logger": logger,
            "tmp_dir": tmp_dir,
            "cfg_dir": cfg_dir,
        }
    finally:
        reset_web_caches()
        task_tracker.clear_tasks()
        (
            init.CONFIG,
            init.TEMP,
            init.CONFIG_FILE,
            init.DB_FILE,
            init.TOKEN_FILE,
            init.LOG_FILE,
            init.COOKIE_FILE,
            init.bot_config,
            init.bot_session,
            init.openapi_115,
            init.logger,
        ) = old


def _call_mcp(client, token: str, tool_name: str, arguments=None):
    resp = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments or {}},
        },
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert "result" in body, f"Unexpected JSON-RPC response: {body}"
    return body["result"]


# ── 1. tg115_parse_file: 8 Formats + Archives + Whitelist + Password + Guards ─

def test_01_mcp_parse_file_all_formats_archives_and_security_guards(parity_env, tmp_path):
    client = parity_env["client"]
    tok = parity_env["token"]
    tmp_dir = parity_env["tmp_dir"]

    # 1) TXT with first non-link title line -> suggested_folder_name includes {file_base}{title}_{YYYYMMDD_HHMM}
    txt_res = _call_mcp(
        client,
        tok,
        "tg115_parse_file",
        {
            "file_name": "WeekendPack.txt",
            "content_text": f"精选合集\n{M1}\n{M2}\n",
        },
    )
    assert txt_res["isError"] is False
    txt_sc = txt_res["structuredContent"]
    assert txt_sc["doc_kind"] == "TXT"
    assert txt_sc["link_count"] == 2
    assert txt_sc["suggested_folder_name"].startswith("WeekendPack精选合集_")
    assert txt_sc["resolved_save_path"] == "/SecretVault/Movies"
    assert txt_sc["resolved_folder_name"] == txt_sc["suggested_folder_name"]
    assert txt_sc["target_display_path"] == f"/SecretVault/Movies/{txt_sc['suggested_folder_name']}"
    assert txt_sc["folder_source"] == "auto_from_filename"
    assert txt_sc["archive_report"] is None

    # 2) CSV
    csv_res = _call_mcp(
        client,
        tok,
        "tg115_parse_file",
        {
            "file_name": "movies.csv",
            "content_text": f"title,url\nA,{M1}\nB,{ED2K1}\n",
        },
    )
    assert csv_res["isError"] is False
    assert csv_res["structuredContent"]["doc_kind"] == "CSV"
    assert csv_res["structuredContent"]["link_count"] == 2

    # 3) HTML
    html_res = _call_mcp(
        client,
        tok,
        "tg115_parse_file",
        {
            "file_name": "page.html",
            "content_text": f'<html><body><a href="{M1}">DL</a><p>{THUNDER1}</p></body></html>',
        },
    )
    assert html_res["isError"] is False
    assert html_res["structuredContent"]["doc_kind"] == "HTML"
    assert html_res["structuredContent"]["link_count"] == 2

    # 4) Base64 XLSX
    xlsx_bytes = _build_xlsx_bytes([M1, M2])
    xlsx_res = _call_mcp(
        client,
        tok,
        "tg115_parse_file",
        {
            "file_name": "sheet_list.xlsx",
            "content_base64": base64.b64encode(xlsx_bytes).decode("ascii"),
        },
    )
    assert xlsx_res["isError"] is False
    assert xlsx_res["structuredContent"]["doc_kind"] == "EXCEL"
    assert xlsx_res["structuredContent"]["link_count"] == 2
    assert xlsx_res["structuredContent"]["archive_report"] is None

    # 5) Base64 .torrent
    tor_bytes, expected_btih = _build_torrent_bytes("CoolMovie4K")
    tor_res = _call_mcp(
        client,
        tok,
        "tg115_parse_file",
        {
            "file_name": "cool.torrent",
            "content_base64": base64.b64encode(tor_bytes).decode("ascii"),
        },
    )
    assert tor_res["isError"] is False
    tor_sc = tor_res["structuredContent"]
    assert tor_sc["doc_kind"] == "TORRENT"
    assert tor_sc["link_count"] == 1
    assert expected_btih in tor_sc["links"][0]["link"].lower()
    # auto strategy with 1 link -> no subfolder
    assert tor_sc["resolved_folder_name"] == ""
    assert tor_sc["folder_source"] == "none_single_link"
    assert tor_sc["target_display_path"] == "/SecretVault/Movies"

    # 6) Encrypted .zip with video (.mp4), executable (.exe), nested .zip, and encrypted .txt
    secret_pwd = "MyUltraSecretZipPwd!99"
    nested_zip_bytes = _build_encrypted_zip_bytes([("inner.txt", M3.encode("utf-8"), False)], "")
    mixed_zip_bytes = _build_encrypted_zip_bytes(
        [
            ("links.txt", f"{M1}\n{M2}\n".encode("utf-8"), True),
            ("movie.mp4", b"\x00\x00\x00\x20ftypmp42" + b"X" * 1024, False),
            ("setup.exe", b"MZ" + b"\x90" * 512, False),
            ("nested.zip", nested_zip_bytes, False),
        ],
        password=secret_pwd,
    )
    zip_b64 = base64.b64encode(mixed_zip_bytes).decode("ascii")

    # 6a) Wrong/missing password -> returns 0 links + warning, does NOT leak password
    zip_nopwd = _call_mcp(
        client,
        tok,
        "tg115_parse_file",
        {"file_name": "bundle.zip", "content_base64": zip_b64, "archive_password": "wrong_pwd_xyz"},
    )
    assert zip_nopwd["isError"] is False
    zn_sc = zip_nopwd["structuredContent"]
    assert zn_sc["link_count"] == 0
    assert zn_sc["archive_report"]["archive_format"] == "zip"
    assert zn_sc["archive_report"]["password_used"] is False
    assert zn_sc["archive_report"]["skipped_non_text_count"] == 2  # movie.mp4 + setup.exe
    assert zn_sc["archive_report"]["skipped_nested_archive_count"] == 1  # nested.zip
    assert any("加密" in w for w in zn_sc["archive_report"]["warnings"])
    assert "wrong_pwd_xyz" not in json.dumps(zip_nopwd, ensure_ascii=False)

    # 6b) Correct archive_password unlocks encrypted txt while still skipping mp4/exe/nested zip
    zip_ok = _call_mcp(
        client,
        tok,
        "tg115_parse_file",
        {"file_name": "bundle.zip", "content_base64": zip_b64, "archive_password": secret_pwd},
    )
    assert zip_ok["isError"] is False
    zo_sc = zip_ok["structuredContent"]
    assert zo_sc["doc_kind"] == "ARCHIVE(ZIP)"
    assert zo_sc["link_count"] == 2
    assert zo_sc["archive_report"]["archive_format"] == "zip"
    assert zo_sc["archive_report"]["parsed_file_count"] == 1
    assert zo_sc["archive_report"]["skipped_non_text_count"] == 2
    assert zo_sc["archive_report"]["skipped_nested_archive_count"] == 1
    assert zo_sc["archive_report"]["password_used"] is True
    # Nested link M3 must NEVER be extracted (no recursive extraction)
    assert all(M3 not in item["link"] for item in zo_sc["links"])
    assert secret_pwd not in json.dumps(zip_ok, ensure_ascii=False)

    # 6c) Bot auto-guess password still works when archive_password is omitted (password in filename)
    auto_pwd_zip = _build_encrypted_zip_bytes([("list.txt", M1.encode("utf-8"), True)], "autoPass42")
    zip_auto = _call_mcp(
        client,
        tok,
        "tg115_parse_file",
        {
            "file_name": "pack_【密码：autoPass42】.zip",
            "content_base64": base64.b64encode(auto_pwd_zip).decode("ascii"),
            "folder_strategy": "always",
        },
    )
    assert zip_auto["isError"] is False
    assert zip_auto["structuredContent"]["link_count"] == 1
    assert zip_auto["structuredContent"]["archive_report"]["password_used"] is True
    assert zip_auto["structuredContent"]["folder_source"] == "auto_from_filename"

    # 6d) Compound archive extension (.tar.gz) cleanly stripped in suggested_folder_name
    tgz_bytes = _build_tar_gz_bytes([("urls.txt", f"{M1}\n{M2}\n".encode("utf-8")), ("clip.mkv", b"VIDEO")])
    tgz_res = _call_mcp(
        client,
        tok,
        "tg115_parse_file",
        {
            "file_name": "SeriesBundle.tar.gz",
            "content_base64": base64.b64encode(tgz_bytes).decode("ascii"),
        },
    )
    assert tgz_res["isError"] is False
    tgz_sc = tgz_res["structuredContent"]
    assert tgz_sc["suggested_folder_name"].startswith("SeriesBundle_")
    assert ".tar" not in tgz_sc["suggested_folder_name"]
    assert tgz_sc["archive_report"]["archive_format"] == "tar"
    assert tgz_sc["archive_report"]["skipped_non_text_count"] == 1

    # 6e) Encrypted .7z unlocked via priority archive_password
    enc_7z_bytes = _build_encrypted_7z_bytes([("items.txt", f"{M1}\n".encode("utf-8"))], "7zSecret#Pass", tmp_path)
    res_7z = _call_mcp(
        client,
        tok,
        "tg115_parse_file",
        {
            "file_name": "locked_pack.7z",
            "content_base64": base64.b64encode(enc_7z_bytes).decode("ascii"),
            "archive_password": "7zSecret#Pass",
        },
    )
    assert res_7z["isError"] is False
    assert res_7z["structuredContent"]["link_count"] == 1
    assert res_7z["structuredContent"]["archive_report"]["password_used"] is True
    assert "7zSecret#Pass" not in json.dumps(res_7z, ensure_ascii=False)

    # Verify temporary archive directories are completely cleaned up
    leftovers = [p for p in os.listdir(tmp_dir) if p.startswith("web_arch_")]
    assert leftovers == []

    # 7) Error & security guards
    # 7a) Invalid base64
    bad_b64 = _call_mcp(client, tok, "tg115_parse_file", {"file_name": "a.txt", "content_base64": "!!!not-base64!!!"})
    assert bad_b64["isError"] is True
    assert bad_b64["structuredContent"]["error"] == "invalid_base64"

    # 7b) Both content_text and content_base64 supplied
    both = _call_mcp(
        client,
        tok,
        "tg115_parse_file",
        {"file_name": "a.txt", "content_text": M1, "content_base64": base64.b64encode(M1.encode()).decode()},
    )
    assert both["isError"] is True
    assert both["structuredContent"]["error"] == "invalid_params"

    # 7c) Neither supplied / empty
    neither = _call_mcp(client, tok, "tg115_parse_file", {"file_name": "a.txt"})
    assert neither["isError"] is True
    assert neither["structuredContent"]["error"] == "invalid_params"

    # 7d) Oversized (>10MB) rejected (both text and base64)
    big_text = "a" * (10 * 1024 * 1024 + 16)
    res_big_txt = _call_mcp(client, tok, "tg115_parse_file", {"file_name": "big.txt", "content_text": big_text})
    assert res_big_txt["isError"] is True
    assert res_big_txt["structuredContent"]["error"] == "file_too_large"

    big_b64 = base64.b64encode(b"\x00" * (10 * 1024 * 1024 + 16)).decode("ascii")
    res_big_b64 = _call_mcp(client, tok, "tg115_parse_file", {"file_name": "big.zip", "content_base64": big_b64})
    assert res_big_b64["isError"] is True
    assert res_big_b64["structuredContent"]["error"] == "file_too_large"

    # 7e) Anti-LFI: forbidden server path argument
    res_lfi = _call_mcp(
        client,
        tok,
        "tg115_parse_file",
        {"file_name": "a.txt", "file_path": "/etc/passwd", "content_text": M1},
    )
    assert res_lfi["isError"] is True
    assert res_lfi["structuredContent"]["error"] == "forbidden_path_arg"

    # 7f) Invalid folder_strategy
    res_strat = _call_mcp(
        client,
        tok,
        "tg115_parse_file",
        {"file_name": "a.txt", "content_text": M1, "folder_strategy": "random"},
    )
    assert res_strat["isError"] is True
    assert res_strat["structuredContent"]["error"] == "invalid_params"


# ── 2. tg115_submit_file_download: Strategies, Single-Link Subfolder, Dry-Run, Remember, ReadOnly, Mask ──

def test_02_mcp_submit_file_download_strategies_force_subfolder_and_side_effects(parity_env):
    client = parity_env["client"]
    tok = parity_env["token"]
    whdr = parity_env["web_headers"]
    fake_115 = parity_env["fake_115"]
    logger = parity_env["logger"]

    from app.handlers.download_handler import _download_tasks_batch_impl, get_user_last_save_path
    from app.core.batch_task_manager import get_batch_task_group_info
    from app.utils.operation_log import list_recent_operations

    # 1) Auto strategy with 2 links & omitted save_path -> uses Bot default path + auto filename folder
    with patch("app.web.services.download_executor.submit") as mock_sub:
        res_auto_multi = _call_mcp(
            client,
            tok,
            "tg115_submit_file_download",
            {
                "file_name": "DualPack.txt",
                "content_text": f"双联电影\n{M1}\n{M2}\n",
                "notify_tg": False,
            },
        )
        assert res_auto_multi["isError"] is False
        sc = res_auto_multi["structuredContent"]
        assert sc["submitted"] is True
        assert sc["dry_run"] is False
        assert sc["accepted_count"] == 2
        assert sc["resolved_save_path"] == "/SecretVault/Movies"
        assert sc["resolved_folder_name"].startswith("DualPack双联电影_")
        assert sc["folder_source"] == "auto_from_filename"
        assert sc["target_display_path"] == f"/SecretVault/Movies/{sc['resolved_folder_name']}"
        assert sc["remember_path_applied"] is False
        mock_sub.assert_called_once()
        assert mock_sub.call_args.kwargs.get("force_subfolder") is True

    # 2) Auto strategy with 1 link & no custom_folder_name -> NO subfolder
    with patch("app.web.services.download_executor.submit") as mock_sub:
        res_auto_single = _call_mcp(
            client,
            tok,
            "tg115_submit_file_download",
            {
                "file_name": "SingleOne.txt",
                "content_text": f"{M1}\n",
                "folder_strategy": "auto",
                "notify_tg": False,
            },
        )
        assert res_auto_single["isError"] is False
        sc = res_auto_single["structuredContent"]
        assert sc["resolved_folder_name"] == ""
        assert sc["folder_source"] == "none_single_link"
        assert sc["target_display_path"] == "/SecretVault/Movies"
        mock_sub.assert_called_once()
        assert mock_sub.call_args.kwargs.get("force_subfolder") is None

    # 2b) Auto strategy with 1 link + EXPLICIT custom_folder_name -> creates subfolder via force_subfolder=True
    with patch("app.web.services.download_executor.submit") as mock_sub:
        res_auto_explicit = _call_mcp(
            client,
            tok,
            "tg115_submit_file_download",
            {
                "file_name": "SingleOne.txt",
                "content_text": f"{M1}\n",
                "custom_folder_name": "ExplicitSingleFolder",
                "folder_strategy": "auto",
                "notify_tg": False,
            },
        )
        assert res_auto_explicit["isError"] is False
        sc = res_auto_explicit["structuredContent"]
        assert sc["resolved_folder_name"] == "ExplicitSingleFolder"
        assert sc["folder_source"] == "explicit_custom"
        assert sc["target_display_path"] == "/SecretVault/Movies/ExplicitSingleFolder"
        mock_sub.assert_called_once()
        assert mock_sub.call_args.kwargs.get("force_subfolder") is True

    # 3) Always strategy with 1 link -> MUST create subfolder even for 1 link!
    with patch("app.web.services.download_executor.submit") as mock_sub:
        res_always_single = _call_mcp(
            client,
            tok,
            "tg115_submit_file_download",
            {
                "file_name": "SoloMovie.txt",
                "content_text": f"独播\n{M1}\n",
                "folder_strategy": "always",
                "notify_tg": False,
            },
        )
        assert res_always_single["isError"] is False
        sc = res_always_single["structuredContent"]
        assert sc["resolved_folder_name"].startswith("SoloMovie独播_")
        assert sc["folder_source"] == "auto_from_filename"
        assert sc["target_display_path"] == f"/SecretVault/Movies/{sc['resolved_folder_name']}"
        mock_sub.assert_called_once()
        assert mock_sub.call_args.kwargs.get("force_subfolder") is True
        submitted_args = mock_sub.call_args.args
        submitted_folder = submitted_args[4]
        assert submitted_folder == sc["resolved_folder_name"]

    # 3b) End-to-end execution check of `download_tasks_batch(..., force_subfolder=True)` for 1 link:
    # Verifies 115 API ACTUALLY creates `{save_path}/{custom_folder_name}`, records it in SQLite,
    # and submits offline download into `{save_path}/{custom_folder_name}`!
    from app.handlers.download_handler import download_tasks_batch
    fake_115.create_dir_for_file_with_status.reset_mock()
    fake_115.offline_download_specify_path_batch.reset_mock()
    fake_115.get_offline_tasks_for_links.return_value = [
        {"url": M1, "name": "AlphaMovie2026.mkv", "status": 2, "percentDone": 100, "info_hash": "ih_solo_1"}
    ]
    with patch("app.handlers.download_batch.time.sleep"):
        download_tasks_batch(
            [{"link": M1}],
            "/SecretVault/Movies",
            777888999,
            custom_folder_name="ForcedSoloDir_20261226",
            notify_tg=False,
            tracker_id="dl_solo_sub",
            force_subfolder=True,
        )
    fake_115.create_dir_for_file_with_status.assert_called_once_with(
        "/SecretVault/Movies", "ForcedSoloDir_20261226"
    )
    fake_115.offline_download_specify_path_batch.assert_called_once_with(
        [M1], "/SecretVault/Movies/ForcedSoloDir_20261226"
    )
    from app.utils.task_tracker import get_task as _get_live_task
    solo_gid = (_get_live_task("dl_solo_sub") or {}).get("batch_group_id")
    assert solo_gid
    solo_group = get_batch_task_group_info(solo_gid)
    assert solo_group is not None
    assert solo_group["folder_name"] == "ForcedSoloDir_20261226"
    # Default force_subfolder=False still does NOT create a subfolder for single link
    fake_115.create_dir_for_file_with_status.reset_mock()
    fake_115.offline_download_specify_path_batch.reset_mock()
    with patch("app.handlers.download_batch.time.sleep"):
        _download_tasks_batch_impl(
            [{"link": M1}],
            "/SecretVault/Movies",
            777888999,
            custom_folder_name="IgnoredWhenNotForced",
            tracker_id="dl_solo_nosub",
            notify_tg=False,
            force_subfolder=False,
        )
    fake_115.create_dir_for_file_with_status.assert_not_called()
    fake_115.offline_download_specify_path_batch.assert_called_once_with([M1], "/SecretVault/Movies")

    # 4) None strategy with multiple links + custom_folder_name -> NO subfolder
    with patch("app.web.services.download_executor.submit") as mock_sub:
        res_none = _call_mcp(
            client,
            tok,
            "tg115_submit_file_download",
            {
                "file_name": "FlatBatch.txt",
                "content_text": f"{M1}\n{M2}\n",
                "custom_folder_name": "ShouldBeIgnored",
                "folder_strategy": "none",
                "notify_tg": False,
            },
        )
        assert res_none["isError"] is False
        sc = res_none["structuredContent"]
        assert sc["resolved_folder_name"] == ""
        assert sc["folder_source"] == "none_disabled"
        assert sc["target_display_path"] == "/SecretVault/Movies"
        mock_sub.assert_called_once()
        assert mock_sub.call_args.args[4] == ""

    # 5) dry_run=True -> ZERO side effects (no executor submit, no remembered path change, no audit log)
    ops_before = len(list_recent_operations(limit=200))
    with patch("app.web.services.download_executor.submit") as mock_sub:
        res_dry = _call_mcp(
            client,
            tok,
            "tg115_submit_file_download",
            {
                "file_name": "DryRun.txt",
                "content_text": f"{M1}\n{M2}\n",
                "save_path": "/ShouldNotBeRemembered",
                "remember_path": True,
                "dry_run": True,
            },
        )
        assert res_dry["isError"] is False
        sc = res_dry["structuredContent"]
        assert sc["dry_run"] is True
        assert sc["submitted"] is False
        assert sc["link_count"] == 2
        assert sc["resolved_save_path"] == "/ShouldNotBeRemembered"
        assert sc["remember_path_applied"] is False
        assert sc["will_remember_path"] is True
        mock_sub.assert_not_called()
    assert len(list_recent_operations(limit=200)) == ops_before
    assert get_user_last_save_path(777888999) is None

    # 6) remember_path default False does NOT overwrite saved path; True with explicit save_path DOES remember
    with patch("app.web.services.download_executor.submit"):
        _call_mcp(
            client,
            tok,
            "tg115_submit_file_download",
            {
                "file_name": "NoRemember.txt",
                "content_text": f"{M1}\n",
                "save_path": "/Transient/Dir",
                "notify_tg": False,
            },
        )
    assert get_user_last_save_path(777888999) is None

    # remember_path=True WITHOUT explicit save_path does NOT write remembered path
    with patch("app.web.services.download_executor.submit"):
        r_rem_no_sp = _call_mcp(
            client,
            tok,
            "tg115_submit_file_download",
            {
                "file_name": "NoSavePath.txt",
                "content_text": f"{M1}\n",
                "remember_path": True,
                "notify_tg": False,
            },
        )
        assert r_rem_no_sp["structuredContent"]["remember_path_applied"] is False
    assert get_user_last_save_path(777888999) is None

    # remember_path=True WITH explicit save_path remembers path
    with patch("app.web.services.download_executor.submit"):
        r_rem_yes = _call_mcp(
            client,
            tok,
            "tg115_submit_file_download",
            {
                "file_name": "Remembered.txt",
                "content_text": f"{M1}\n",
                "save_path": "/SecretVault/Series",
                "remember_path": True,
                "notify_tg": False,
            },
        )
        assert r_rem_yes["structuredContent"]["remember_path_applied"] is True
    assert get_user_last_save_path(777888999) == "/SecretVault/Series"

    # 7) Encrypted archive submit -> ZERO password leak across return payload, operation audit, and logger
    ultra_pwd = "TopSecretArchPass_8848!"
    enc_zip = _build_encrypted_zip_bytes([("links.txt", f"{M1}\n{M2}\n".encode("utf-8"), True)], ultra_pwd)
    with patch("app.web.services.download_executor.submit"):
        res_arch_sub = _call_mcp(
            client,
            tok,
            "tg115_submit_file_download",
            {
                "file_name": "secret_pack.zip",
                "content_base64": base64.b64encode(enc_zip).decode("ascii"),
                "archive_password": ultra_pwd,
                "notify_tg": False,
            },
        )
    assert res_arch_sub["isError"] is False
    assert res_arch_sub["structuredContent"]["archive_report"]["password_used"] is True
    assert ultra_pwd not in json.dumps(res_arch_sub, ensure_ascii=False)
    all_ops_json = json.dumps(list_recent_operations(limit=100), ensure_ascii=False)
    assert ultra_pwd not in all_ops_json
    assert "文件提交下载" in all_ops_json
    assert all(ultra_pwd not in m for m in logger.messages)

    # 8) read_only mode blocks tg115_submit_file_download, allows tg115_parse_file
    assert client.patch("/api/v1/mcp/settings", json={"mode": "read_only"}, headers=whdr).status_code == 200
    blocked = _call_mcp(
        client,
        tok,
        "tg115_submit_file_download",
        {"file_name": "ro.txt", "content_text": M1},
    )
    assert blocked["isError"] is True
    assert blocked["structuredContent"]["error"] == "read_only_mode"

    allowed_ro = _call_mcp(client, tok, "tg115_parse_file", {"file_name": "ro.txt", "content_text": M1})
    assert allowed_ro["isError"] is False


# ── 3. tg115_get_cloud_extract_progress & tg115_get_live_task + Full Masking ─

def test_03_mcp_cloud_extract_progress_live_task_and_mask_sensitive(parity_env):
    client = parity_env["client"]
    tok = parity_env["token"]
    whdr = parity_env["web_headers"]

    from app.core import cloud_extract_115 as ce
    from app.utils import task_tracker

    # Seed valid 0600 cookie for cloud extract progress calls
    ce.save_cookie_without_verify("UID=12345678_R2_1700000000; CID=abc123456789; SEID=seid987654321")

    # 1) tg115_get_cloud_extract_progress without extract_id -> idle state
    p_idle = _call_mcp(client, tok, "tg115_get_cloud_extract_progress", {})
    assert p_idle["isError"] is False
    assert p_idle["structuredContent"]["has_active"] is False
    assert p_idle["structuredContent"]["task"] is None

    # Start a mocked cloud extract task so active task exists
    mock_p115 = MagicMock()
    mock_p115.extract_file.return_value = {"state": True, "data": {"extract_id": "ext_9988"}}
    mock_p115.extract_progress.return_value = {
        "state": True,
        "data": {"status": 1, "percent": 62, "extracted_count": 3, "total_count": 5},
    }
    with patch("app.core.cloud_extract_115._build_p115_client", return_value=mock_p115):
        ce.start_extract(
            "pc_secret_archive",
            to_pid="0",
            archive_name="PrivateHolidayBackup.zip",
            source="MCP",
        )
        # Active query without extract_id
        p_active = _call_mcp(client, tok, "tg115_get_cloud_extract_progress", {"refresh": True})
        assert p_active["isError"] is False
        assert p_active["structuredContent"]["has_active"] is True
        assert p_active["structuredContent"]["task"]["extract_id"] == "ext_9988"
        assert p_active["structuredContent"]["task"]["percent"] == 62

        # Direct progress query with extract_id (100% completion)
        mock_p115.extract_progress.return_value = {
            "state": True,
            "data": {"status": 2, "percent": 100, "extracted_count": 5, "total_count": 5},
        }
        p_done = _call_mcp(client, tok, "tg115_get_cloud_extract_progress", {"extract_id": "ext_9988"})
        assert p_done["isError"] is False
        assert p_done["structuredContent"]["status"] == "completed"
        assert p_done["structuredContent"]["percent"] == 100
        assert p_done["structuredContent"]["active"]["archive_name"] == "PrivateHolidayBackup.zip"

    # 2) tg115_get_live_task: existing + missing
    task_tracker.register_task(
        "dl_live_mcp_01",
        task_type="download",
        title="SecretLivePack",
        total=2,
        save_path="/SecretVault/Movies/SecretLivePack",
        stage="轮询离线状态 /SecretVault/Movies",
        items=[
            {"index": 1, "link": M1, "name": "AlphaMovie2026.mkv", "status": "running", "percent": 45},
            {"index": 2, "link": ED2K1, "name": "SecretEpisodeS01E01.mkv", "status": "pending", "percent": 0},
        ],
    )
    lt_ok = _call_mcp(client, tok, "tg115_get_live_task", {"task_id": "dl_live_mcp_01"})
    assert lt_ok["isError"] is False
    assert lt_ok["structuredContent"]["task_id"] == "dl_live_mcp_01"
    assert lt_ok["structuredContent"]["items"][0]["percent"] == 45

    lt_missing = _call_mcp(client, tok, "tg115_get_live_task", {"task_id": "dl_not_exist_999"})
    assert lt_missing["isError"] is True
    assert lt_missing["structuredContent"]["error"] == "not_found"

    # 3) Enable mask_sensitive=True and verify ZERO privacy leaks across ALL 4 new tools
    assert client.patch("/api/v1/mcp/settings", json={"mask_sensitive": True}, headers=whdr).status_code == 200

    needles = [
        "SecretVault",
        "PrivateTitleFile",
        "PrivateCustomDir",
        "AlphaMovie2026",
        "BetaEpisode2026",
        "SecretEpisodeS01E01",
        "0123456789abcdef0123456789abcdef01234567",
        "fedcba9876543210fedcba9876543210fedcba98",
        "pc_secret_archive",
        "PrivateHolidayBackup",
        "SecretLivePack",
    ]

    def _assert_clean(label: str, res_obj: dict):
        dumped = json.dumps(res_obj, ensure_ascii=False)
        for needle in needles:
            assert needle not in dumped, f"Privacy leak in {label}: {needle!r} found in {dumped}"

    # 3a) tg115_parse_file masked (both TXT and encrypted ZIP)
    r_pf_m = _call_mcp(
        client,
        tok,
        "tg115_parse_file",
        {"file_name": "PrivateTitleFile.txt", "content_text": f"PrivateCustomDir\n{M1}\n{M2}\n"},
    )
    assert r_pf_m["isError"] is False
    assert r_pf_m["structuredContent"]["file_name"] == "[MASKED_FILE]"
    assert r_pf_m["structuredContent"]["resolved_save_path"] == "/[MASKED_PATH]"
    assert r_pf_m["structuredContent"]["target_display_path"] == "/[MASKED_PATH]"
    assert r_pf_m["structuredContent"]["resolved_folder_name"] == "[MASKED_FOLDER]"
    _assert_clean("tg115_parse_file", r_pf_m)

    enc_zip_m = _build_encrypted_zip_bytes(
        [("links.txt", f"{M1}\n".encode("utf-8"), True), ("clip.mp4", b"DATA", False)],
        password="MaskZipPassword#77",
    )
    r_pf_zip_m = _call_mcp(
        client,
        tok,
        "tg115_parse_file",
        {
            "file_name": "PrivateTitleFile.zip",
            "content_base64": base64.b64encode(enc_zip_m).decode("ascii"),
            "archive_password": "MaskZipPassword#77",
            "folder_strategy": "always",
        },
    )
    assert r_pf_zip_m["isError"] is False
    assert r_pf_zip_m["structuredContent"]["file_name"] == "[MASKED_FILE]"
    assert r_pf_zip_m["structuredContent"]["archive_report"]["password_used"] is True
    assert "MaskZipPassword#77" not in json.dumps(r_pf_zip_m, ensure_ascii=False)
    _assert_clean("tg115_parse_file(zip)", r_pf_zip_m)

    # 3b) tg115_submit_file_download masked (both dry_run=True and dry_run=False)
    r_sub_dry_m = _call_mcp(
        client,
        tok,
        "tg115_submit_file_download",
        {
            "file_name": "PrivateTitleFile.txt",
            "content_text": f"{M1}\n{M2}\n",
            "custom_folder_name": "PrivateCustomDir",
            "dry_run": True,
        },
    )
    assert r_sub_dry_m["isError"] is False
    assert r_sub_dry_m["structuredContent"]["file_name"] == "[MASKED_FILE]"
    assert r_sub_dry_m["structuredContent"]["resolved_folder_name"] == "[MASKED_FOLDER]"
    _assert_clean("tg115_submit_file_download(dry_run)", r_sub_dry_m)

    with patch("app.web.services.download_executor.submit"):
        r_sub_real_m = _call_mcp(
            client,
            tok,
            "tg115_submit_file_download",
            {
                "file_name": "PrivateTitleFile.txt",
                "content_text": f"{M1}\n{M2}\n",
                "custom_folder_name": "PrivateCustomDir",
                "notify_tg": False,
            },
        )
    assert r_sub_real_m["isError"] is False
    assert r_sub_real_m["structuredContent"]["target_display_path"] == "/[MASKED_PATH]"
    _assert_clean("tg115_submit_file_download(real)", r_sub_real_m)

    # 3c) tg115_get_cloud_extract_progress masked (active & by extract_id)
    r_ce_act_m = _call_mcp(client, tok, "tg115_get_cloud_extract_progress", {})
    assert r_ce_act_m["isError"] is False
    assert r_ce_act_m["structuredContent"]["task"]["archive_name"] == "[MASKED_ARCHIVE]"
    assert r_ce_act_m["structuredContent"]["task"]["pick_code"] == "[MASKED_PC]"
    _assert_clean("tg115_get_cloud_extract_progress(active)", r_ce_act_m)

    with patch("app.core.cloud_extract_115._build_p115_client", return_value=mock_p115):
        r_ce_id_m = _call_mcp(client, tok, "tg115_get_cloud_extract_progress", {"extract_id": "ext_9988"})
    assert r_ce_id_m["isError"] is False
    assert r_ce_id_m["structuredContent"]["active"]["archive_name"] == "[MASKED_ARCHIVE]"
    _assert_clean("tg115_get_cloud_extract_progress(extract_id)", r_ce_id_m)

    # 3d) tg115_get_live_task masked
    r_lt_m = _call_mcp(client, tok, "tg115_get_live_task", {"task_id": "dl_live_mcp_01"})
    assert r_lt_m["isError"] is False
    assert r_lt_m["structuredContent"]["title"] == "[MASKED_TASK]"
    assert r_lt_m["structuredContent"]["save_path"] == "/[MASKED_PATH]"
    assert r_lt_m["structuredContent"]["items"][0]["name"] == "[MASKED_ITEM]"
    assert r_lt_m["structuredContent"]["items"][0]["link"] == "magnet:?xt=urn:btih:[MASKED]"
    _assert_clean("tg115_get_live_task", r_lt_m)


# ── 4. Web REST API Parity (`/api/v1/files/parse` & `/api/v1/files/submit`) ─

def test_04_web_files_parse_and_submit_archive_and_folder_strategy_parity(parity_env):
    client = parity_env["client"]
    whdr = parity_env["web_headers"]
    from app.utils.operation_log import list_recent_operations

    web_pwd = "WebZipSecret_2026!"
    zip_bytes = _build_encrypted_zip_bytes(
        [
            ("single.txt", f"{M1}\n".encode("utf-8"), True),
            ("trailer.mp4", b"FAKE_MP4", False),
        ],
        password=web_pwd,
    )

    # 1) POST /api/v1/files/parse with archive_password + folder_strategy=always
    r_parse = client.post(
        "/api/v1/files/parse",
        files={"file": ("WebPack.zip", zip_bytes, "application/zip")},
        data={"archive_password": web_pwd, "folder_strategy": "always"},
        headers=whdr,
    )
    assert r_parse.status_code == 200
    pdata = r_parse.json()
    assert pdata["doc_kind"] == "ARCHIVE(ZIP)"
    assert pdata["link_count"] == 1
    assert pdata["folder_strategy"] == "always"
    assert pdata["resolved_save_path"] == "/SecretVault/Movies"
    assert pdata["resolved_folder_name"].startswith("WebPack_")
    assert pdata["folder_source"] == "auto_from_filename"
    assert pdata["target_display_path"] == f"/SecretVault/Movies/{pdata['resolved_folder_name']}"
    assert pdata["archive_report"] == {
        "archive_format": "zip",
        "parsed_file_count": 1,
        "skipped_non_text_count": 1,
        "skipped_nested_archive_count": 0,
        "password_used": True,
        "warnings": [],
    }
    assert web_pwd not in r_parse.text

    # 2) POST /api/v1/files/parse with invalid folder_strategy -> HTTP 400
    r_bad = client.post(
        "/api/v1/files/parse",
        files={"file": ("WebPack.zip", zip_bytes, "application/zip")},
        data={"folder_strategy": "invalid_mode"},
        headers=whdr,
    )
    assert r_bad.status_code == 400

    # 3) POST /api/v1/files/submit with archive_password + folder_strategy=always (single link creates subfolder!)
    with patch("app.web.services.download_executor.submit") as mock_sub:
        r_sub = client.post(
            "/api/v1/files/submit",
            files={"file": ("WebPack.zip", zip_bytes, "application/zip")},
            data={
                "archive_password": web_pwd,
                "folder_strategy": "always",
                "notify_tg": "false",
            },
            headers=whdr,
        )
        assert r_sub.status_code == 200
        sdata = r_sub.json()
        assert sdata["ok"] is True
        assert sdata["accepted_count"] == 1
        assert sdata["doc_kind"] == "ARCHIVE(ZIP)"
        assert sdata["folder_strategy"] == "always"
        assert sdata["resolved_folder_name"].startswith("WebPack_")
        assert sdata["target_display_path"] == f"/SecretVault/Movies/{sdata['resolved_folder_name']}"
        assert sdata["archive_report"]["password_used"] is True
        mock_sub.assert_called_once()
        assert mock_sub.call_args.kwargs.get("force_subfolder") is True

    # Ensure password never entered operation audit logs
    ops_text = json.dumps(list_recent_operations(limit=50), ensure_ascii=False)
    assert web_pwd not in ops_text

    # 4) POST /api/v1/files/submit with folder_strategy=none on multi-link .tar.gz -> NO subfolder
    tgz_bytes = _build_tar_gz_bytes([("many.txt", f"{M1}\n{M2}\n".encode("utf-8"))])
    with patch("app.web.services.download_executor.submit") as mock_sub2:
        r_sub_none = client.post(
            "/api/v1/files/submit",
            files={"file": ("MultiTar.tar.gz", tgz_bytes, "application/gzip")},
            data={"folder_strategy": "none", "notify_tg": "false"},
            headers=whdr,
        )
        assert r_sub_none.status_code == 200
        sn = r_sub_none.json()
        assert sn["accepted_count"] == 2
        assert sn["resolved_folder_name"] == ""
        assert sn["folder_source"] == "none_disabled"
        assert sn["target_display_path"] == "/SecretVault/Movies"
        mock_sub2.assert_called_once()
        assert mock_sub2.call_args.args[4] == ""
