# -*- coding: utf-8 -*-
"""Document parser for extracting magnet, ed2k, thunder, and torrent links from TXT, CSV, HTML, and .torrent files."""

import base64
import csv
import hashlib
import html as html_lib
import io
import os
import re
import stat
import struct
import time
import zipfile
import zlib
import xml.etree.ElementTree as ET
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from bs4 import BeautifulSoup

SUPPORTED_DOC_EXTENSIONS = (".txt", ".csv", ".html", ".htm", ".xlsx", ".xlsm", ".xls", ".torrent")
SUPPORTED_DOC_MIMES = {
    "text/plain",
    "text/csv",
    "application/csv",
    "text/html",
    "application/xhtml+xml",
    "application/x-bittorrent",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.ms-excel.sheet.macroenabled.12",
    "application/vnd.ms-excel",
}

TEXT_DECODE_ENCODINGS = ("utf-8-sig", "utf-8", "gb18030", "gbk", "gb2312", "utf-16")

# Strict single-link patterns (case-insensitive)
MAGNET_STRICT_RE = re.compile(
    r"^magnet:\?xt=urn:btih:(?:[a-fA-F0-9]{40}|[a-zA-Z2-7]{32})(?:&[^\s\"'<>]+)?$",
    re.IGNORECASE,
)
ED2K_STRICT_RE = re.compile(
    r"^ed2k://\|file\|[^|\r\n]+\|[0-9]+\|[a-fA-F0-9]{32}\|(?:[^\s\"'<>|]*\|)*?/?$",
    re.IGNORECASE,
)
THUNDER_STRICT_RE = re.compile(r"^thunder://[a-zA-Z0-9=+/]+$", re.IGNORECASE)
TORRENT_URL_STRICT_RE = re.compile(
    r"^https?://[^\s\"'<>?]+\.torrent(?:\?[^\s\"'<>]*)?$",
    re.IGNORECASE,
)

# Inline extraction patterns for free text / CSV cells / HTML content
# Note: .torrent URLs are extracted by the linear-time _extract_torrent_urls_linear() scanner to prevent O(n^2) ReDoS.
LINK_SEARCH_PATTERNS = (
    ("ed2k", re.compile(r"ed2k://\|file\|[^|\r\n]+\|[0-9]+\|[a-fA-F0-9]{32}\|(?:[^\s\"'<>|]*\|)*?/?", re.IGNORECASE)),
    ("magnet", re.compile(r"magnet:\?xt=urn:btih:(?:[a-fA-F0-9]{40}|[a-zA-Z2-7]{32})(?:[&\?][^\s\"'<>\]\)]*)?", re.IGNORECASE)),
    ("thunder", re.compile(r"thunder://[a-zA-Z0-9=+/]+", re.IGNORECASE)),
)

_MAGNET_BTIH_CANON_RE = re.compile(r"xt=urn:btih:([a-zA-Z0-9]+)", re.IGNORECASE)
_ED2K_CANON_RAW_RE = re.compile(r"^ed2k://\|file\|[^|]+\|\d+\|([a-fA-F0-9]{32})(?:\||$)", re.IGNORECASE)
_ED2K_CANON_UNQUOTED_RE = re.compile(r"^ed2k://\|file\|.+\|\d+\|([a-fA-F0-9]{32})(?:\||$)", re.IGNORECASE)

_ASCII_LOWER_TABLE = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_TORRENT_TOKEN_SPLIT_RE = re.compile(r"""[\s"'<>\]\)]+""")
_TORRENT_INVALID_CHARS_RE = re.compile(r"""[\s"'<>]""")

XLSX_MAX_SINGLE_MEMBER_BYTES = 10 * 1024 * 1024  # 10MB per XML member
XLSX_MAX_TOTAL_BYTES = 20 * 1024 * 1024          # 20MB cumulative per workbook
XLSX_MAX_RELS_FILES = 100
XLSX_MAX_SHEET_FILES = 100
XLSX_MAX_ZIP_ENTRIES = 2000
XLSX_MAX_ZIP_CD_BYTES = 8 * 1024 * 1024          # 8MB central directory metadata cap
XLSX_MAX_LINKS = 20000
XLSX_MAX_SCAN_CHARS = 5 * 1024 * 1024            # 5M scanned chars budget per workbook
XLSX_MAX_PARSE_SECONDS = 15.0
XLSX_STREAM_CHUNK_BYTES = 64 * 1024
PREVIEW_BASE_MAX_UTF8_BYTES = 180
PREVIEW_FILENAME_MAX_UTF8_BYTES = 240

HTML_LINK_ATTRS = ("href", "src", "data-href", "data-url", "data-magnet", "data-link", "data-torrent", "value")


def is_supported_link_document(document) -> bool:
    """Return True if a Telegram Document is .txt / .csv / .html / .htm / .xlsx / .xlsm / .xls / .torrent."""
    if not document:
        return False
    fname = (getattr(document, "file_name", None) or "").strip().lower()
    mime = (getattr(document, "mime_type", None) or "").strip().lower()
    if any(fname.endswith(ext) for ext in SUPPORTED_DOC_EXTENSIONS):
        return True
    if mime in SUPPORTED_DOC_MIMES:
        return True
    return False


def get_document_base_and_ext(file_name: str) -> Tuple[str, str]:
    """Split document filename into (base_name, lowercase_ext)."""
    raw = (file_name or "file").strip()
    base, ext = os.path.splitext(raw)
    ext_lower = ext.lower()
    if ext_lower in SUPPORTED_DOC_EXTENSIONS:
        return base or "file", ext_lower
    return raw, ext_lower


def decode_text_bytes(raw_bytes: bytes) -> Optional[str]:
    """Decode uploaded document bytes trying UTF-8 (with BOM), GB18030/GBK, and UTF-16."""
    if raw_bytes is None:
        return None
    data = bytes(raw_bytes)
    for encoding in TEXT_DECODE_ENCODINGS:
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return None


