# -*- coding: utf-8 -*-
"""
Safe archive pre-checker, smart password guesser, selective whitelist extractor, and link deduplicator.

Security guarantees:
- Strictly rejects archives >= 100MB before extraction.
- Reads archive directory metadata first and ONLY extracts whitelisted text/document members.
- NEVER calls extractall(), NEVER extracts video/binary/nested-archive files, NEVER writes archive
  member paths to disk (immune to Zip-Slip and symlinks).
- Enforces streaming per-member (10MB), cumulative total (50MB), file count (500), and timeout (30s)
  guards to defeat Zip Bombs even when archive headers forge uncompressed sizes.
"""

from collections import Counter
from dataclasses import dataclass, field
import bz2
import gzip
import io
import lzma
import os
import re
import select
import shutil
import signal
import stat
import subprocess
import tarfile
import threading
import time
import zipfile
import zlib
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import py7zr
import rarfile

from app.utils.file_link_parser import (
    _deduplicate_pairs,
    decode_text_bytes,
    extract_links_from_html_content,
    extract_links_from_txt_content,
    is_supported_link_document,
    parse_document_links,
    preflight_zip_central_directory,
)

# Size, count, and time guardrails
MAX_ARCHIVE_SIZE_BYTES = 100 * 1024 * 1024       # Strict < 100MB
MAX_SINGLE_MEMBER_BYTES = 10 * 1024 * 1024       # 10MB per extracted member
MAX_TOTAL_EXTRACTED_BYTES = 50 * 1024 * 1024     # 50MB cumulative extracted bytes per archive
MAX_PARSED_FILES = 500                           # Max whitelisted files parsed per archive
MAX_ZIP_SCAN_ENTRIES = 10000                     # Max total ZIP/archive entries scanned (dirs + skipped + files)
MAX_ZIP_CD_BYTES = 16 * 1024 * 1024              # Max ZIP central directory bytes allowed in preflight
MAX_ARCHIVE_SCAN_ENTRIES = MAX_ZIP_SCAN_ENTRIES
MAX_PARSE_TIMEOUT_SEC = 30.0                     # Max parse duration per archive
MAX_PASSWORD_CANDIDATES = 20                     # Max password attempts per archive
UNENCRYPTED_PASSWORD_SCAN_BYTES = 32 * 1024      # Scan up to 32KB per plain text file for password hints
UNENCRYPTED_PASSWORD_SCAN_FILES = 20             # Scan up to 20 plain text files for password hints
STREAM_CHUNK_BYTES = 64 * 1024
SOLID_7Z_MAX_PREFIX_BYTES = 100 * 1024 * 1024    # Max uncompressed non-whitelist bytes preceding a solid 7z target
MAX_TAR_SCAN_ENTRIES = 5000                      # Max entries scanned in a TAR stream
RAR_PASSWORD_GUESS_BUDGET_SEC = 10.0             # Dedicated time budget for RAR password guessing loop
RAR5_HIGH_KDF_THRESHOLD = 18                     # RAR5 PBKDF2 shift (>18 => >262k iters/guess)
RAR5_HIGH_KDF_MAX_CANDIDATES = 3                 # Reduced candidate cap for expensive RAR5 KDFs

# Supported archive extensions (compound extensions checked first!)
SUPPORTED_ARCHIVE_COMPOUND_EXTS = (".tar.gz", ".tar.bz2", ".tar.xz")
SUPPORTED_ARCHIVE_SIMPLE_EXTS = (".zip", ".rar", ".7z", ".tar", ".tgz", ".tbz2", ".txz")
SUPPORTED_ARCHIVE_EXTENSIONS = SUPPORTED_ARCHIVE_COMPOUND_EXTS + SUPPORTED_ARCHIVE_SIMPLE_EXTS

SUPPORTED_ARCHIVE_MIMES = frozenset({
    "application/zip",
    "application/x-zip-compressed",
    "application/x-rar-compressed",
    "application/vnd.rar",
    "application/x-7z-compressed",
    "application/x-tar",
    "application/gzip",
    "application/x-gzip",
    "application/x-bzip2",
    "application/x-xz",
})

# Inner file extraction whitelist
ARCHIVE_ALLOWED_TEXT_EXTENSIONS = frozenset({
    ".txt", ".md", ".markdown", ".csv", ".tsv", ".html", ".htm", ".xhtml",
    ".log", ".nfo", ".json", ".xml", ".url", ".m3u", ".m3u8",
    ".ini", ".conf", ".cfg", ".yaml", ".yml",
    ".srt", ".ass", ".vtt", ".ed2k", ".magnet",
})
ARCHIVE_ALLOWED_DOC_EXTENSIONS = frozenset({".xlsx", ".xlsm", ".xls", ".torrent"})
ARCHIVE_ALLOWED_INNER_EXTENSIONS = ARCHIVE_ALLOWED_TEXT_EXTENSIONS | ARCHIVE_ALLOWED_DOC_EXTENSIONS

NESTED_ARCHIVE_COMPOUND_EXTS = (".tar.gz", ".tar.bz2", ".tar.xz")
NESTED_ARCHIVE_SIMPLE_EXTS = frozenset({
    ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".tgz", ".tbz2", ".txz",
})

_IGNORED_BASENAMES = frozenset({".ds_store", "thumbs.db", "desktop.ini"})

# File extensions that must NEVER be mistaken for domain passwords
EXCLUDED_DOMAIN_FILE_EXTENSIONS = frozenset({
    "txt", "md", "markdown", "csv", "tsv", "html", "htm", "xhtml", "log", "nfo",
    "json", "xml", "url", "m3u", "m3u8", "ini", "conf", "cfg", "yaml", "yml",
    "srt", "ass", "vtt", "ssa", "sub", "idx", "ed2k", "magnet",
    "xlsx", "xlsm", "xls", "torrent", "pdf", "doc", "docx", "ppt", "pptx", "rtf", "epub",
    "zip", "rar", "7z", "tar", "gz", "bz2", "xz", "tgz", "tbz2", "txz",
    "iso", "img", "dmg", "cab",
    "mp4", "mkv", "avi", "mov", "wmv", "flv", "webm", "ts", "m2ts", "rmvb", "mpg", "mpeg", "m4v", "3gp", "vob",
    "mp3", "flac", "wav", "aac", "ogg", "m4a", "wma", "opus",
    "jpg", "jpeg", "png", "gif", "webp", "bmp", "svg", "ico", "tiff", "psd", "heic",
    "exe", "dll", "msi", "apk", "ipa", "deb", "rpm", "app", "pkg", "bin", "so", "dylib",
    "py", "pyc", "js", "jsx", "tsx", "cjs", "mjs", "css", "scss", "less", "php",
    "java", "class", "jar", "go", "rs", "c", "cpp", "h", "hpp", "cs", "rb", "pl", "lua",
    "sh", "bash", "zsh", "bat", "cmd", "ps1", "vbs",
    "db", "sqlite", "sql", "bak", "tmp", "part", "crdownload",
})

_TRIVIAL_NON_PASSWORDS = frozenset({"无", "没有", "为空", "无密码", "none", "null", "n/a", "-"})

_PAIRED_WRAPPERS = {
    "「": "」",
    "『": "』",
    "【": "】",
    "[": "]",
    "(": ")",
    "（": "）",
    '"': '"',
    "'": "'",
    "`": "`",
    "“": "”",
    "‘": "’",
    "<": ">",
    "《": "》",
}

_KEYWORD_PREFIX_RE = re.compile(
    r"(?<![A-Za-z0-9_])"
    r"(?:解压密码|解压码|提取码|压缩密码|密码|password|passwd|pwd)"
    r"(?:\s*(?:[:：=]|为|是)\s*|\s+)",
    re.IGNORECASE,
)

# Stop unquoted password tokens at whitespace or Chinese punctuation / bracket boundaries
_UNQUOTED_TOKEN_RE = re.compile(r"[^\s，。、；！？【】（）《》「」『』“”‘’：]+")

_URL_HOST_RE = re.compile(
    r"https?://([a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+)",
    re.IGNORECASE,
)

_BARE_DOMAIN_RE = re.compile(
    r"(?<![a-zA-Z0-9@._/-])"
    r"([a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    r"(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)+)"
    r"(?![a-zA-Z0-9._-])"
)

_RAR_TOOL_LOCK = threading.Lock()
_RAR_TOOL_CONFIGURED = False
_RAR_ACTIVE_TOOL: Optional[str] = None


@dataclass
class ArchiveParseResult:
    """Structured result of safe archive inspection, optional unlocking, and link extraction."""

    archive_format: str = "unknown"
    total_entries: int = 0
    parsed_files: List[str] = field(default_factory=list)
    parsed_file_count: int = 0
    skipped_non_text_count: int = 0
    skipped_ext_summary: List[Tuple[str, int]] = field(default_factory=list)
    nested_archives: List[str] = field(default_factory=list)
    skipped_oversize: List[str] = field(default_factory=list)
    encrypted_entry_count: int = 0
    header_encrypted: bool = False
    unlocked_by_password: bool = False
    password_source_hint: str = ""
    password_tried_count: int = 0
    failed_encrypted_files: List[str] = field(default_factory=list)
    raw_link_count: int = 0
    dedup_removed_count: int = 0
    links: List[Tuple[str, str]] = field(default_factory=list)
    truncated_reason: str = ""
    error_message: str = ""


class _MemberOversizeError(Exception):
    pass


class _TotalLimitError(Exception):
    pass


class _TimeoutLimitError(Exception):
    pass


class _WrongPasswordError(Exception):
    pass


class _PasswordGuessTimeoutError(Exception):
    pass