def _clean_extracted_url(url: str) -> str:
    cleaned = html_lib.unescape(str(url or "")).strip()
    cleaned = cleaned.strip("\"'<>")
    cleaned = cleaned.rstrip(",;.")
    # Preserve trailing slash on ed2k or magnet; only strip unbalanced trailing punctuation
    return cleaned.strip()


def _is_strict_torrent_url(s: str) -> bool:
    """Linear-time O(n) strict validator for http(s)://...torrent[?query] URLs."""
    if not s or _TORRENT_INVALID_CHARS_RE.search(s):
        return False
    low = s.translate(_ASCII_LOWER_TABLE)
    if low.startswith("https://"):
        scheme_end = 8
    elif low.startswith("http://"):
        scheme_end = 7
    else:
        return False
    if ".torrent" not in low:
        return False
    # Validate authority (reject nested/empty schemes like "http://http://.../.torrent")
    rest = low[scheme_end:]
    slash_pos = rest.find("/")
    q_pos = rest.find("?")
    auth_end = len(rest)
    if slash_pos != -1 and slash_pos < auth_end:
        auth_end = slash_pos
    if q_pos != -1 and q_pos < auth_end:
        auth_end = q_pos
    authority = rest[:auth_end]
    if not authority or authority.startswith("."):
        return False
    if ":" in authority:
        host, port = authority.rsplit(":", 1)
        if not host or not port.isdigit():
            return False
    if low.endswith(".torrent") and len(low) > scheme_end + 8:
        return True
    return ".torrent?" in low[scheme_end + 1:]


def _extract_torrent_urls_linear(text: str) -> List[str]:
    """Linear-time O(n) extractor for http(s)://...torrent[?query] URLs, immune to O(n^2) ReDoS."""
    results: List[str] = []
    for tok in _TORRENT_TOKEN_SPLIT_RE.split(text):
        if not tok:
            continue
        tok_low = tok.translate(_ASCII_LOWER_TABLE)
        if ".torrent" not in tok_low or ("http://" not in tok_low and "https://" not in tok_low):
            continue
        n = len(tok)
        search_from = 0
        while search_from < n:
            t_idx = tok_low.find(".torrent", search_from)
            if t_idx == -1:
                break
            h1 = tok_low.rfind("http://", search_from, t_idx)
            h2 = tok_low.rfind("https://", search_from, t_idx)
            if h1 == -1 and h2 == -1:
                search_from = t_idx + 8
                continue
            if h2 > h1:
                start = h2
                scheme_len = 8
            else:
                start = h1
                scheme_len = 7
            if start + scheme_len >= t_idx:
                search_from = t_idx + 8
                continue
            end = t_idx + 8
            if end < n and tok[end] == "?":
                q_end = n
                for sep in (",http://", ",https://", ";http://", ";https://"):
                    sep_pos = tok_low.find(sep, end + 1)
                    if sep_pos != -1 and sep_pos < q_end:
                        q_end = sep_pos
                end = q_end
            results.append(tok[start:end])
            search_from = end
    return results


def classify_link(link: str) -> Optional[str]:
    """Return canonical kind ('magnet'|'ed2k'|'thunder'|'torrent') if valid, else None."""
    s = _clean_extracted_url(link)
    if not s:
        return None
    low = s.translate(_ASCII_LOWER_TABLE)
    if low.startswith("magnet:") and MAGNET_STRICT_RE.match(s):
        return "magnet"
    if low.startswith("ed2k://") and ED2K_STRICT_RE.match(s):
        return "ed2k"
    if low.startswith("thunder://") and THUNDER_STRICT_RE.match(s):
        return "thunder"
    if _is_strict_torrent_url(s):
        return "torrent"
    return None


def canonicalize_download_link(url: str) -> str:
    """
    统一离线/文件链接规范化函数（严格先识别协议，再执行对应规范化）：
    - magnet: 仅 magnet: 前缀链接解析 BTIH（32位 Base32 自动转为 40位小写十六进制）-> 'btih:<hex>'
    - ed2k: 仅 ed2k:// 前缀链接提取 32位 MD4 小写十六进制 -> 'ed2k:<md4>'
    - thunder: 仅前缀 scheme 转小写，完整保留区分大小写的 Base64 payload
    - http/https/ftp: 仅 scheme 与 hostname 转小写，绝不按 BTIH 归类，完整保留区分大小写的路径、文件名、percent-encoding 与查询签名
    - 其他链接: 保留原串（strip 后原样保留大小写与编码）
    """
    if not url or not isinstance(url, str):
        return ""
    raw = url.strip()
    if not raw:
        return ""

    low_prefix = raw[:16].translate(_ASCII_LOWER_TABLE)

    if low_prefix.startswith("magnet:"):
        btih_match = _MAGNET_BTIH_CANON_RE.search(raw)
        if not btih_match:
            btih_match = _MAGNET_BTIH_CANON_RE.search(unquote(raw).strip())
        if btih_match:
            btih = btih_match.group(1).strip()
            if len(btih) == 32 and re.fullmatch(r"[A-Za-z2-7]{32}", btih):
                try:
                    btih = base64.b32decode(btih.upper()).hex()
                except Exception:
                    pass
            return f"btih:{btih.lower()}"
        return raw

    if low_prefix.startswith("ed2k://"):
        ed2k_match = _ED2K_CANON_RAW_RE.match(raw)
        if not ed2k_match:
            ed2k_match = _ED2K_CANON_UNQUOTED_RE.match(unquote(raw).strip())
        if ed2k_match:
            return f"ed2k:{ed2k_match.group(1).lower()}"
        return raw

    if low_prefix.startswith("thunder://"):
        return "thunder://" + raw[10:]

    if "://" in raw:
        try:
            parts = urlsplit(raw)
            scheme_low = (parts.scheme or "").translate(_ASCII_LOWER_TABLE)
            if scheme_low in ("http", "https", "ftp") and parts.netloc:
                # 仅规范化 host 小写，保留 userinfo / port / path / percent-encoding / query 原始大小写
                netloc = parts.netloc
                userinfo = ""
                hostport = netloc
                if "@" in netloc:
                    userinfo, hostport = netloc.rsplit("@", 1)
                    userinfo += "@"
                if hostport.startswith("["):
                    # IPv6 literal
                    end_bracket = hostport.find("]")
                    if end_bracket != -1:
                        host_part = hostport[: end_bracket + 1].translate(_ASCII_LOWER_TABLE)
                        port_part = hostport[end_bracket + 1 :]
                        norm_netloc = f"{userinfo}{host_part}{port_part}"
                    else:
                        norm_netloc = netloc
                elif ":" in hostport:
                    h, p = hostport.rsplit(":", 1)
                    norm_netloc = f"{userinfo}{h.translate(_ASCII_LOWER_TABLE)}:{p}"
                else:
                    norm_netloc = f"{userinfo}{hostport.translate(_ASCII_LOWER_TABLE)}"
                return urlunsplit((scheme_low, norm_netloc, parts.path, parts.query, parts.fragment))
        except Exception:
            pass

    return raw


def _dedup_key(kind: str, link: str) -> str:
    """Build stable deduplication key preserving case-sensitive paths, filenames, percent-encoding, and query signatures."""
    canon = canonicalize_download_link(link)
    if canon:
        if canon.startswith(("btih:", "ed2k:")):
            return canon
        return f"{kind}:{canon}"
    return f"{kind}:{link}"


def _extract_torrent_spans_linear(text: str) -> List[Tuple[int, str]]:
    """Linear-time O(n) extractor returning (start_index, url) pairs for http(s)://...torrent[?query]."""
    results: List[Tuple[int, str]] = []
    pos = 0
    for m in re.finditer(r"""[^\s"'<>\]\)]+""", text):
        tok = m.group(0)
        tok_offset = m.start()
        tok_low = tok.translate(_ASCII_LOWER_TABLE)
        if ".torrent" not in tok_low or ("http://" not in tok_low and "https://" not in tok_low):
            continue
        n = len(tok)
        search_from = 0
        while search_from < n:
            t_idx = tok_low.find(".torrent", search_from)
            if t_idx == -1:
                break
            h1 = tok_low.rfind("http://", search_from, t_idx)
            h2 = tok_low.rfind("https://", search_from, t_idx)
            if h1 == -1 and h2 == -1:
                search_from = t_idx + 8
                continue
            if h2 > h1:
                start = h2
                scheme_len = 8
            else:
                start = h1
                scheme_len = 7
            if start + scheme_len >= t_idx:
                search_from = t_idx + 8
                continue
            end = t_idx + 8
            if end < n and tok[end] == "?":
                q_end = n
                for sep in (",http://", ",https://", ";http://", ";https://"):
                    sep_pos = tok_low.find(sep, end + 1)
                    if sep_pos != -1 and sep_pos < q_end:
                        q_end = sep_pos
                end = q_end
            results.append((tok_offset + start, tok[start:end]))
            search_from = end
    return results


def extract_links_from_text_chunk(text: str) -> List[Tuple[str, str]]:
    """Extract all valid (kind, link) pairs from a single cell/line/text snippet (supports mixed multi-link lines)."""
    if not text:
        return []
    unescaped = html_lib.unescape(str(text)).strip()
    if not unescaped:
        return []

    # Cheap O(n) substring gate before invoking any regex / tokenizer
    unescaped_low = unescaped.translate(_ASCII_LOWER_TABLE)
    ed2k_cnt = unescaped_low.count("ed2k://")
    magnet_cnt = unescaped_low.count("magnet:")
    thunder_cnt = unescaped_low.count("thunder://")
    has_ed2k = ed2k_cnt > 0
    has_magnet = magnet_cnt > 0
    has_thunder = thunder_cnt > 0
    has_torrent = ".torrent" in unescaped_low and ("http://" in unescaped_low or "https://" in unescaped_low)
    torrent_cnt = unescaped_low.count(".torrent") if has_torrent else 0
    if not (has_ed2k or has_magnet or has_thunder or has_torrent):
        return []

    # Only shortcut whole-line classification when there is a single link candidate on the line
    if (ed2k_cnt + magnet_cnt + thunder_cnt + torrent_cnt) == 1:
        whole_kind = classify_link(unescaped)
        if whole_kind:
            return [(whole_kind, _clean_extracted_url(unescaped))]

    positioned: List[Tuple[int, str, str]] = []
    kind_enabled = {
        "ed2k": has_ed2k,
        "magnet": has_magnet,
        "thunder": has_thunder,
    }
    for kind, pattern in LINK_SEARCH_PATTERNS:
        if not kind_enabled.get(kind, False):
            continue
        for match in pattern.finditer(unescaped):
            cleaned = _clean_extracted_url(match.group(0))
            if classify_link(cleaned) == kind:
                positioned.append((match.start(), kind, cleaned))

    if has_torrent:
        for start_pos, match in _extract_torrent_spans_linear(unescaped):
            cleaned = _clean_extracted_url(match)
            if classify_link(cleaned) == "torrent":
                positioned.append((start_pos, "torrent", cleaned))

    if positioned:
        positioned.sort(key=lambda item: item[0])
        return [(kind, link) for _, kind, link in positioned]

    found: List[Tuple[str, str]] = []
    for frag in unescaped.split():
        cleaned = _clean_extracted_url(frag)
        kind = classify_link(cleaned)
        if kind:
            found.append((kind, cleaned))
    return found


def _deduplicate_pairs(pairs: List[Tuple[str, str]]) -> List[Tuple[str, str]]:
    seen = set()
    unique: List[Tuple[str, str]] = []
    for kind, link in pairs:
        key = _dedup_key(kind, link)
        if key not in seen:
            seen.add(key)
            unique.append((kind, link))
    return unique


def extract_links_from_txt_content(content: str) -> Tuple[List[Tuple[str, str]], str]:
    """Extract links and first non-link line from TXT text."""
    lines = content.splitlines()
    raw_pairs: List[Tuple[str, str]] = []
    first_non_link_line = ""
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        line_pairs = extract_links_from_text_chunk(stripped)
        if line_pairs:
            raw_pairs.extend(line_pairs)
        elif not first_non_link_line:
            first_non_link_line = stripped
    return _deduplicate_pairs(raw_pairs), first_non_link_line