class _ExtractionGuard:
    """Tracks cumulative bytes, parsed file counts, scanned entries, and wall-clock deadline across an archive."""

    def __init__(
        self,
        *,
        max_single_bytes: int = MAX_SINGLE_MEMBER_BYTES,
        max_total_bytes: int = MAX_TOTAL_EXTRACTED_BYTES,
        max_parsed_files: int = MAX_PARSED_FILES,
        max_scan_entries: int = MAX_ARCHIVE_SCAN_ENTRIES,
        timeout_sec: float = MAX_PARSE_TIMEOUT_SEC,
    ):
        self.max_single_bytes = max(1, int(max_single_bytes))
        self.max_total_bytes = max(1, int(max_total_bytes))
        self.max_parsed_files = max(1, int(max_parsed_files))
        self.max_scan_entries = max(1, int(max_scan_entries))
        self.timeout_sec = max(0.1, float(timeout_sec))
        self.deadline = time.monotonic() + self.timeout_sec
        self.total_bytes = 0
        self.parsed_count = 0
        self.scanned_entries = 0
        self.truncated_reason = ""

    def check_time(self) -> None:
        if time.monotonic() > self.deadline:
            self.truncated_reason = "timeout"
            raise _TimeoutLimitError("压缩包解析超时")

    def count_scanned_entry(self) -> bool:
        self.check_time()
        self.scanned_entries += 1
        if self.scanned_entries > self.max_scan_entries:
            self.truncated_reason = "entry_count_limit"
            return False
        return True

    def remaining_time(self) -> float:
        return max(0.05, self.deadline - time.monotonic())

    def check_file_quota(self) -> bool:
        if self.parsed_count >= self.max_parsed_files:
            self.truncated_reason = "file_count_limit"
            return False
        return True

    def account_bytes(self, member_bytes_so_far: int, chunk_len: int) -> int:
        self.check_time()
        new_member = member_bytes_so_far + chunk_len
        if new_member > self.max_single_bytes:
            raise _MemberOversizeError()
        if self.total_bytes + chunk_len > self.max_total_bytes:
            self.truncated_reason = "total_bytes_limit"
            raise _TotalLimitError()
        self.total_bytes += chunk_len
        return new_member


def _read_stream_bounded(stream, guard: _ExtractionGuard) -> bytes:
    """Stream-read a member file-like object with strict single-member, total-bytes, and timeout limits."""
    buf = bytearray()
    member_bytes = 0
    while True:
        guard.check_time()
        chunk = stream.read(STREAM_CHUNK_BYTES)
        if not chunk:
            break
        member_bytes = guard.account_bytes(member_bytes, len(chunk))
        buf.extend(chunk)
    return bytes(buf)


def is_supported_archive_document(document) -> bool:
    """Return True if a Telegram Document is a supported archive (.zip/.rar/.7z/.tar/.tar.gz/.tgz/.tar.bz2/.tbz2/.tar.xz/.txz)."""
    if not document:
        return False
    if is_supported_link_document(document):
        return False
    fname = (getattr(document, "file_name", None) or "").strip().lower()
    mime = (getattr(document, "mime_type", None) or "").strip().lower()
    if any(fname.endswith(ext) for ext in SUPPORTED_ARCHIVE_EXTENSIONS):
        return True
    base = os.path.basename(fname)
    if base and "." in base and not base.startswith("."):
        return False
    return mime in SUPPORTED_ARCHIVE_MIMES


def get_archive_base_name(file_name: str) -> str:
    """Extract base archive name, properly stripping compound suffixes like .tar.gz / .tar.bz2 / .tar.xz."""
    raw = os.path.basename((file_name or "archive").strip())
    low = raw.lower()
    for ext in SUPPORTED_ARCHIVE_EXTENSIONS:
        if low.endswith(ext):
            stripped = raw[: -len(ext)].rstrip(" .")
            return stripped or "archive"
    base, _ = os.path.splitext(raw)
    return base.strip() or "archive"