def extract_links_from_csv_content(content: str) -> Tuple[List[Tuple[str, str]], str]:
    """Extract magnet/ed2k/thunder/torrent links from CSV rows & cells (handles quotes and multiline cells)."""
    raw_pairs: List[Tuple[str, str]] = []
    try:
        reader = csv.reader(io.StringIO(content))
        for row in reader:
            for cell in row:
                if not cell:
                    continue
                for subline in cell.splitlines():
                    raw_pairs.extend(extract_links_from_text_chunk(subline))
    except csv.Error:
        for line in content.splitlines():
            raw_pairs.extend(extract_links_from_text_chunk(line))
    return _deduplicate_pairs(raw_pairs), ""


def extract_links_from_html_content(content: str) -> Tuple[List[Tuple[str, str]], str]:
    """Extract magnet/ed2k/thunder/torrent links from HTML attributes, anchor text, and embedded scripts/text."""
    raw_pairs: List[Tuple[str, str]] = []
    soup = BeautifulSoup(content, "html.parser")

    # 1. Inspect link-bearing attributes first (preferring href/data-magnet so dn= params stay intact)
    for tag in soup.find_all(True):
        if not hasattr(tag, "attrs") or not isinstance(tag.attrs, dict):
            continue
        for attr_name in HTML_LINK_ATTRS:
            val = tag.attrs.get(attr_name)
            if not val:
                continue
            if isinstance(val, (list, tuple)):
                for item in val:
                    raw_pairs.extend(extract_links_from_text_chunk(str(item)))
            else:
                raw_pairs.extend(extract_links_from_text_chunk(str(val)))

    # 2. Inspect visible text and raw script/code blocks for plain-text magnet/torrent links
    for text_node in soup.stripped_strings:
        raw_pairs.extend(extract_links_from_text_chunk(text_node))

    # 3. Fallback scan on raw HTML (catches links in comments or non-standard attributes)
    for line in content.splitlines():
        if any(tok in line.lower() for tok in ("magnet:", "ed2k://", "thunder://", ".torrent")):
            raw_pairs.extend(extract_links_from_text_chunk(line))

    return _deduplicate_pairs(raw_pairs), ""


def _bdecode_next(data: bytes, idx: int):
    """Minimal pure-Python bencode decoder returning (value, next_idx, info_raw_slice_if_any)."""
    if idx >= len(data):
        raise ValueError("Unexpected EOF in bencode data")
    ch = data[idx:idx + 1]
    if ch == b"i":
        end = data.index(b"e", idx + 1)
        return int(data[idx + 1:end]), end + 1
    if ch == b"l":
        idx += 1
        items = []
        while data[idx:idx + 1] != b"e":
            val, idx = _bdecode_next(data, idx)
            items.append(val)
        return items, idx + 1
    if ch == b"d":
        idx += 1
        mapping = {}
        while data[idx:idx + 1] != b"e":
            key, idx = _bdecode_next(data, idx)
            val_start = idx
            val, idx = _bdecode_next(data, idx)
            if key == b"info":
                mapping[b"__info_raw__"] = data[val_start:idx]
            mapping[key] = val
        return mapping, idx + 1
    if ch.isdigit():
        colon = data.index(b":", idx)
        length = int(data[idx:colon])
        start = colon + 1
        end = start + length
        if end > len(data):
            raise ValueError("Truncated bencode byte string")
        return data[start:end], end
    raise ValueError(f"Invalid bencode token at {idx}: {ch!r}")


def extract_magnet_from_torrent_bytes(raw_bytes: bytes, fallback_name: str = "") -> List[Tuple[str, str]]:
    """Convert a .torrent bencoded file into a magnet:?xt=urn:btih:... link."""
    if not raw_bytes:
        return []
    try:
        parsed, _ = _bdecode_next(bytes(raw_bytes), 0)
    except Exception:
        return []
    if not isinstance(parsed, dict) or b"__info_raw__" not in parsed:
        return []
    info_raw = parsed[b"__info_raw__"]
    info_hash = hashlib.sha1(info_raw).hexdigest()
    info_dict = parsed.get(b"info") if isinstance(parsed.get(b"info"), dict) else {}
    raw_name = info_dict.get(b"name.utf-8") or info_dict.get(b"name")
    display_name = ""
    if isinstance(raw_name, bytes):
        display_name = raw_name.decode("utf-8", errors="ignore").strip()
    if not display_name and fallback_name:
        display_name = fallback_name.strip()
    magnet = f"magnet:?xt=urn:btih:{info_hash}"
    if display_name:
        magnet += f"&dn={quote(display_name)}"
    return [("magnet", magnet)]


def _local_xml_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _natural_sheet_sort_key(name: str):
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", name)]


def _read_xlsx_member_bounded(
    zf: zipfile.ZipFile,
    name: str,
    max_single: int = XLSX_MAX_SINGLE_MEMBER_BYTES,
    remain_total: int = XLSX_MAX_TOTAL_BYTES,
) -> Tuple[Optional[bytes], int, bool]:
    """
    Safely stream-read an OOXML ZIP member with strict anti-Zip-Bomb guardrails.

    Returns:
        (member_bytes_or_None, actual_bytes_read, total_budget_exceeded)
    """
    if remain_total <= 0:
        return None, 0, True
    try:
        info = zf.getinfo(name)
    except KeyError:
        return None, 0, False

    if info.is_dir():
        return None, 0, False

    # Reject symlinks stored inside OOXML ZIP container
    unix_mode = info.external_attr >> 16
    if unix_mode and stat.S_ISLNK(unix_mode):
        return None, 0, False

    # Reject declared oversize members before decompressing a single byte
    if info.file_size > max_single or info.file_size > remain_total:
        return None, 0, False

    buf = bytearray()
    member_read = 0
    try:
        with zf.open(info, "r") as stream:
            while True:
                chunk = stream.read(XLSX_STREAM_CHUNK_BYTES)
                if not chunk:
                    break
                member_read += len(chunk)
                if member_read > remain_total:
                    return None, member_read, True
                if member_read > max_single:
                    return None, member_read, False
                buf.extend(chunk)
    except (RuntimeError, zipfile.BadZipFile, zlib.error, EOFError, OSError):
        return None, member_read, False

    return bytes(buf), member_read, False


def preflight_zip_central_directory(
    source,
    *,
    max_entries: int = 5000,
    max_cd_bytes: int = 16 * 1024 * 1024,
) -> Tuple[bool, int, int, str]:
    """
    在调用 zipfile.ZipFile() 展开目录对象前，严格 fail-closed 预检 ZIP/XLSX 中央目录：
    1. 读取 EOCD / ZIP64 EOCD 获取声明条目数、中央目录字节数及边界；
    2. 在有界字节与条目配额内直接顺序遍历全部实际 `PK\\x01\\x02` 中央目录记录头；
    3. 核验实际记录数 <= max_entries、实际遍历精确落在 cd_size 边界、且实际记录数与声明值完全一致；
    4. 遇到结构截断、读取异常、超限或声明与实际不符时一律 fail-closed 返回 ok=False。

    Returns:
        (ok, actual_or_declared_entries, cd_size, reject_reason)
    """
    own_fp = None
    try:
        if isinstance(source, (bytes, bytearray, memoryview)):
            fp = io.BytesIO(bytes(source))
            own_fp = fp
        elif isinstance(source, str):
            fp = open(source, "rb")
            own_fp = fp
        else:
            fp = source

        fp.seek(0, os.SEEK_END)
        file_size = fp.tell()
        fp.seek(0)
        head = fp.read(4)
        has_zip_magic = head in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")

        if file_size < 22:
            return False, 0, 0, ("malformed_zip_eocd" if has_zip_magic else "not_a_zip")

        tail_len = min(file_size, 65535 + 22)
        tail_offset = file_size - tail_len
        fp.seek(tail_offset)
        tail = fp.read(tail_len)

        # Search backwards for a valid EOCD whose comment length matches EOF (or last PK\x05\x06)
        eocd_idx = -1
        search_end = len(tail)
        while True:
            cand = tail.rfind(b"PK\x05\x06", 0, search_end)
            if cand == -1:
                break
            if (len(tail) - cand) >= 22:
                comment_len = struct.unpack_from("<H", tail, cand + 20)[0]
                if cand + 22 + comment_len == len(tail):
                    eocd_idx = cand
                    break
                if eocd_idx == -1:
                    eocd_idx = cand
            search_end = cand

        if eocd_idx == -1 or (len(tail) - eocd_idx) < 22:
            return False, 0, 0, ("malformed_zip_eocd" if has_zip_magic else "not_a_zip")

        # EOCD: <4sHHHHIIH -> sig, disk, cd_disk, disk_entries, total_entries, cd_size, cd_offset, comment_len
        _, disk_no, cd_disk, disk_entries, total_entries, cd_size, cd_offset, comment_len = struct.unpack_from(
            "<4sHHHHIIH", tail, eocd_idx
        )
        eocd_abs_pos = tail_offset + eocd_idx
        if eocd_abs_pos + 22 + comment_len > file_size:
            return False, int(total_entries), int(cd_size), "malformed_zip_eocd"

        cd_end_anchor = eocd_abs_pos
        is_zip64 = (
            total_entries == 0xFFFF
            or disk_entries == 0xFFFF
            or cd_size == 0xFFFFFFFF
            or cd_offset == 0xFFFFFFFF
        )

        # Handle ZIP64 EOCD locator (20 bytes immediately preceding EOCD)
        if is_zip64:
            if eocd_abs_pos < 20:
                return False, int(total_entries), int(cd_size), "malformed_zip64_eocd"
            loc_pos = eocd_abs_pos - 20
            fp.seek(loc_pos)
            loc_bytes = fp.read(20)
            if len(loc_bytes) != 20 or loc_bytes[:4] != b"PK\x06\x07":
                return False, int(total_entries), int(cd_size), "malformed_zip64_eocd"
            _, _, z64_eocd_offset, _ = struct.unpack("<4sIQI", loc_bytes)
            if z64_eocd_offset < 0 or z64_eocd_offset > loc_pos - 56:
                return False, int(total_entries), int(cd_size), "malformed_zip64_eocd"
            fp.seek(z64_eocd_offset)
            z64_hdr = fp.read(56)
            if len(z64_hdr) != 56 or z64_hdr[:4] != b"PK\x06\x06":
                return False, int(total_entries), int(cd_size), "malformed_zip64_eocd"
            # ZIP64 EOCD: <4sQHHIIQQQQ
            _, _, _, _, disk_no, cd_disk, disk_entries, z64_entries, z64_cd_size, z64_cd_offset = struct.unpack(
                "<4sQHHIIQQQQ", z64_hdr
            )
            total_entries = int(z64_entries)
            cd_size = int(z64_cd_size)
            cd_offset = int(z64_cd_offset)
            cd_end_anchor = z64_eocd_offset

        if disk_no != 0 or cd_disk != 0:
            return False, int(total_entries), int(cd_size), "unsupported_multi_disk_zip"

        if max_entries > 0 and total_entries > max_entries:
            return False, int(total_entries), int(cd_size), "entry_count_limit"
        if max_cd_bytes > 0 and cd_size > max_cd_bytes:
            return False, int(total_entries), int(cd_size), "central_directory_size_limit"

        # Validate central directory bounds (supporting SFX prepended prefix via anchor - cd_size)
        if cd_size < 0 or cd_end_anchor < cd_size:
            return False, int(total_entries), int(cd_size), "malformed_central_directory_bounds"
        actual_cd_start = cd_end_anchor - cd_size
        if actual_cd_start < 0 or actual_cd_start + cd_size > file_size:
            return False, int(total_entries), int(cd_size), "malformed_central_directory_bounds"
        # Standard non-SFX ZIP has cd_offset <= actual_cd_start (SFX shifts actual_cd_start forward by prefix length)
        if cd_offset > actual_cd_start:
            return False, int(total_entries), int(cd_size), "malformed_central_directory_bounds"

        # Walk actual PK\x01\x02 central directory records within bounded cd_size & max_entries BEFORE ZipFile()
        fp.seek(actual_cd_start)
        cd_bytes = fp.read(cd_size)
        if len(cd_bytes) != cd_size:
            return False, int(total_entries), int(cd_size), "truncated_central_directory"

        pos = 0
        actual_entries = 0
        while pos < cd_size:
            if pos + 46 > cd_size:
                return False, actual_entries, int(cd_size), "truncated_central_directory_record"
            if cd_bytes[pos : pos + 4] != b"PK\x01\x02":
                return False, actual_entries, int(cd_size), "malformed_central_directory_record"
            fname_len, extra_len, cmt_len = struct.unpack_from("<HHH", cd_bytes, pos + 28)
            rec_len = 46 + fname_len + extra_len + cmt_len
            if pos + rec_len > cd_size:
                return False, actual_entries, int(cd_size), "truncated_central_directory_record"
            actual_entries += 1
            if max_entries > 0 and actual_entries > max_entries:
                return False, actual_entries, int(cd_size), "entry_count_limit"
            pos += rec_len

        if pos != cd_size:
            return False, actual_entries, int(cd_size), "central_directory_boundary_mismatch"
        if actual_entries != int(total_entries) or actual_entries != int(disk_entries):
            return False, actual_entries, int(cd_size), "central_directory_count_mismatch"

        return True, actual_entries, int(cd_size), ""
    except (OSError, struct.error, ValueError, OverflowError):
        return False, 0, 0, "preflight_read_error"
    finally:
        if own_fp is not None:
            try:
                own_fp.close()
            except Exception:
                pass