def detect_archive_format(file_path: str, file_name: str = "") -> Optional[str]:
    """Identify archive format ('zip' | 'rar' | '7z' | 'tar') via magic bytes with filename fallback."""
    head = b""
    try:
        with open(file_path, "rb") as f:
            head = f.read(512)
    except OSError:
        return None

    if len(head) >= 4 and head[:4] in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
        return "zip"
    if head.startswith(b"Rar!\x1a\x07\x01\x00") or head.startswith(b"Rar!\x1a\x07\x00"):
        return "rar"
    if head.startswith(b"7z\xbc\xaf\x27\x1c"):
        return "7z"
    if head.startswith((b"\x1f\x8b", b"BZh", b"\xfd7zXZ\x00")):
        return "tar"
    if len(head) >= 263 and head[257:262] == b"ustar":
        return "tar"

    # Fallback by extension / stdlib sniffers
    low = (file_name or os.path.basename(file_path) or "").strip().lower()
    if low.endswith(".zip"):
        return "zip"
    if low.endswith(".rar"):
        return "rar"
    if low.endswith(".7z"):
        return "7z"
    if any(low.endswith(ext) for ext in (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz")):
        return "tar"
    try:
        if zipfile.is_zipfile(file_path):
            return "zip"
    except Exception:
        pass
    try:
        if tarfile.is_tarfile(file_path):
            return "tar"
    except Exception:
        pass
    return None


def _decode_zip_filename(info: zipfile.ZipInfo) -> str:
    """Repair Windows GBK/CP437 mojibake filenames in ZIP entries lacking UTF-8 flag bit 0x800."""
    name = info.filename
    if info.flag_bits & 0x800:
        return name
    try:
        raw = name.encode("cp437")
    except UnicodeEncodeError:
        return name
    for enc in ("utf-8", "gb18030", "gbk", "big5", "shift_jis"):
        try:
            decoded = raw.decode(enc)
            return decoded
        except UnicodeDecodeError:
            continue
    return name


def _sanitize_member_display_name(raw_name: str) -> str:
    """Produce a safe logical display path (strips drive letters, leading slashes, '.' and '..' segments)."""
    norm = str(raw_name or "").replace("\\", "/").strip()
    if len(norm) >= 2 and norm[1] == ":" and norm[0].isalpha():
        norm = norm[2:]
    parts = [seg for seg in norm.split("/") if seg and seg not in (".", "..")]
    return "/".join(parts)


def _is_ignored_metadata_entry(display_name: str) -> bool:
    if not display_name:
        return True
    parts = [p for p in display_name.split("/") if p]
    if not parts:
        return True
    for seg in parts:
        if seg == "__MACOSX":
            return True
    base = parts[-1]
    if base.startswith("._") or base.lower() in _IGNORED_BASENAMES:
        return True
    return False


def _classify_inner_extension(display_name: str) -> Tuple[str, str]:
    """
    Classify a sanitized member filename.
    Returns (category, ext_label) where category is 'nested_archive' | 'whitelist' | 'non_text'.
    """
    base = os.path.basename(display_name).lower()
    for cext in NESTED_ARCHIVE_COMPOUND_EXTS:
        if base.endswith(cext):
            return "nested_archive", cext
    _, ext = os.path.splitext(base)
    if ext in NESTED_ARCHIVE_SIMPLE_EXTS:
        return "nested_archive", ext
    if ext in ARCHIVE_ALLOWED_INNER_EXTENSIONS:
        return "whitelist", ext
    return "non_text", ext or "(无后缀)"


def _is_valid_domain_candidate(host: str) -> bool:
    if not host or "." not in host or len(host) > 253:
        return False
    labels = host.split(".")
    if len(labels) < 2:
        return False
    for lbl in labels:
        if not lbl or len(lbl) > 63 or lbl.startswith("-") or lbl.endswith("-"):
            return False
    tld = labels[-1].lower()
    if not tld.isalpha() or len(tld) < 2 or len(tld) > 24:
        return False
    if tld in EXCLUDED_DOMAIN_FILE_EXTENSIONS:
        return False
    return True


def _extract_keyword_passwords_from_text(text: str) -> List[str]:
    """Priority 1: extract password tokens immediately following Chinese/English password keywords."""
    if not text:
        return []
    found: List[str] = []
    for match in _KEYWORD_PREFIX_RE.finditer(text):
        rest = text[match.end():]
        if not rest:
            continue
        candidate = ""
        first_ch = rest[0]
        if first_ch in _PAIRED_WRAPPERS:
            close_ch = _PAIRED_WRAPPERS[first_ch]
            end_idx = rest.find(close_ch, 1)
            if end_idx != -1 and end_idx <= 128 and "\n" not in rest[1:end_idx] and "\r" not in rest[1:end_idx]:
                candidate = rest[1:end_idx].strip()
        if not candidate:
            tok_m = _UNQUOTED_TOKEN_RE.match(rest)
            if not tok_m:
                continue
            token = tok_m.group(0).strip()
            # Unwrap paired wrappers if present at start/end
            while len(token) >= 2 and token[0] in _PAIRED_WRAPPERS and token[-1] == _PAIRED_WRAPPERS[token[0]]:
                token = token[1:-1].strip()
            # Strip trailing sentence punctuation ('.', ',', ';') while preserving internal dots like www.example.com
            token = token.rstrip(".,;")
            # Unwrap again in case paired quotes sat right before trailing period, e.g. "abc".
            while len(token) >= 2 and token[0] in _PAIRED_WRAPPERS and token[-1] == _PAIRED_WRAPPERS[token[0]]:
                token = token[1:-1].strip()
            candidate = token

        if candidate and len(candidate) <= 128 and candidate.lower() not in _TRIVIAL_NON_PASSWORDS:
            found.append(candidate)
    return found


def _extract_domain_passwords_from_text(text: str) -> List[str]:
    """Priority 2: extract valid hostnames/domains (URLs and bare domains), filtering file extensions & numeric versions."""
    if not text:
        return []
    raw_hosts: List[str] = []
    for m in _URL_HOST_RE.finditer(text):
        raw_hosts.append(m.group(1))
    for m in _BARE_DOMAIN_RE.finditer(text):
        raw_hosts.append(m.group(1))

    candidates: List[str] = []
    for host in raw_hosts:
        host = host.strip(".")
        if not _is_valid_domain_candidate(host):
            continue
        variants = [host]
        low = host.lower()
        if low != host:
            variants.append(low)
        if low.startswith("www.") and len(host.split(".")) >= 3:
            bare = host[4:]
            if _is_valid_domain_candidate(bare):
                variants.append(bare)
                bare_low = bare.lower()
                if bare_low != bare:
                    variants.append(bare_low)
        candidates.extend(variants)
    return candidates


def _extract_password_candidates_with_meta(
    sources: Sequence[Tuple[str, str]],
    *,
    max_candidates: int = MAX_PASSWORD_CANDIDATES,
) -> List[Tuple[str, str]]:
    """
    Build prioritized, deduplicated [(password, source_hint), ...] up to `max_candidates`.
    Priority 1 (explicit keyword passwords across all sources) always precedes Priority 2 (domains).
    """
    cap = max(0, int(max_candidates))
    if cap == 0:
        return []

    seen = set()
    ordered: List[Tuple[str, str]] = []

    def _add(pwd: str, hint: str) -> bool:
        if not pwd or pwd in seen:
            return False
        seen.add(pwd)
        ordered.append((pwd, hint))
        return len(ordered) >= cap

    # Priority 0: explicit user-provided password candidates (preserved verbatim before auto-guessing)
    for src_label, text in sources:
        if src_label == "__explicit_password__" and text:
            if _add(text, "用户输入密码"):
                return ordered

    # Priority 1: keyword-followed passwords
    for src_label, text in sources:
        if not text or src_label == "__explicit_password__":
            continue
        hint = f"{src_label}密码" if src_label else "关键字密码"
        for pwd in _extract_keyword_passwords_from_text(text):
            if _add(pwd, hint):
                return ordered

    # Priority 2: URL hosts & bare domains
    for src_label, text in sources:
        if not text or src_label == "__explicit_password__":
            continue
        hint = f"{src_label}域名" if src_label else "文本域名"
        for dom in _extract_domain_passwords_from_text(text):
            if _add(dom, hint):
                return ordered

    return ordered


def extract_password_candidates(
    texts: Iterable[str],
    *,
    max_candidates: int = MAX_PASSWORD_CANDIDATES,
) -> List[str]:
    """
    Extract up to `max_candidates` deduplicated password candidates from free texts.

    Order:
      1. Keyword-followed passwords (`解压密码/解压码/提取码/压缩密码/密码/password/passwd/pwd`),
         preserving internal domain dots while cutting cleanly at whitespace, Chinese punctuation,
         or trailing sentence periods.
      2. Valid URL hostnames and bare domains (strictly excluding common file extensions & numeric IPs/versions),
         emitting both `www.domain.tld` and `domain.tld` for `www.` domains.
    """
    sources = [("", str(t)) for t in (texts or []) if t]
    return [pwd for pwd, _ in _extract_password_candidates_with_meta(sources, max_candidates=max_candidates)]


def _parse_inner_member_bytes(
    display_name: str,
    raw_bytes: bytes,
    guard: Optional[_ExtractionGuard] = None,
) -> Tuple[List[Tuple[str, str]], Optional[str]]:
    """
    Parse links from an extracted whitelisted member, forwarding outer time/byte budgets to nested parsers.
    Returns (pairs, decoded_plain_text_snippet_or_None).
    """
    _, ext = os.path.splitext(display_name.lower())
    text_snippet: Optional[str] = None

    if ext in ARCHIVE_ALLOWED_DOC_EXTENSIONS or ext in (".txt", ".csv", ".html", ".htm"):
        parse_kwargs = {}
        if guard is not None:
            parse_kwargs["deadline"] = guard.deadline
            parse_kwargs["max_total_bytes"] = max(1, guard.max_total_bytes - guard.total_bytes)
        try:
            pairs, _, _ = parse_document_links(display_name, raw_bytes, **parse_kwargs)
        except UnicodeDecodeError:
            pairs = []
        if ext in (".txt", ".csv", ".html", ".htm"):
            text_snippet = decode_text_bytes(raw_bytes[:UNENCRYPTED_PASSWORD_SCAN_BYTES])
        return pairs, text_snippet

    # Other whitelisted plain-text extensions (.md, .log, .nfo, .json, .xml, .url, .m3u, .ini, .yaml, .srt, ...)
    text = decode_text_bytes(raw_bytes)
    if text is None:
        return [], None
    text_snippet = text[:UNENCRYPTED_PASSWORD_SCAN_BYTES]
    if ext == ".xhtml":
        pairs, _ = extract_links_from_html_content(text)
    else:
        pairs, _ = extract_links_from_txt_content(text)
    return pairs, text_snippet


def _find_7z_binary() -> Optional[str]:
    for name in ("7zz", "7z"):
        found = shutil.which(name)
        if found:
            return found
        for prefix in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"):
            cand = os.path.join(prefix, name)
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                return cand
    return None


def _sync_rarfile_tmp_dir() -> None:
    """Point rarfile.HACK_TMP_DIR to init.TEMP when available so temporary split files stay isolated."""
    try:
        import init as _init

        tmp_dir = getattr(_init, "TEMP", None)
        if tmp_dir:
            os.makedirs(tmp_dir, exist_ok=True)
            rarfile.HACK_TMP_DIR = tmp_dir
    except Exception:
        pass


def configure_rarfile_backend(*, force: bool = False) -> Optional[str]:
    """Auto-detect and configure the best available extraction backend for rarfile (RAR4/RAR5 + password)."""
    global _RAR_TOOL_CONFIGURED, _RAR_ACTIVE_TOOL
    _sync_rarfile_tmp_dir()
    with _RAR_TOOL_LOCK:
        if _RAR_TOOL_CONFIGURED and not force:
            return _RAR_ACTIVE_TOOL

        def _which_any(cmd: str) -> Optional[str]:
            p = shutil.which(cmd)
            if p:
                return p
            for prefix in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"):
                cand = os.path.join(prefix, cmd)
                if os.path.isfile(cand) and os.access(cand, os.X_OK):
                    return cand
            return None

        tool_paths = {
            "unrar": _which_any("unrar"),
            "7zz": _which_any("7zz"),
            "7z": _which_any("7z"),
            "unar": _which_any("unar"),
            "bsdtar": _which_any("bsdtar"),
        }
        if tool_paths["unrar"]:
            rarfile.UNRAR_TOOL = tool_paths["unrar"]
        if tool_paths["7zz"]:
            rarfile.SEVENZIP2_TOOL = tool_paths["7zz"]
        if tool_paths["7z"]:
            rarfile.SEVENZIP_TOOL = tool_paths["7z"]
        if tool_paths["unar"]:
            rarfile.UNAR_TOOL = tool_paths["unar"]
        if tool_paths["bsdtar"]:
            rarfile.BSDTAR_TOOL = tool_paths["bsdtar"]

        def _sevenzip_has_rar_codec(binary_path: str) -> bool:
            """Check whether 7z/7zz actually includes RAR decompression codecs (Debian DFSG builds strip them)."""
            try:
                out = subprocess.run(
                    [binary_path, "i"],
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                ).stdout
            except Exception:
                return False
            in_codecs = False
            for line in (out or "").splitlines():
                stripped = line.strip()
                if stripped.lower().startswith("codecs:"):
                    in_codecs = True
                    continue
                if in_codecs and stripped.lower().startswith("hashers:"):
                    break
                if in_codecs and "rar" in stripped.lower():
                    return True
            return False

        # Try tools in descending order of RAR5 + password reliability:
        # 1. unrar (official gold standard)
        # 2. unar (open-source XADMaster RAR4/RAR5, works even on Debian DFSG without non-free codecs)
        # 3. 7zz / 7z (only when compiled with RAR codecs; Debian DFSG 7zip strips RAR decoders)
        # 4. bsdtar (fallback)
        order = [
            ("unrar", {"unrar": True, "sevenzip2": False, "sevenzip": False, "unar": False, "bsdtar": False}),
            ("unar", {"unrar": False, "sevenzip2": False, "sevenzip": False, "unar": True, "bsdtar": False}),
            ("7zz", {"unrar": False, "sevenzip2": True, "sevenzip": False, "unar": False, "bsdtar": False}),
            ("7z", {"unrar": False, "sevenzip2": False, "sevenzip": True, "unar": False, "bsdtar": False}),
            ("bsdtar", {"unrar": False, "sevenzip2": False, "sevenzip": False, "unar": False, "bsdtar": True}),
        ]
        chosen: Optional[str] = None
        for name, flags in order:
            tool_bin = tool_paths.get(name)
            if not tool_bin:
                continue
            if name in ("7zz", "7z") and not _sevenzip_has_rar_codec(tool_bin):
                continue
            try:
                rarfile.tool_setup(force=True, **flags)
                chosen = name
                break
            except Exception:
                continue

        if chosen is None:
            try:
                rarfile.tool_setup(force=True)
                chosen = "auto"
            except Exception:
                chosen = None

        _RAR_TOOL_CONFIGURED = True
        _RAR_ACTIVE_TOOL = chosen
        return chosen


_SEVENZ_STDERR_MAX_BYTES = 8192                  # Cap 7z CLI stderr buffer while draining full pipe


def _kill_process_tree(proc: subprocess.Popen) -> None:
    try:
        pgid = os.getpgid(proc.pid)
        if pgid == proc.pid and pgid != os.getpgrp():
            os.killpg(pgid, signal.SIGKILL)
        else:
            proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        proc.wait(timeout=2.0)
    except Exception:
        pass


def _extract_single_member_via_7z(
    archive_path: str,
    raw_member_name: str,
    password: str,
    guard: _ExtractionGuard,
) -> bytes:
    """
    Stream-extract a single archive member to memory via 7zz/7z `-so` (used for AES-256 ZIPs
    not supported by Python's stdlib zipfile). Disables wildcards (`-spd`), strips password
    control characters, drains both stdout & stderr concurrently to prevent pipe deadlocks,
    enforces byte/time limits, and cleans up pipes & process group in `finally`.
    """
    tool = _find_7z_binary()
    if not tool:
        raise NotImplementedError("未找到 7zz/7z 工具，无法解压 AES 加密 ZIP 成员")

    guard.check_time()
    safe_password = str(password or "").replace("\x00", "").replace("\r", "").replace("\n", "")
    cmd = [
        tool,
        "x",
        "-so",
        "-spd",
        "-bb0",
        "-bd",
        "-y",
        f"-p{safe_password}",
        "--",
        archive_path,
        raw_member_name,
    ]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    buf = bytearray()
    stderr_buf = bytearray()
    member_bytes = 0
    try:
        assert proc.stdout is not None and proc.stderr is not None
        stdout_fd = proc.stdout.fileno()
        stderr_fd = proc.stderr.fileno()
        open_fds = [stdout_fd, stderr_fd]

        while open_fds:
            rem = guard.deadline - time.monotonic()
            if rem <= 0:
                guard.truncated_reason = "timeout"
                _kill_process_tree(proc)
                raise _TimeoutLimitError("7z 提取超时")
            ready, _, _ = select.select(open_fds, [], [], max(0.01, min(0.25, rem)))
            if not ready:
                if proc.poll() is not None:
                    r2, _, _ = select.select(open_fds, [], [], 0)
                    if not r2:
                        break
                    ready = r2
                else:
                    continue

            for fd in ready:
                chunk = os.read(fd, STREAM_CHUNK_BYTES)
                if not chunk:
                    open_fds.remove(fd)
                    continue
                if fd == stdout_fd:
                    member_bytes = guard.account_bytes(member_bytes, len(chunk))
                    buf.extend(chunk)
                else:
                    if len(stderr_buf) < _SEVENZ_STDERR_MAX_BYTES:
                        need = _SEVENZ_STDERR_MAX_BYTES - len(stderr_buf)
                        stderr_buf.extend(chunk[:need])

        try:
            rc = proc.wait(timeout=min(2.0, guard.remaining_time()))
        except subprocess.TimeoutExpired:
            guard.truncated_reason = "timeout"
            _kill_process_tree(proc)
            raise _TimeoutLimitError("7z 退出超时")

        if rc != 0:
            err_text = bytes(stderr_buf).decode("utf-8", errors="ignore").lower()
            if any(tok in err_text for tok in ("wrong password", "data error", "crc", "cannot open encrypted")):
                raise _WrongPasswordError("wrong password")
            raise RuntimeError(f"7z 提取失败 (rc={rc}): {err_text[:120]}")
        return bytes(buf)
    except (_MemberOversizeError, _TotalLimitError, _TimeoutLimitError):
        _kill_process_tree(proc)
        raise
    finally:
        for pipe_obj in (getattr(proc, "stdout", None), getattr(proc, "stderr", None), getattr(proc, "stdin", None)):
            if pipe_obj is not None:
                try:
                    pipe_obj.close()
                except Exception:
                    pass
        if proc.poll() is None:
            _kill_process_tree(proc)


class _Bounded7zWriter(py7zr.io.Py7zIO):
    """In-memory py7zr member writer enforcing per-member size, total size, and deadline."""

    def __init__(self, filename: str, guard: _ExtractionGuard):
        self.filename = filename
        self.guard = guard
        self._buf = io.BytesIO()
        self._written = 0

    def write(self, s: bytes | bytearray) -> int:
        data = bytes(s)
        self._written = self.guard.account_bytes(self._written, len(data))
        return self._buf.write(data)

    def read(self, size: Optional[int] = None) -> bytes:
        return self._buf.read(size)

    def seek(self, offset: int, whence: int = 0) -> int:
        return self._buf.seek(offset, whence)

    def flush(self) -> None:
        self._buf.flush()

    def size(self) -> int:
        return self._written

    def getvalue(self) -> bytes:
        return self._buf.getvalue()


class _Bounded7zFactory(py7zr.io.WriterFactory):
    """Pure in-memory py7zr WriterFactory: zero disk writes, zero Zip-Slip risk."""

    def __init__(self, guard: _ExtractionGuard):
        self.guard = guard
        self.products: Dict[str, _Bounded7zWriter] = {}

    def create(self, filename: str) -> py7zr.io.Py7zIO:
        writer = _Bounded7zWriter(filename, self.guard)
        self.products[filename] = writer
        return writer


def _merge_password_sources(
    existing_candidates: List[Tuple[str, str]],
    new_sources: Sequence[Tuple[str, str]],
    *,
    max_candidates: int = MAX_PASSWORD_CANDIDATES,
) -> List[Tuple[str, str]]:
    """Append newly discovered candidates (from Stage 2 plain texts) without exceeding max_candidates."""
    if len(existing_candidates) >= max_candidates:
        return existing_candidates[:max_candidates]
    seen = {pwd for pwd, _ in existing_candidates}
    merged = list(existing_candidates)
    extra = _extract_password_candidates_with_meta(new_sources, max_candidates=max_candidates)
    for pwd, hint in extra:
        if pwd not in seen:
            seen.add(pwd)
            merged.append((pwd, hint))
            if len(merged) >= max_candidates:
                break
    return merged


def _record_skipped_ext(ext_counter: Counter, result: ArchiveParseResult) -> None:
    result.skipped_ext_summary = ext_counter.most_common(10)


def _finalize_links(result: ArchiveParseResult, raw_pairs: List[Tuple[str, str]]) -> ArchiveParseResult:
    result.parsed_file_count = len(result.parsed_files)
    result.raw_link_count = len(raw_pairs)
    unique_pairs = _deduplicate_pairs(raw_pairs)
    result.links = unique_pairs
    result.dedup_removed_count = max(0, result.raw_link_count - len(unique_pairs))
    return result


def _parse_zip_archive(
    file_path: str,
    stage1_sources: List[Tuple[str, str]],
    guard: _ExtractionGuard,
    result: ArchiveParseResult,
) -> ArchiveParseResult:
    ext_counter: Counter = Counter()
    raw_pairs: List[Tuple[str, str]] = []

    # 0. Strict fail-closed preflight walks actual PK\x01\x02 central directory records BEFORE ZipFile()
    ok_cd, total_cd_entries, _cd_size, reject_reason = preflight_zip_central_directory(
        file_path,
        max_entries=guard.max_scan_entries,
        max_cd_bytes=MAX_ZIP_CD_BYTES,
    )
    if not ok_cd:
        if reject_reason in ("entry_count_limit", "central_directory_size_limit"):
            guard.truncated_reason = reject_reason
            result.total_entries = total_cd_entries
            result.truncated_reason = reject_reason
            return _finalize_links(result, raw_pairs)
        result.error_message = f"ZIP 文件损坏或中央目录校验不通过（{reject_reason}），已拒绝解析"
        return result

    try:
        zf = zipfile.ZipFile(file_path, "r")
    except Exception as e:
        result.error_message = f"ZIP 文件损坏或格式不受支持：{e}"
        return result

    with zf:
        # Read archive comment into Stage 1 password pool
        if zf.comment:
            comment_text = decode_text_bytes(zf.comment)
            if comment_text:
                stage1_sources.append(("压缩包注释", comment_text))

        plain_entries: List[Tuple[zipfile.ZipInfo, str]] = []
        enc_entries: List[Tuple[zipfile.ZipInfo, str]] = []

        try:
            for info in zf.infolist():
                # 统一将所有成员（含目录、符号链接、元数据与跳过项）计入条目上限与时间预算
                if not guard.count_scanned_entry():
                    break
                if info.is_dir():
                    continue
                # Skip symlinks stored inside ZIP
                unix_mode = info.external_attr >> 16
                if unix_mode and stat.S_ISLNK(unix_mode):
                    continue

                decoded_name = _decode_zip_filename(info)
                display_name = _sanitize_member_display_name(decoded_name)
                if _is_ignored_metadata_entry(display_name):
                    continue

                result.total_entries += 1
                cat, ext_label = _classify_inner_extension(display_name)
                if cat == "nested_archive":
                    result.nested_archives.append(display_name)
                    continue
                if cat != "whitelist":
                    result.skipped_non_text_count += 1
                    ext_counter[ext_label] += 1
                    continue
                if info.file_size > guard.max_single_bytes:
                    result.skipped_oversize.append(display_name)
                    continue

                if info.flag_bits & 0x1:
                    enc_entries.append((info, display_name))
                else:
                    plain_entries.append((info, display_name))
        except _TimeoutLimitError:
            pass

        result.encrypted_entry_count = len(enc_entries)
        _record_skipped_ext(ext_counter, result)

        if not plain_entries and not enc_entries:
            result.truncated_reason = guard.truncated_reason
            return _finalize_links(result, raw_pairs)

        # Stage 2: read unencrypted whitelisted entries + harvest extra password hints
        stage2_sources: List[Tuple[str, str]] = []
        for info, display_name in plain_entries:
            if not guard.check_file_quota():
                break
            try:
                guard.check_time()
                with zf.open(info, "r") as stream:
                    raw_bytes = _read_stream_bounded(stream, guard)
            except _MemberOversizeError:
                result.skipped_oversize.append(display_name)
                continue
            except (_TotalLimitError, _TimeoutLimitError):
                break
            except Exception:
                continue

            guard.parsed_count += 1
            result.parsed_files.append(display_name)
            pairs, snippet = _parse_inner_member_bytes(display_name, raw_bytes, guard=guard)
            raw_pairs.extend(pairs)
            if snippet and len(stage2_sources) < UNENCRYPTED_PASSWORD_SCAN_FILES:
                stage2_sources.append(("包内未加密文本", snippet))

        # Stage 3: unlock encrypted whitelisted entries
        if enc_entries and not guard.truncated_reason:
            candidates = _extract_password_candidates_with_meta(stage1_sources, max_candidates=MAX_PASSWORD_CANDIDATES)
            if stage2_sources:
                candidates = _merge_password_sources(candidates, stage2_sources, max_candidates=MAX_PASSWORD_CANDIDATES)

            def _try_read_zip_enc(info: zipfile.ZipInfo, pwd_str: str) -> bytes:
                try:
                    with zf.open(info, "r", pwd=pwd_str.encode("utf-8")) as stream:
                        return _read_stream_bounded(stream, guard)
                except NotImplementedError:
                    # AES-256 encrypted ZIP (method 99) -> stream via 7zz/7z if available
                    return _extract_single_member_via_7z(file_path, info.filename, pwd_str, guard)
                except (RuntimeError, zlib.error, zipfile.BadZipFile) as e:
                    err_low = str(e).lower()
                    if any(k in err_low for k in ("password", "crc", "bad", "corrupt", "error -3", "invalid")):
                        raise _WrongPasswordError() from e
                    raise

            matched_pwd: Optional[str] = None
            first_info, first_display = enc_entries[0]
            first_bytes: Optional[bytes] = None
            first_oversize = False

            for pwd_str, hint in candidates:
                try:
                    guard.check_time()
                except _TimeoutLimitError:
                    break
                result.password_tried_count += 1
                saved_total = guard.total_bytes
                try:
                    first_bytes = _try_read_zip_enc(first_info, pwd_str)
                    matched_pwd = pwd_str
                    result.unlocked_by_password = True
                    result.password_source_hint = hint
                    break
                except _WrongPasswordError:
                    guard.total_bytes = saved_total
                    continue
                except _MemberOversizeError:
                    guard.total_bytes = saved_total
                    matched_pwd = pwd_str
                    result.unlocked_by_password = True
                    result.password_source_hint = hint
                    first_oversize = True
                    result.skipped_oversize.append(first_display)
                    break
                except (_TotalLimitError, _TimeoutLimitError):
                    break
                except Exception:
                    guard.total_bytes = saved_total
                    continue

            if matched_pwd is None:
                result.failed_encrypted_files.extend(d for _, d in enc_entries)
            else:
                if first_bytes is not None and not first_oversize and guard.check_file_quota():
                    guard.parsed_count += 1
                    result.parsed_files.append(first_display)
                    pairs, _ = _parse_inner_member_bytes(first_display, first_bytes, guard=guard)
                    raw_pairs.extend(pairs)

                for info, display_name in enc_entries[1:]:
                    if not guard.check_file_quota():
                        break
                    saved_total = guard.total_bytes
                    try:
                        guard.check_time()
                        raw_bytes = _try_read_zip_enc(info, matched_pwd)
                    except _MemberOversizeError:
                        guard.total_bytes = saved_total
                        result.skipped_oversize.append(display_name)
                        continue
                    except (_TotalLimitError, _TimeoutLimitError):
                        break
                    except Exception:
                        guard.total_bytes = saved_total
                        result.failed_encrypted_files.append(display_name)
                        continue

                    guard.parsed_count += 1
                    result.parsed_files.append(display_name)
                    pairs, _ = _parse_inner_member_bytes(display_name, raw_bytes, guard=guard)
                    raw_pairs.extend(pairs)

    result.truncated_reason = guard.truncated_reason
    return _finalize_links(result, raw_pairs)


class _BoundedTarStream:
    """Streaming decompressed wrapper enforcing cumulative decompressed byte cap and deadline on every read()."""

    def __init__(self, inner, guard: _ExtractionGuard, max_stream_bytes: int):
        self._inner = inner
        self._guard = guard
        self._max_stream_bytes = max(1, int(max_stream_bytes))
        self.stream_bytes = 0

    def read(self, size: int = -1) -> bytes:
        self._guard.check_time()
        if size is None or size < 0:
            read_size = STREAM_CHUNK_BYTES
        else:
            read_size = min(int(size), STREAM_CHUNK_BYTES)
        if read_size <= 0:
            return b""
        data = self._inner.read(read_size)
        if data:
            self.stream_bytes += len(data)
            if self.stream_bytes > self._max_stream_bytes:
                self._guard.truncated_reason = "total_bytes_limit"
                raise _TotalLimitError("TAR 流累计解压字节超限")
        return data


def _open_tar_decompressed_stream(file_path: str):
    """Open compressed TAR via bounded streaming decompressor so read(n) yields at most n decompressed bytes."""
    with open(file_path, "rb") as f:
        head = f.read(8)
    if head.startswith(b"\x1f\x8b"):
        return gzip.open(file_path, "rb")
    if head.startswith(b"BZh"):
        return bz2.open(file_path, "rb")
    if head.startswith(b"\xfd7zXZ\x00"):
        return lzma.open(file_path, "rb")
    return open(file_path, "rb")


def _parse_tar_archive(
    file_path: str,
    guard: _ExtractionGuard,
    result: ArchiveParseResult,
) -> ArchiveParseResult:
    ext_counter: Counter = Counter()
    raw_pairs: List[Tuple[str, str]] = []
    scanned_entries = 0

    try:
        decomp_fp = _open_tar_decompressed_stream(file_path)
    except Exception as e:
        result.error_message = f"TAR 压缩包损坏或格式不受支持：{e}"
        return result

    try:
        with decomp_fp:
            bounded_stream = _BoundedTarStream(decomp_fp, guard, max_stream_bytes=guard.max_total_bytes)
            with tarfile.open(fileobj=bounded_stream, mode="r|*") as tf:
                for member in tf:
                    guard.check_time()
                    scanned_entries += 1
                    if scanned_entries > MAX_TAR_SCAN_ENTRIES:
                        guard.truncated_reason = "file_count_limit"
                        break

                    # Strictly only regular non-sparse files (skips dirs, symlinks, hardlinks, FIFOs, devices, sparse bombs)
                    if not member.isfile() or member.issparse():
                        continue
                    display_name = _sanitize_member_display_name(member.name)
                    if _is_ignored_metadata_entry(display_name):
                        continue

                    result.total_entries += 1
                    cat, ext_label = _classify_inner_extension(display_name)
                    if cat == "nested_archive":
                        result.nested_archives.append(display_name)
                        continue
                    if cat != "whitelist":
                        result.skipped_non_text_count += 1
                        ext_counter[ext_label] += 1
                        continue
                    if member.size > guard.max_single_bytes:
                        result.skipped_oversize.append(display_name)
                        continue
                    if not guard.check_file_quota():
                        break

                    try:
                        guard.check_time()
                        stream = tf.extractfile(member)
                        if stream is None:
                            continue
                        with stream:
                            raw_bytes = _read_stream_bounded(stream, guard)
                    except _MemberOversizeError:
                        result.skipped_oversize.append(display_name)
                        continue
                    except (_TotalLimitError, _TimeoutLimitError):
                        break
                    except Exception:
                        continue

                    guard.parsed_count += 1
                    result.parsed_files.append(display_name)
                    pairs, _ = _parse_inner_member_bytes(display_name, raw_bytes, guard=guard)
                    raw_pairs.extend(pairs)
    except (_TimeoutLimitError, _TotalLimitError):
        pass
    except Exception as e:
        if not guard.truncated_reason and result.total_entries == 0 and not result.parsed_files:
            result.error_message = f"TAR 压缩包损坏或格式不受支持：{e}"
            return result

    _record_skipped_ext(ext_counter, result)
    result.truncated_reason = guard.truncated_reason
    return _finalize_links(result, raw_pairs)


def _normalize_7z_member_key(raw_path: str) -> str:
    """Normalize 7z member path to POSIX form so Windows backslash paths align with py7zr WriterFactory keys."""
    norm = str(raw_path or "").replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.lstrip("/")


def _is_dangerous_7z_member_path(raw_name: str) -> bool:
    """Reject empty, NUL-containing, absolute (/ or \\ or drive:), or '..' traversal 7z member paths."""
    raw = str(raw_name or "")
    if not raw or "\x00" in raw:
        return True
    if raw.startswith(("/", "\\")):
        return True
    norm = raw.replace("\\", "/")
    if len(norm) >= 2 and norm[1] == ":" and norm[0].isalpha():
        return True
    if any(seg == ".." for seg in norm.split("/")):
        return True
    return False


def _is_dangerous_7z_entry(info) -> bool:
    """Return True if a 7z entry is a directory, symlink, junction, socket, non-regular file, or has a dangerous path."""
    if (
        getattr(info, "is_directory", False)
        or getattr(info, "is_symlink", False)
        or getattr(info, "is_junction", False)
        or getattr(info, "is_socket", False)
    ):
        return True
    if getattr(info, "is_file", None) is False:
        return True
    raw_name = getattr(info, "filename", "") or ""
    if _is_dangerous_7z_member_path(raw_name):
        return True
    return False


def _classify_7z_entries(
    infos,
    guard: _ExtractionGuard,
    result: ArchiveParseResult,
    *,
    max_prefix_bytes: Optional[int] = None,
) -> Tuple[List[Tuple[str, str]], Counter]:
    """Filter 7z FileInfo list into [(raw_filename, display_name), ...], dropping dangerous entries and capping solid prefix."""
    prefix_limit = SOLID_7Z_MAX_PREFIX_BYTES if max_prefix_bytes is None else max(0, int(max_prefix_bytes))
    ext_counter: Counter = Counter()
    whitelist: List[Tuple[str, str]] = []
    preceding_non_whitelist_bytes = 0

    for info in infos:
        try:
            if not guard.count_scanned_entry():
                break
        except _TimeoutLimitError:
            break
        uncompressed = max(0, int(getattr(info, "uncompressed", 0) or 0))
        if _is_dangerous_7z_entry(info):
            if not getattr(info, "is_directory", False):
                preceding_non_whitelist_bytes += uncompressed
            continue
        raw_name = getattr(info, "filename", "") or ""
        display_name = _sanitize_member_display_name(_normalize_7z_member_key(raw_name))
        if _is_ignored_metadata_entry(display_name):
            preceding_non_whitelist_bytes += uncompressed
            continue

        result.total_entries += 1
        cat, ext_label = _classify_inner_extension(display_name)
        if cat == "nested_archive":
            result.nested_archives.append(display_name)
            preceding_non_whitelist_bytes += uncompressed
            continue
        if cat != "whitelist":
            result.skipped_non_text_count += 1
            ext_counter[ext_label] += 1
            preceding_non_whitelist_bytes += uncompressed
            continue
        if uncompressed > guard.max_single_bytes:
            result.skipped_oversize.append(display_name)
            preceding_non_whitelist_bytes += uncompressed
            continue
        if preceding_non_whitelist_bytes > prefix_limit:
            guard.truncated_reason = "total_bytes_limit"
            continue
        whitelist.append((raw_name, display_name))
    return whitelist, ext_counter


def _parse_7z_archive(
    file_path: str,
    stage1_sources: List[Tuple[str, str]],
    guard: _ExtractionGuard,
    result: ArchiveParseResult,
) -> ArchiveParseResult:
    raw_pairs: List[Tuple[str, str]] = []
    matched_pwd: Optional[str] = None
    infos = None
    needs_pwd = False

    # Step 1: open via file object (sets _filePassed=True in py7zr, disabling parallel=True thread races)
    try:
        with open(file_path, "rb") as fp:
            with py7zr.SevenZipFile(fp, "r") as zf:
                needs_pwd = bool(zf.needs_password())
                infos = zf.list()
    except py7zr.exceptions.PasswordRequired:
        # Header-encrypted 7z: must try Stage 1 candidates to list directory
        result.header_encrypted = True
        needs_pwd = True
        candidates = _extract_password_candidates_with_meta(stage1_sources, max_candidates=MAX_PASSWORD_CANDIDATES)
        for pwd_str, hint in candidates:
            try:
                guard.check_time()
            except _TimeoutLimitError:
                break
            result.password_tried_count += 1
            try:
                with open(file_path, "rb") as fp:
                    with py7zr.SevenZipFile(fp, "r", password=pwd_str) as zf:
                        listed = zf.list()
                infos = listed
                matched_pwd = pwd_str
                result.unlocked_by_password = True
                result.password_source_hint = hint
                break
            except (
                py7zr.exceptions.PasswordRequired,
                py7zr.exceptions.Bad7zFile,
                py7zr.exceptions.CrcError,
                lzma.LZMAError,
                zlib.error,
                TypeError,
                ValueError,
                EOFError,
                RuntimeError,
            ):
                continue
        if infos is None:
            result.encrypted_entry_count = 1
            result.failed_encrypted_files.append(os.path.basename(file_path))
            result.truncated_reason = guard.truncated_reason
            return _finalize_links(result, raw_pairs)
    except Exception as e:
        result.error_message = f"7Z 文件损坏或格式不受支持：{e}"
        return result

    whitelist, ext_counter = _classify_7z_entries(infos or [], guard, result)
    _record_skipped_ext(ext_counter, result)
    if not whitelist:
        result.truncated_reason = guard.truncated_reason
        return _finalize_links(result, raw_pairs)

    if len(whitelist) > guard.max_parsed_files:
        whitelist = whitelist[: guard.max_parsed_files]
        guard.truncated_reason = "file_count_limit"

    if needs_pwd:
        result.encrypted_entry_count = len(whitelist)

    def _extract_7z_targets(targets: List[str], password: Optional[str]) -> Dict[str, bytes]:
        remaining_budget = max(1, guard.max_total_bytes - guard.total_bytes)
        factory = _Bounded7zFactory(guard)
        with open(file_path, "rb") as fp:
            with py7zr.SevenZipFile(
                fp,
                "r",
                password=password,
                max_extract_size=remaining_budget,
                blocksize=1024 * 1024,
            ) as zf:
                zf.extract(targets=targets, factory=factory)
        return {_normalize_7z_member_key(k): w.getvalue() for k, w in factory.products.items()}

    extracted_map: Dict[str, bytes] = {}
    target_names = [raw for raw, _ in whitelist]

    if not needs_pwd:
        try:
            extracted_map = _extract_7z_targets(target_names, None)
        except py7zr.exceptions.DecompressionBombError:
            guard.truncated_reason = "total_bytes_limit"
        except _MemberOversizeError:
            # Fallback per-target so one bomb member doesn't block healthy members
            for raw_name, disp in whitelist:
                if not guard.check_file_quota():
                    break
                saved_total = guard.total_bytes
                try:
                    extracted_map.update(_extract_7z_targets([raw_name], None))
                except py7zr.exceptions.DecompressionBombError:
                    guard.truncated_reason = "total_bytes_limit"
                    break
                except _MemberOversizeError:
                    guard.total_bytes = saved_total
                    result.skipped_oversize.append(disp)
                except (_TotalLimitError, _TimeoutLimitError):
                    break
                except Exception:
                    guard.total_bytes = saved_total
        except (_TotalLimitError, _TimeoutLimitError):
            pass
        except Exception as e:
            result.error_message = f"解压 7Z 文本文件失败：{e}"
            return result
    else:
        # Data encrypted (either header was already unlocked with matched_pwd, or header was plain)
        if matched_pwd is not None:
            try:
                extracted_map = _extract_7z_targets(target_names, matched_pwd)
            except py7zr.exceptions.DecompressionBombError:
                guard.truncated_reason = "total_bytes_limit"
            except _MemberOversizeError:
                for raw_name, disp in whitelist:
                    if not guard.check_file_quota():
                        break
                    saved_total = guard.total_bytes
                    try:
                        extracted_map.update(_extract_7z_targets([raw_name], matched_pwd))
                    except py7zr.exceptions.DecompressionBombError:
                        guard.truncated_reason = "total_bytes_limit"
                        break
                    except _MemberOversizeError:
                        guard.total_bytes = saved_total
                        result.skipped_oversize.append(disp)
                    except (_TotalLimitError, _TimeoutLimitError):
                        break
                    except Exception:
                        guard.total_bytes = saved_total
                        result.failed_encrypted_files.append(disp)
            except (_TotalLimitError, _TimeoutLimitError):
                pass
            except Exception:
                result.failed_encrypted_files.extend(disp for _, disp in whitelist)
        else:
            candidates = _extract_password_candidates_with_meta(stage1_sources, max_candidates=MAX_PASSWORD_CANDIDATES)
            first_raw, first_disp = whitelist[0]
            for pwd_str, hint in candidates:
                try:
                    guard.check_time()
                except _TimeoutLimitError:
                    break
                result.password_tried_count += 1
                saved_total = guard.total_bytes
                try:
                    first_map = _extract_7z_targets([first_raw], pwd_str)
                    matched_pwd = pwd_str
                    result.unlocked_by_password = True
                    result.password_source_hint = hint
                    extracted_map.update(first_map)
                    break
                except py7zr.exceptions.DecompressionBombError:
                    guard.truncated_reason = "total_bytes_limit"
                    break
                except _MemberOversizeError:
                    guard.total_bytes = saved_total
                    matched_pwd = pwd_str
                    result.unlocked_by_password = True
                    result.password_source_hint = hint
                    result.skipped_oversize.append(first_disp)
                    break
                except (_TotalLimitError, _TimeoutLimitError):
                    break
                except (
                    py7zr.exceptions.PasswordRequired,
                    py7zr.exceptions.Bad7zFile,
                    py7zr.exceptions.CrcError,
                    lzma.LZMAError,
                    zlib.error,
                    TypeError,
                    ValueError,
                    EOFError,
                    RuntimeError,
                ):
                    guard.total_bytes = saved_total
                    continue

            if matched_pwd is None:
                if not guard.truncated_reason:
                    result.failed_encrypted_files.extend(disp for _, disp in whitelist)
            elif len(whitelist) > 1 and not guard.truncated_reason:
                rest_targets = [raw for raw, _ in whitelist[1:]]
                try:
                    extracted_map.update(_extract_7z_targets(rest_targets, matched_pwd))
                except py7zr.exceptions.DecompressionBombError:
                    guard.truncated_reason = "total_bytes_limit"
                except (_MemberOversizeError, _TotalLimitError, _TimeoutLimitError):
                    pass
                except Exception:
                    for raw_name, disp in whitelist[1:]:
                        if _normalize_7z_member_key(raw_name) not in extracted_map:
                            result.failed_encrypted_files.append(disp)

    for raw_name, disp in whitelist:
        norm_key = _normalize_7z_member_key(raw_name)
        if norm_key not in extracted_map:
            continue
        if not guard.check_file_quota():
            break
        guard.parsed_count += 1
        result.parsed_files.append(disp)
        pairs, _ = _parse_inner_member_bytes(disp, extracted_map[norm_key], guard=guard)
        raw_pairs.extend(pairs)

    result.truncated_reason = guard.truncated_reason
    return _finalize_links(result, raw_pairs)


def _is_rar_entry_symlink(info) -> bool:
    attr = getattr(info, "is_symlink", False)
    if callable(attr):
        try:
            return bool(attr())
        except Exception:
            return False
    return bool(attr)


def _is_rar_entry_dir(info) -> bool:
    attr = getattr(info, "is_dir", False)
    if callable(attr):
        try:
            return bool(attr())
        except Exception:
            return False
    return bool(attr)


def _is_rar_entry_encrypted(info, archive_needs_pwd: bool) -> bool:
    attr = getattr(info, "needs_password", None)
    if callable(attr):
        try:
            return bool(attr())
        except Exception:
            return archive_needs_pwd
    if attr is not None:
        return bool(attr)
    return archive_needs_pwd


def _force_kill_rar_pipe_proc(stream) -> None:
    """Explicitly kill and reap a rarfile.PipeReader subprocess before PipeReader._close_proc() can block."""
    proc = getattr(stream, "_proc", None)
    if proc is None:
        return
    for pipe_obj in (getattr(proc, "stdout", None), getattr(proc, "stderr", None), getattr(proc, "stdin", None)):
        if pipe_obj is not None:
            try:
                pipe_obj.close()
            except Exception:
                pass
    if proc.poll() is None:
        try:
            pgid = os.getpgid(proc.pid)
            if pgid == proc.pid and pgid != os.getpgrp():
                os.killpg(pgid, signal.SIGKILL)
            else:
                proc.kill()
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    try:
        proc.wait(timeout=2.0)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=1.0)
        except Exception:
            pass
    try:
        stream._returncode = proc.returncode if proc.returncode is not None else -9
    except Exception:
        pass
    try:
        stream._proc = None
    except Exception:
        pass


def _read_rar_stream_bounded(
    stream,
    guard: _ExtractionGuard,
    *,
    deadline_override: Optional[float] = None,
) -> bytes:
    """
    Stream-read a rarfile entry with deadline-aware select() monitoring on PipeReader._proc.stdout.
    Always terminates and reaps the subprocess before returning/raising so PipeReader._close_proc() never deadlocks.
    """
    proc = getattr(stream, "_proc", None)
    stdout_obj = getattr(proc, "stdout", None) if proc is not None else None
    stdout_fd: Optional[int] = None
    if stdout_obj is not None and hasattr(stdout_obj, "fileno"):
        try:
            stdout_fd = stdout_obj.fileno()
        except Exception:
            stdout_fd = None

    if proc is None or stdout_fd is None:
        try:
            return _read_stream_bounded(stream, guard)
        except BaseException:
            _force_kill_rar_pipe_proc(stream)
            raise

    buf = bytearray()
    member_bytes = 0
    try:
        while True:
            now = time.monotonic()
            if now > guard.deadline:
                guard.truncated_reason = "timeout"
                _force_kill_rar_pipe_proc(stream)
                raise _TimeoutLimitError("RAR 解压超时")
            if deadline_override is not None and now > deadline_override:
                _force_kill_rar_pipe_proc(stream)
                raise _PasswordGuessTimeoutError("RAR 密码尝试超时")

            eff_deadline = guard.deadline if deadline_override is None else min(guard.deadline, deadline_override)
            rem = eff_deadline - now
            ready, _, _ = select.select([stdout_fd], [], [], max(0.01, min(0.25, rem)))
            if not ready:
                if proc.poll() is not None:
                    r2, _, _ = select.select([stdout_fd], [], [], 0)
                    if not r2:
                        break
                else:
                    continue

            chunk = os.read(stdout_fd, STREAM_CHUNK_BYTES)
            if not chunk:
                break
            member_bytes = guard.account_bytes(member_bytes, len(chunk))
            buf.extend(chunk)

            md_ctx = getattr(stream, "_md_context", None)
            remain_attr = getattr(stream, "_remain", None)
            if md_ctx is not None and isinstance(remain_attr, int) and remain_attr > 0:
                take = chunk[:remain_attr]
                md_ctx.update(take)
                stream._remain = remain_attr - len(take)

        wait_budget = min(2.0, guard.remaining_time())
        if deadline_override is not None:
            wait_budget = min(wait_budget, max(0.05, deadline_override - time.monotonic()))
        try:
            rc = proc.wait(timeout=wait_budget)
        except subprocess.TimeoutExpired:
            _force_kill_rar_pipe_proc(stream)
            if deadline_override is not None and time.monotonic() <= guard.deadline:
                raise _PasswordGuessTimeoutError("RAR 密码尝试子进程退出超时")
            guard.truncated_reason = "timeout"
            raise _TimeoutLimitError("RAR 子进程退出超时")

        for pipe_obj in (getattr(proc, "stdout", None), getattr(proc, "stderr", None), getattr(proc, "stdin", None)):
            if pipe_obj is not None:
                try:
                    pipe_obj.close()
                except Exception:
                    pass
        stream._returncode = rc
        stream._proc = None

        if rc != 0:
            try:
                rarfile.check_returncode(rc, "", rarfile.tool_setup().get_errmap())
            except rarfile.Error:
                raise
            except Exception as e:
                raise rarfile.BadRarFile(f"RAR extraction failed (rc={rc}): {e}") from e
            raise rarfile.BadRarFile(f"RAR extraction failed (rc={rc})")

        check_fn = getattr(stream, "_check", None)
        if callable(check_fn) and getattr(stream, "_inf", None) is not None:
            check_fn()

        return bytes(buf)
    except BaseException:
        if getattr(stream, "_proc", None) is not None:
            _force_kill_rar_pipe_proc(stream)
        raise


def _get_rar5_max_kdf_count(rf, entries: Optional[Sequence] = None) -> int:
    """Inspect RAR5 header/file encryption metadata to detect expensive PBKDF2 kdf_count shifts."""
    max_kdf = 0
    parser = getattr(rf, "_file_parser", None)
    hdrenc = getattr(parser, "_hdrenc_main", None) if parser is not None else None
    for obj in (rf, parser, hdrenc):
        if obj is None:
            continue
        for attr in ("encryption_kdf_count", "kdf_count"):
            val = getattr(obj, attr, None)
            if isinstance(val, int) and not isinstance(val, bool) and val > max_kdf:
                max_kdf = val
    for info in (entries or []):
        file_enc = getattr(info, "file_encryption", None)
        if isinstance(file_enc, (tuple, list)) and len(file_enc) >= 3:
            val = file_enc[2]
            if isinstance(val, int) and not isinstance(val, bool) and val > max_kdf:
                max_kdf = val
        for attr in ("encryption_kdf_count", "kdf_count"):
            val = getattr(info, attr, None)
            if isinstance(val, int) and not isinstance(val, bool) and val > max_kdf:
                max_kdf = val
    return max_kdf


def _parse_rar_archive(
    file_path: str,
    stage1_sources: List[Tuple[str, str]],
    guard: _ExtractionGuard,
    result: ArchiveParseResult,
) -> ArchiveParseResult:
    _sync_rarfile_tmp_dir()
    configure_rarfile_backend()
    ext_counter: Counter = Counter()
    raw_pairs: List[Tuple[str, str]] = []
    pwd_guess_deadline = min(guard.deadline, time.monotonic() + RAR_PASSWORD_GUESS_BUDGET_SEC)

    try:
        rf = rarfile.RarFile(file_path)
    except Exception as e:
        result.error_message = f"RAR 文件损坏或不受支持：{e}"
        return result

    with rf:
        # Read archive comment into Stage 1 password pool
        raw_comment = getattr(rf, "comment", None)
        if raw_comment:
            if isinstance(raw_comment, bytes):
                comment_text = decode_text_bytes(raw_comment)
            else:
                comment_text = str(raw_comment)
            if comment_text:
                stage1_sources.append(("压缩包注释", comment_text))

        # Check header encryption
        matched_pwd: Optional[str] = None
        parser_obj = getattr(rf, "_file_parser", None)
        has_hdr_enc_fn = getattr(parser_obj, "has_header_encryption", None)
        header_encrypted = bool(has_hdr_enc_fn()) if callable(has_hdr_enc_fn) else False

        try:
            infolist = rf.infolist()
        except Exception:
            infolist = []
            header_encrypted = True

        if not header_encrypted and rf.needs_password() and not infolist:
            header_encrypted = True

        if header_encrypted:
            result.header_encrypted = True
            hdr_kdf = _get_rar5_max_kdf_count(rf)
            hdr_max_cands = RAR5_HIGH_KDF_MAX_CANDIDATES if hdr_kdf > RAR5_HIGH_KDF_THRESHOLD else MAX_PASSWORD_CANDIDATES
            candidates = _extract_password_candidates_with_meta(stage1_sources, max_candidates=hdr_max_cands)
            unlocked_hdr = False
            for pwd_str, hint in candidates:
                try:
                    guard.check_time()
                except _TimeoutLimitError:
                    break
                if time.monotonic() > pwd_guess_deadline:
                    break
                result.password_tried_count += 1
                try:
                    rf.setpassword(pwd_str)
                    infolist = rf.infolist()
                    if infolist:
                        matched_pwd = pwd_str
                        result.unlocked_by_password = True
                        result.password_source_hint = hint
                        unlocked_hdr = True
                        break
                except Exception:
                    continue
            if not unlocked_hdr:
                result.encrypted_entry_count = 1
                result.failed_encrypted_files.append(os.path.basename(file_path))
                result.truncated_reason = guard.truncated_reason
                return _finalize_links(result, raw_pairs)

        archive_needs_pwd = bool(rf.needs_password())
        plain_entries = []
        enc_entries = []

        try:
            for info in infolist:
                if not guard.count_scanned_entry():
                    break
                if _is_rar_entry_dir(info) or _is_rar_entry_symlink(info):
                    continue
                display_name = _sanitize_member_display_name(getattr(info, "filename", ""))
                if _is_ignored_metadata_entry(display_name):
                    continue

                result.total_entries += 1
                cat, ext_label = _classify_inner_extension(display_name)
                if cat == "nested_archive":
                    result.nested_archives.append(display_name)
                    continue
                if cat != "whitelist":
                    result.skipped_non_text_count += 1
                    ext_counter[ext_label] += 1
                    continue
                declared_size = getattr(info, "file_size", 0) or 0
                if declared_size > guard.max_single_bytes:
                    result.skipped_oversize.append(display_name)
                    continue

                if _is_rar_entry_encrypted(info, archive_needs_pwd) and matched_pwd is None:
                    enc_entries.append((info, display_name))
                elif matched_pwd is not None:
                    enc_entries.append((info, display_name))
                else:
                    plain_entries.append((info, display_name))
        except _TimeoutLimitError:
            pass

        result.encrypted_entry_count = len(enc_entries)
        _record_skipped_ext(ext_counter, result)

        if not plain_entries and not enc_entries:
            return _finalize_links(result, raw_pairs)

        # Stage 2: unencrypted members -> extract links + harvest Stage 2 password hints
        stage2_sources: List[Tuple[str, str]] = []
        for info, display_name in plain_entries:
            if not guard.check_file_quota():
                break
            try:
                guard.check_time()
                with rf.open(info, "r") as stream:
                    raw_bytes = _read_rar_stream_bounded(stream, guard)
            except _MemberOversizeError:
                result.skipped_oversize.append(display_name)
                continue
            except (_TotalLimitError, _TimeoutLimitError):
                break
            except Exception:
                continue

            guard.parsed_count += 1
            result.parsed_files.append(display_name)
            pairs, snippet = _parse_inner_member_bytes(display_name, raw_bytes, guard=guard)
            raw_pairs.extend(pairs)
            if snippet and len(stage2_sources) < UNENCRYPTED_PASSWORD_SCAN_FILES:
                stage2_sources.append(("包内未加密文本", snippet))

        # Stage 3: encrypted members
        if enc_entries and not guard.truncated_reason:
            def _try_read_rar_enc(info, pwd_str: str, *, deadline_override: Optional[float] = None) -> bytes:
                try:
                    with rf.open(info, "r", pwd=pwd_str) as stream:
                        return _read_rar_stream_bounded(stream, guard, deadline_override=deadline_override)
                except (
                    rarfile.RarWrongPassword,
                    rarfile.PasswordRequired,
                    rarfile.RarCRCError,
                    rarfile.BadRarFile,
                    rarfile.RarFatalError,
                    rarfile.RarUserError,
                    rarfile.Error,
                ) as e:
                    raise _WrongPasswordError() from e

            first_bytes: Optional[bytes] = None
            first_oversize = False
            start_idx = 0

            if matched_pwd is None:
                file_kdf = _get_rar5_max_kdf_count(rf, [info for info, _ in enc_entries])
                rar_max_cands = RAR5_HIGH_KDF_MAX_CANDIDATES if file_kdf > RAR5_HIGH_KDF_THRESHOLD else MAX_PASSWORD_CANDIDATES
                candidates = _extract_password_candidates_with_meta(stage1_sources, max_candidates=rar_max_cands)
                if stage2_sources:
                    candidates = _merge_password_sources(candidates, stage2_sources, max_candidates=rar_max_cands)

                first_info, first_disp = enc_entries[0]
                for pwd_str, hint in candidates:
                    try:
                        guard.check_time()
                    except _TimeoutLimitError:
                        break
                    if time.monotonic() > pwd_guess_deadline:
                        break
                    result.password_tried_count += 1
                    saved_total = guard.total_bytes
                    try:
                        first_bytes = _try_read_rar_enc(first_info, pwd_str, deadline_override=pwd_guess_deadline)
                        matched_pwd = pwd_str
                        result.unlocked_by_password = True
                        result.password_source_hint = hint
                        start_idx = 1
                        break
                    except _WrongPasswordError:
                        guard.total_bytes = saved_total
                        continue
                    except _PasswordGuessTimeoutError:
                        guard.total_bytes = saved_total
                        break
                    except _MemberOversizeError:
                        guard.total_bytes = saved_total
                        matched_pwd = pwd_str
                        result.unlocked_by_password = True
                        result.password_source_hint = hint
                        first_oversize = True
                        result.skipped_oversize.append(first_disp)
                        start_idx = 1
                        break
                    except (_TotalLimitError, _TimeoutLimitError):
                        break
                    except Exception:
                        guard.total_bytes = saved_total
                        continue

                if matched_pwd is None:
                    result.failed_encrypted_files.extend(d for _, d in enc_entries)
                elif first_bytes is not None and not first_oversize and guard.check_file_quota():
                    guard.parsed_count += 1
                    result.parsed_files.append(first_disp)
                    pairs, _ = _parse_inner_member_bytes(first_disp, first_bytes, guard=guard)
                    raw_pairs.extend(pairs)

            if matched_pwd is not None:
                for info, display_name in enc_entries[start_idx:]:
                    if not guard.check_file_quota():
                        break
                    saved_total = guard.total_bytes
                    try:
                        guard.check_time()
                        raw_bytes = _try_read_rar_enc(info, matched_pwd)
                    except _MemberOversizeError:
                        guard.total_bytes = saved_total
                        result.skipped_oversize.append(display_name)
                        continue
                    except (_TotalLimitError, _TimeoutLimitError):
                        break
                    except Exception:
                        guard.total_bytes = saved_total
                        result.failed_encrypted_files.append(display_name)
                        continue

                    guard.parsed_count += 1
                    result.parsed_files.append(display_name)
                    pairs, _ = _parse_inner_member_bytes(display_name, raw_bytes, guard=guard)
                    raw_pairs.extend(pairs)

    result.truncated_reason = guard.truncated_reason
    return _finalize_links(result, raw_pairs)


def parse_archive_links(
    file_path: str,
    *,
    file_name: str = "",
    caption: str = "",
    extra_passwords: Optional[Sequence[str]] = None,
    max_archive_bytes: int = MAX_ARCHIVE_SIZE_BYTES,
    max_single_member_bytes: int = MAX_SINGLE_MEMBER_BYTES,
    max_total_extracted_bytes: int = MAX_TOTAL_EXTRACTED_BYTES,
    max_parsed_files: int = MAX_PARSED_FILES,
    max_scan_entries: int = MAX_ARCHIVE_SCAN_ENTRIES,
    timeout_sec: float = MAX_PARSE_TIMEOUT_SEC,
) -> ArchiveParseResult:
    """
    Safely pre-check, selectively extract whitelisted text/doc files, auto-guess passwords,
    and extract deduplicated download links from an archive on disk.
    """
    result = ArchiveParseResult()
    if not file_path or not os.path.exists(file_path):
        result.error_message = "压缩包临时文件不存在"
        return result

    try:
        archive_size = os.path.getsize(file_path)
    except OSError as e:
        result.error_message = f"无法读取压缩包大小：{e}"
        return result

    if archive_size >= max_archive_bytes:
        size_mb = archive_size / (1024 * 1024)
        limit_mb = max_archive_bytes / (1024 * 1024)
        result.error_message = (
            f"当前仅支持小于 {limit_mb:.0f}MB 的压缩包解析（当前文件为 {size_mb:.1f} MB），请精简或拆分后发送。"
        )
        return result

    display_file_name = file_name or os.path.basename(file_path)
    fmt = detect_archive_format(file_path, display_file_name)
    if not fmt:
        result.error_message = "无法识别压缩包格式（仅支持 .zip / .rar / .7z / .tar / .tar.gz / .tar.bz2 / .tar.xz）"
        return result
    result.archive_format = fmt

    guard = _ExtractionGuard(
        max_single_bytes=max_single_member_bytes,
        max_total_bytes=max_total_extracted_bytes,
        max_parsed_files=max_parsed_files,
        max_scan_entries=max_scan_entries,
        timeout_sec=timeout_sec,
    )

    stage1_sources: List[Tuple[str, str]] = []
    if extra_passwords:
        for raw_pwd in extra_passwords:
            if isinstance(raw_pwd, str) and raw_pwd != "":
                stage1_sources.append(("__explicit_password__", raw_pwd))
                stripped_pwd = raw_pwd.strip()
                if stripped_pwd and stripped_pwd != raw_pwd:
                    stage1_sources.append(("__explicit_password__", stripped_pwd))
    if caption:
        stage1_sources.append(("配文", caption))
    if display_file_name:
        stage1_sources.append(("文件名", display_file_name))

    if fmt == "zip":
        return _parse_zip_archive(file_path, stage1_sources, guard, result)
    if fmt == "tar":
        return _parse_tar_archive(file_path, guard, result)
    if fmt == "7z":
        return _parse_7z_archive(file_path, stage1_sources, guard, result)
    if fmt == "rar":
        return _parse_rar_archive(file_path, stage1_sources, guard, result)

    result.error_message = f"暂不支持的压缩包格式：{fmt}"
    return result


def format_archive_report_lines(
    result: ArchiveParseResult,
    *,
    include_files: bool = True,
    max_files_shown: int = 30,
) -> List[str]:
    """Format safe HTML detail lines summarizing archive scan, skips, password unlock, dedup, and parsed files."""
    import html as _html

    lines: List[str] = []
    fmt_label = (result.archive_format or "unknown").upper()
    lines.append(
        f"• 归档格式：<code>{_html.escape(fmt_label)}</code>｜"
        f"总条目 <b>{result.total_entries}</b>｜已解析白名单文件 <b>{result.parsed_file_count}</b>"
    )
    if result.unlocked_by_password:
        hint = _html.escape(result.password_source_hint or "自动猜密")
        lines.append(f"• 🔑 加密解锁：已通过 <b>{hint}</b> 自动解锁（尝试 {result.password_tried_count} 次）")
    elif result.failed_encrypted_files:
        lines.append(
            f"• 🔒 未解锁加密项：<b>{len(result.failed_encrypted_files)}</b> 个"
            f"（已尝试 {result.password_tried_count} 个候选密码）"
        )
    if result.dedup_removed_count > 0:
        lines.append(
            f"• ♻️ 跨文件去重：原始 {result.raw_link_count} 条 → 去重后 <b>{len(result.links)}</b> 条"
            f"（移除重复 {result.dedup_removed_count} 条）"
        )
    if result.skipped_non_text_count > 0:
        ext_top = ", ".join(f"{_html.escape(ext)}×{cnt}" for ext, cnt in result.skipped_ext_summary[:6])
        ext_detail = f"（{ext_top}）" if ext_top else ""
        lines.append(f"• ⏭ 跳过非文本文件（未解压）：<b>{result.skipped_non_text_count}</b> 个{ext_detail}")
    if result.nested_archives:
        lines.append(f"• 📦 跳过嵌套压缩包（未解压）：<b>{len(result.nested_archives)}</b> 个")
    if result.skipped_oversize:
        lines.append(f"• 🛡 跳过超大单文件（&gt;10MB）：<b>{len(result.skipped_oversize)}</b> 个")
    if result.truncated_reason:
        reason_map = {
            "total_bytes_limit": "整包累计解压达 50MB 安全上限，已安全截断",
            "file_count_limit": f"已解析文件数达 {MAX_PARSED_FILES} 上限，其余文件已跳过",
            "entry_count_limit": f"压缩包总条目数达 {MAX_ARCHIVE_SCAN_ENTRIES} 安全上限，已中止扫描",
            "central_directory_size_limit": "压缩包中央目录元数据体积超过安全上限，已中止扫描",
            "timeout": f"解析耗时超过 {int(MAX_PARSE_TIMEOUT_SEC)} 秒安全上限，已安全停止",
        }
        lines.append(f"• ⚠️ {reason_map.get(result.truncated_reason, _html.escape(result.truncated_reason))}")
    if include_files and result.parsed_files:
        lines.append("<b>📄 已解析文件清单：</b>")
        shown = result.parsed_files[:max_files_shown]
        for fname in shown:
            lines.append(f"  - <code>{_html.escape(fname[:80])}</code>")
        if len(result.parsed_files) > len(shown):
            lines.append(f"  <i>…另有 {len(result.parsed_files) - len(shown)} 个文件</i>")
    return lines