def extract_links_from_xlsx_bytes(
    raw_bytes: bytes,
    *,
    deadline: Optional[float] = None,
    max_links: int = XLSX_MAX_LINKS,
    max_scan_chars: int = XLSX_MAX_SCAN_CHARS,
    max_entries: int = XLSX_MAX_ZIP_ENTRIES,
    max_cd_bytes: int = XLSX_MAX_ZIP_CD_BYTES,
    max_total_bytes: int = XLSX_MAX_TOTAL_BYTES,
) -> Tuple[List[Tuple[str, str]], str]:
    """
    Zero-dependency parser for Excel OOXML (.xlsx / .xlsm):
    - Fail-closed pre-check walks actual central directory PK\\x01\\x02 records before opening ZipFile.
    - Parses each sharedString at most once (cached by index) with incremental deduplication.
    - Enforces cumulative decompressed bytes, scanned chars, max links, and deadline budgets.
    """
    if not raw_bytes:
        return [], ""

    data = bytes(raw_bytes)
    eff_deadline = (time.monotonic() + XLSX_MAX_PARSE_SECONDS) if deadline is None else float(deadline)
    eff_max_links = max(1, int(max_links))
    eff_max_scan_chars = max(1, int(max_scan_chars))
    eff_max_entries = max(1, int(max_entries))
    eff_max_cd_bytes = max(1, int(max_cd_bytes))
    eff_max_total_bytes = max(1, int(max_total_bytes))

    # 0. Strict fail-closed ZIP central directory preflight BEFORE ZipFile loads directory metadata
    ok_cd, _tot_entries, _cd_size, reject_reason = preflight_zip_central_directory(
        data,
        max_entries=eff_max_entries,
        max_cd_bytes=eff_max_cd_bytes,
    )
    if not ok_cd:
        if reject_reason == "not_a_zip":
            # Handle HTML/CSV/XML plain-text files mistakenly saved with .xlsx extension
            text = decode_text_bytes(data)
            if text:
                if "<" in text and any(k in text.lower() for k in ("<html", "<table", "<?xml", "<workbook")):
                    return extract_links_from_html_content(text)
                return extract_links_from_csv_content(text)
        return [], ""

    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return [], ""

    seen_keys = set()
    unique_pairs: List[Tuple[str, str]] = []
    scanned_chars = 0
    budget_exhausted = False

    def _over_budget() -> bool:
        nonlocal budget_exhausted
        if budget_exhausted:
            return True
        if len(unique_pairs) >= eff_max_links or scanned_chars >= eff_max_scan_chars or time.monotonic() > eff_deadline:
            budget_exhausted = True
            return True
        return False

    def _emit_pairs(pairs: List[Tuple[str, str]]) -> None:
        nonlocal budget_exhausted
        for kind, link in pairs:
            if len(unique_pairs) >= eff_max_links:
                budget_exhausted = True
                return
            key = _dedup_key(kind, link)
            if key not in seen_keys:
                seen_keys.add(key)
                unique_pairs.append((kind, link))

    def _scan_text_lines(text: str) -> None:
        nonlocal scanned_chars, budget_exhausted
        if not text or _over_budget():
            return
        for line in text.splitlines():
            if _over_budget():
                return
            if not line:
                continue
            scanned_chars += len(line)
            if scanned_chars > eff_max_scan_chars:
                budget_exhausted = True
                return
            pairs = extract_links_from_text_chunk(line)
            if pairs:
                _emit_pairs(pairs)

    with zf:
        has_shared_strings = False
        rels_files: List[str] = []
        sheet_files: List[str] = []
        entry_count = 0

        for info in zf.infolist():
            entry_count += 1
            if entry_count > eff_max_entries or time.monotonic() > eff_deadline:
                budget_exhausted = True
                break
            name = info.filename
            if name == "xl/sharedStrings.xml":
                has_shared_strings = True
            elif name.startswith("xl/worksheets/_rels/") and name.endswith(".rels"):
                rels_files.append(name)
            elif re.match(r"^xl/worksheets/sheet\d+\.xml$", name, re.IGNORECASE):
                sheet_files.append(name)

        if budget_exhausted and not (has_shared_strings or rels_files or sheet_files):
            return [], ""

        remain_total = eff_max_total_bytes
        total_exceeded = False

        # 1. Shared strings table (raw strings loaded once; each index parsed at most once on demand)
        shared_strings: List[str] = []
        shared_parsed_cache: Dict[int, List[Tuple[str, str]]] = {}
        shared_emitted = set()

        def _consume_shared_string(idx: int) -> None:
            nonlocal scanned_chars, budget_exhausted
            if idx in shared_emitted or not (0 <= idx < len(shared_strings)) or _over_budget():
                return
            shared_emitted.add(idx)
            cached = shared_parsed_cache.get(idx)
            if cached is None:
                s_val = shared_strings[idx]
                parsed_for_idx: List[Tuple[str, str]] = []
                if s_val:
                    for line in s_val.splitlines():
                        if _over_budget():
                            break
                        if not line:
                            continue
                        scanned_chars += len(line)
                        if scanned_chars > eff_max_scan_chars:
                            budget_exhausted = True
                            break
                        line_pairs = extract_links_from_text_chunk(line)
                        if line_pairs:
                            parsed_for_idx.extend(line_pairs)
                shared_parsed_cache[idx] = parsed_for_idx
                cached = parsed_for_idx
            if cached:
                _emit_pairs(cached)

        if has_shared_strings and not total_exceeded and remain_total > 0 and not _over_budget():
            xml_bytes, read_len, total_exceeded = _read_xlsx_member_bounded(
                zf,
                "xl/sharedStrings.xml",
                max_single=min(XLSX_MAX_SINGLE_MEMBER_BYTES, remain_total),
                remain_total=remain_total,
            )
            remain_total = max(0, remain_total - read_len)
            if xml_bytes:
                try:
                    root = ET.fromstring(xml_bytes)
                    for si in root:
                        if time.monotonic() > eff_deadline:
                            budget_exhausted = True
                            break
                        if _local_xml_tag(si.tag) != "si":
                            continue
                        parts = [elem.text for elem in si.iter() if _local_xml_tag(elem.tag) == "t" and elem.text]
                        shared_strings.append("".join(parts))
                except (ET.ParseError, ValueError):
                    pass

        # 2. Worksheet external hyperlinks (_rels/sheet*.xml.rels) — catches display-text hyperlinks
        rels_files = sorted(rels_files, key=_natural_sheet_sort_key)[:XLSX_MAX_RELS_FILES]
        for rel_name in rels_files:
            if total_exceeded or remain_total <= 0 or _over_budget():
                break
            xml_bytes, read_len, total_exceeded = _read_xlsx_member_bounded(
                zf,
                rel_name,
                max_single=min(XLSX_MAX_SINGLE_MEMBER_BYTES, remain_total),
                remain_total=remain_total,
            )
            remain_total = max(0, remain_total - read_len)
            if not xml_bytes:
                continue
            try:
                root = ET.fromstring(xml_bytes)
                for rel in root:
                    if _over_budget():
                        break
                    target = rel.attrib.get("Target") or ""
                    if target:
                        _scan_text_lines(target)
            except (ET.ParseError, ValueError):
                pass

        # 3. Worksheet cells (shared strings cached by index, inlineStr, str values, and HYPERLINK formulas)
        sheet_files = sorted(sheet_files, key=_natural_sheet_sort_key)[:XLSX_MAX_SHEET_FILES]
        for sheet_name in sheet_files:
            if total_exceeded or remain_total <= 0 or _over_budget():
                break
            xml_bytes, read_len, total_exceeded = _read_xlsx_member_bounded(
                zf,
                sheet_name,
                max_single=min(XLSX_MAX_SINGLE_MEMBER_BYTES, remain_total),
                remain_total=remain_total,
            )
            remain_total = max(0, remain_total - read_len)
            if not xml_bytes:
                continue
            try:
                root = ET.fromstring(xml_bytes)
            except (ET.ParseError, ValueError):
                continue
            cell_counter = 0
            for elem in root.iter():
                if _local_xml_tag(elem.tag) != "c":
                    continue
                cell_counter += 1
                if (cell_counter & 0xFF) == 0 and _over_budget():
                    break
                if budget_exhausted:
                    break
                cell_type = elem.attrib.get("t", "")
                val_text = ""
                formula_text = ""
                inline_parts: List[str] = []
                for child in elem:
                    ctag = _local_xml_tag(child.tag)
                    if ctag == "v" and child.text:
                        val_text = child.text
                    elif ctag == "f" and child.text:
                        formula_text = child.text
                    elif ctag == "is":
                        inline_parts.extend(
                            t_el.text for t_el in child.iter() if _local_xml_tag(t_el.tag) == "t" and t_el.text
                        )
                if formula_text:
                    _scan_text_lines(formula_text)
                if cell_type == "s" and val_text.isdigit():
                    _consume_shared_string(int(val_text))
                elif cell_type == "inlineStr" and inline_parts:
                    _scan_text_lines("".join(inline_parts))
                elif val_text:
                    _scan_text_lines(val_text)

        # 4. Catch any shared strings not referenced by standard sheetN.xml names (skip already parsed indices!)
        if shared_strings and not _over_budget():
            for idx in range(len(shared_strings)):
                if _over_budget():
                    break
                if idx not in shared_emitted:
                    _consume_shared_string(idx)

    return unique_pairs, ""


def extract_links_from_xls_bytes(
    raw_bytes: bytes,
    *,
    deadline: Optional[float] = None,
    max_total_bytes: Optional[int] = None,
) -> Tuple[List[Tuple[str, str]], str]:
    """
    Parser for legacy Excel (.xls):
    Supports ZIP-based .xlsx renamed as .xls, HTML/XML table exports saved as .xls,
    optional xlrd if installed, and pure-Python BIFF8 ASCII + UTF-16LE stream extraction.
    """
    if not raw_bytes:
        return [], ""
    data = bytes(raw_bytes)

    # 1. ZIP header -> actually .xlsx saved with .xls extension
    if data[:4] == b"PK\x03\x04":
        kwargs = {}
        if deadline is not None:
            kwargs["deadline"] = deadline
        if max_total_bytes is not None:
            kwargs["max_total_bytes"] = max_total_bytes
        return extract_links_from_xlsx_bytes(data, **kwargs)

    # 2. HTML table / SpreadsheetML XML exported as .xls
    head = data[:512].lstrip().lower()
    if head.startswith((b"<html", b"<!doctype", b"<table", b"<?xml", b"<workbook", b"\xef\xbb\xbf<")):
        text = decode_text_bytes(data)
        if text:
            return extract_links_from_html_content(text)

    raw_pairs: List[Tuple[str, str]] = []

    # 3. Optional xlrd if available in environment
    try:
        import xlrd  # type: ignore
        wb = xlrd.open_workbook(file_contents=data)
        for sheet in wb.sheets():
            for link_obj in getattr(sheet, "hyperlink_list", []) or []:
                url = getattr(link_obj, "url_or_path", None)
                if url:
                    raw_pairs.extend(extract_links_from_text_chunk(str(url)))
            for r in range(sheet.nrows):
                for c in range(sheet.ncols):
                    val = sheet.cell_value(r, c)
                    if isinstance(val, str) and val:
                        for line in val.splitlines():
                            raw_pairs.extend(extract_links_from_text_chunk(line))
        if raw_pairs:
            return _deduplicate_pairs(raw_pairs), ""
    except Exception:
        pass

    # 4. Pure-Python BIFF8 binary scan: ASCII runs + UTF-16LE runs (both even & odd offsets)
    for run in re.findall(rb"[\x20-\x7e]{15,}", data):
        decoded = run.decode("ascii", errors="ignore")
        if any(tok in decoded.lower() for tok in ("magnet:", "ed2k://", "thunder://", ".torrent")):
            raw_pairs.extend(extract_links_from_text_chunk(decoded))

    for offset in (0, 1):
        sliced = data[offset:]
        if len(sliced) % 2 == 1:
            sliced = sliced[:-1]
        if not sliced:
            continue
        decoded_u16 = sliced.decode("utf-16-le", errors="ignore")
        for seg in re.split(r"[\x00-\x1f\x7f-\x9f]+", decoded_u16):
            if len(seg) >= 15 and any(tok in seg.lower() for tok in ("magnet:", "ed2k://", "thunder://", ".torrent")):
                raw_pairs.extend(extract_links_from_text_chunk(seg))

    return _deduplicate_pairs(raw_pairs), ""


def parse_document_links(
    file_name: str,
    raw_bytes: bytes,
    mime_type: str = "",
    *,
    deadline: Optional[float] = None,
    max_total_bytes: Optional[int] = None,
) -> Tuple[List[Tuple[str, str]], str, str]:
    """
    Parse an uploaded document (.txt / .csv / .html / .htm / .xlsx / .xlsm / .xls / .torrent).

    Returns:
        (pairs_of_kind_and_link, first_non_link_line, doc_kind_label)
    Raises:
        UnicodeDecodeError: if a text document's encoding cannot be decoded.
    """
    base_name, ext = get_document_base_and_ext(file_name)
    mime = (mime_type or "").lower().strip()

    if ext == ".torrent" or mime == "application/x-bittorrent":
        return extract_magnet_from_torrent_bytes(raw_bytes, fallback_name=base_name), "", "TORRENT"

    if ext in (".xlsx", ".xlsm") or mime in (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.ms-excel.sheet.macroenabled.12",
    ):
        xlsx_kwargs = {}
        if deadline is not None:
            xlsx_kwargs["deadline"] = deadline
        if max_total_bytes is not None:
            xlsx_kwargs["max_total_bytes"] = min(XLSX_MAX_TOTAL_BYTES, max(1, int(max_total_bytes)))
        pairs, first_line = extract_links_from_xlsx_bytes(raw_bytes, **xlsx_kwargs)
        return pairs, first_line, "EXCEL"

    if ext == ".xls" or mime == "application/vnd.ms-excel":
        xls_kwargs = {}
        if deadline is not None:
            xls_kwargs["deadline"] = deadline
        if max_total_bytes is not None:
            xls_kwargs["max_total_bytes"] = min(XLSX_MAX_TOTAL_BYTES, max(1, int(max_total_bytes)))
        pairs, first_line = extract_links_from_xls_bytes(raw_bytes, **xls_kwargs)
        return pairs, first_line, "EXCEL"

    content = decode_text_bytes(raw_bytes)
    if content is None:
        raise UnicodeDecodeError("unknown", b"", 0, 1, "无法解析文件编码")

    if ext == ".csv" or mime in ("text/csv", "application/csv"):
        pairs, first_line = extract_links_from_csv_content(content)
        return pairs, first_line, "CSV"

    if ext in (".html", ".htm") or mime in ("text/html", "application/xhtml+xml"):
        pairs, first_line = extract_links_from_html_content(content)
        return pairs, first_line, "HTML"

    pairs, first_line = extract_links_from_txt_content(content)
    return pairs, first_line, "TXT"


def _truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    """Truncate string to at most `max_bytes` UTF-8 bytes without splitting any multibyte character."""
    if max_bytes <= 0 or not text:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def build_preview_txt_filename(base_name: str, link_count: int, time_str: str) -> str:
    """
    Build preview TXT filename matching `[原文件名+数量V+时间].txt`:
    e.g. `电影合集+12V+20261125_0310.txt`.
    Safely truncates base_name by UTF-8 byte length (<= 180 bytes) without splitting multibyte chars,
    keeping total filename safely below the POSIX 255-byte NAME_MAX limit.
    """
    clean_base = re.sub(r'[\\/:*?"<>|\r\n]+', "-", (base_name or "links").strip()).strip(" .")
    if not clean_base:
        clean_base = "links"
    suffix = f"+{link_count}V+{time_str}.txt"
    suffix_bytes = len(suffix.encode("utf-8"))
    max_base_bytes = max(1, min(PREVIEW_BASE_MAX_UTF8_BYTES, PREVIEW_FILENAME_MAX_UTF8_BYTES - suffix_bytes))
    clean_base = _truncate_utf8_bytes(clean_base, max_base_bytes).rstrip(" .-")
    if not clean_base:
        clean_base = "links"
    return f"{clean_base}{suffix}"
