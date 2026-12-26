# -*- coding: utf-8 -*-
"""Shared Telegram UI helpers: semantic button colors (Bot API 9.4), expandable HTML blocks, and budget pagination."""

import html
import inspect
import re
from typing import Iterable, List, Optional, Sequence, Tuple

from telegram import InlineKeyboardButton

TG_TEXT_LIMIT = 4096
TG_CAPTION_LIMIT = 1024

BTN_PRIMARY = "primary"
BTN_SUCCESS = "success"
BTN_DANGER = "danger"
VALID_BUTTON_STYLES = frozenset({BTN_PRIMARY, BTN_SUCCESS, BTN_DANGER})

_HTML_TAG_TOKEN_RE = re.compile(r"</?([a-zA-Z][a-zA-Z0-9]*)(?:\s[^>]*)?>|&[a-zA-Z0-9#]+;|.", re.DOTALL)
_VOID_TAGS = frozenset({"br"})
_BLOCKQUOTE_OPEN_RE = re.compile(r"<blockquote(?:\s+expandable)?\s*>", re.IGNORECASE)
_BLOCKQUOTE_CLOSE_RE = re.compile(r"</blockquote>", re.IGNORECASE)


def _supports_native_style_param(button_cls=InlineKeyboardButton) -> bool:
    """Detect whether InlineKeyboardButton.__init__ natively accepts the `style` parameter (PTB >= 22.8)."""
    try:
        sig = inspect.signature(button_cls.__init__)
        return "style" in sig.parameters
    except (TypeError, ValueError):
        return False


def normalize_button_style(style: Optional[str]) -> Optional[str]:
    """Validate and normalize Telegram Bot API 9.4 button style ('primary' | 'success' | 'danger' | None)."""
    if not isinstance(style, str):
        return None
    normalized = style.strip().lower()
    return normalized if normalized in VALID_BUTTON_STYLES else None


def styled_button(
    text: str,
    *,
    style: Optional[str] = None,
    **kwargs,
) -> InlineKeyboardButton:
    """
    Create an InlineKeyboardButton with optional Bot API 9.4 semantic color style.

    Supported styles:
      - "success" (green): positive confirmation / active ON state / positive push action
      - "primary" (blue): core primary action / core entry / currently active filter or option
      - "danger"  (red): destructive / delete / clear / cancel / exit
      - None (default neutral): pagination, refresh, inactive filters, ordinary list items

    Uses native `style=` when supported by installed PTB (22.8+), otherwise falls back to
    `api_kwargs={"style": style}` for compatibility with older PTB or custom test mocks.
    """
    norm_style = normalize_button_style(style)
    if norm_style is None:
        return InlineKeyboardButton(text, **kwargs)

    if _supports_native_style_param(InlineKeyboardButton):
        return InlineKeyboardButton(text, style=norm_style, **kwargs)

    api_kwargs = dict(kwargs.pop("api_kwargs", None) or {})
    api_kwargs["style"] = norm_style
    return InlineKeyboardButton(text, api_kwargs=api_kwargs, **kwargs)


def get_button_style(button: InlineKeyboardButton) -> Optional[str]:
    """Read the effective style of an InlineKeyboardButton (from native `.style` or `.api_kwargs`)."""
    direct = getattr(button, "style", None)
    if direct is not None:
        return direct
    api_kw = getattr(button, "api_kwargs", None)
    if isinstance(api_kw, dict):
        return api_kw.get("style")
    return None


def expandable_blockquote(inner_html: str) -> str:
    """Wrap non-empty HTML content in a Telegram collapsible `<blockquote expandable>...</blockquote>` block."""
    body = (inner_html or "").strip("\n")
    if not body.strip():
        return ""
    return f"<blockquote expandable>{body}</blockquote>"


def has_balanced_blockquotes(html_text: str) -> bool:
    """Return True if all `<blockquote ...>` and `</blockquote>` tags are properly nested and balanced."""
    depth = 0
    for m in re.finditer(r"<blockquote(?:\s+expandable)?\s*>|</blockquote>", html_text or "", re.IGNORECASE):
        tok = m.group(0).lower()
        if tok.startswith("</"):
            depth -= 1
            if depth < 0:
                return False
        else:
            depth += 1
    return depth == 0


def _collect_unclosed_html_tags(html_text: str) -> List[str]:
    """Return stack of unclosed HTML tag names in order opened (excluding void/self-closing tags)."""
    open_tags: List[str] = []
    for m in _HTML_TAG_TOKEN_RE.finditer(html_text or ""):
        tok = m.group(0)
        if not (tok.startswith("<") and tok.endswith(">")):
            continue
        if tok.startswith("</"):
            tag_name = tok[2:-1].strip().lower()
            for idx in range(len(open_tags) - 1, -1, -1):
                if open_tags[idx] == tag_name:
                    del open_tags[idx:]
                    break
        else:
            tag_match = re.match(r"<([a-zA-Z][a-zA-Z0-9]*)", tok)
            tag_name = tag_match.group(1).lower() if tag_match else ""
            if tag_name and tag_name not in _VOID_TAGS and not tok.endswith("/>"):
                open_tags.append(tag_name)
    return open_tags


def _closing_tags_suffix(open_tags: Sequence[str]) -> str:
    return "".join(f"</{t}>" for t in reversed(open_tags))


def close_unclosed_html_tags(html_text: str) -> str:
    """Close any HTML tags left open across multi-line HTML fragments."""
    open_tags = _collect_unclosed_html_tags(html_text)
    if not open_tags:
        return html_text
    return (html_text or "") + _closing_tags_suffix(open_tags)


def truncate_html_line_safe(line: str, max_chars: int, suffix: str = "…") -> str:
    """
    Safely truncate a single HTML-formatted line to <= `max_chars` without splitting
    inside any `<tag>` or HTML entity `&...;`, closing any still-open inline tags.
    """
    text = str(line or "")
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text

    tokens = [m.group(0) for m in _HTML_TAG_TOKEN_RE.finditer(text)]
    out: List[str] = []
    open_tags: List[str] = []
    cur_len = 0

    def _closing_len(tags: Sequence[str]) -> int:
        return sum(len(f"</{t}>") for t in tags)

    for tok in tokens:
        is_tag = tok.startswith("<") and tok.endswith(">")
        if is_tag:
            if tok.startswith("</"):
                tag_name = tok[2:-1].strip().lower()
                if open_tags and open_tags[-1] == tag_name:
                    if cur_len + len(tok) + len(suffix) + _closing_len(open_tags[:-1]) <= max_chars:
                        out.append(tok)
                        cur_len += len(tok)
                        open_tags.pop()
                    else:
                        break
            else:
                tag_match = re.match(r"<([a-zA-Z][a-zA-Z0-9]*)", tok)
                tag_name = tag_match.group(1).lower() if tag_match else ""
                next_tags = (
                    open_tags
                    if (not tag_name or tag_name in _VOID_TAGS or tok.endswith("/>"))
                    else [*open_tags, tag_name]
                )
                if cur_len + len(tok) + len(suffix) + _closing_len(next_tags) <= max_chars:
                    out.append(tok)
                    cur_len += len(tok)
                    open_tags = list(next_tags)
                else:
                    break
        else:
            if cur_len + len(tok) + len(suffix) + _closing_len(open_tags) <= max_chars:
                out.append(tok)
                cur_len += len(tok)
            else:
                break

    closing = _closing_tags_suffix(open_tags)
    result = "".join(out) + suffix + closing
    if len(result) > max_chars:
        plain = re.sub(r"<[^>]+>", "", text)
        plain = html.unescape(plain)
        keep = max(0, max_chars - len(suffix))
        return html.escape(plain[:keep]) + (suffix if keep > 0 else "")
    return result


def paginate_lines_by_budget(
    lines: Sequence[str],
    page: int = 1,
    *,
    max_chars: int = 2900,
    max_items: int = 80,
) -> Tuple[List[str], int, int, int]:
    """
    Dynamically paginate lines according to actual character budget AND max item count.

    Allows a single Telegram message (4096-char limit) to display 45-80 detail items inside
    a collapsible blockquote without artificial fixed 15-item pages, only paginating when
    actual length exceeds `max_chars` or item count exceeds `max_items`.

    Returns:
        (page_lines, safe_page, total_pages, start_index_0based)
    """
    if not lines:
        return [], 1, 1, 0

    budget = max(64, int(max_chars))
    item_cap = max(1, int(max_items))

    pages: List[Tuple[int, List[str]]] = []
    cur_lines: List[str] = []
    cur_len = 0
    cur_start = 0

    for idx, raw_line in enumerate(lines):
        line = str(raw_line or "")
        if len(line) > budget:
            line = truncate_html_line_safe(line, budget)

        added_len = len(line) + (1 if cur_lines else 0)
        if cur_lines and (cur_len + added_len > budget or len(cur_lines) >= item_cap):
            pages.append((cur_start, cur_lines))
            cur_lines = [line]
            cur_len = len(line)
            cur_start = idx
        else:
            cur_lines.append(line)
            cur_len += added_len

    if cur_lines:
        pages.append((cur_start, cur_lines))

    total_pages = max(1, len(pages))
    safe_page = max(1, min(int(page or 1), total_pages))
    start_index, page_lines = pages[safe_page - 1]
    return page_lines, safe_page, total_pages, start_index


def clip_html_lines_to_budget(
    lines: Iterable[str],
    max_chars: int,
    *,
    overflow_hint: Optional[str] = None,
) -> str:
    """
    Join complete HTML lines strictly within `max_chars` without ever breaking or leaving
    unclosed cross-line HTML tags.

    If `overflow_hint` contains `{omitted}`, it is formatted with the count of omitted lines.
    When even the first line must be truncated, omitted count is `total - 1` (since line 1 is shown truncated).
    """
    all_lines = [str(x) for x in lines if x is not None]
    if not all_lines or max_chars <= 0:
        return ""

    full = "\n".join(all_lines)
    if len(full) <= max_chars:
        return full

    def _render_hint(omitted_cnt: int) -> str:
        if omitted_cnt <= 0:
            return ""
        if overflow_hint is None:
            return f"<i>…另有 {omitted_cnt} 条已省略</i>"
        if "{omitted}" in overflow_hint:
            try:
                return overflow_hint.format(omitted=omitted_cnt)
            except Exception:
                return overflow_hint
        return overflow_hint

    kept: List[str] = []
    cur_len = 0
    total = len(all_lines)

    for idx, line in enumerate(all_lines):
        remaining_after = total - (idx + 1)
        hint_str = _render_hint(remaining_after) if remaining_after > 0 else ""
        hint_cost = (1 + len(hint_str)) if hint_str else 0
        line_cost = len(line) + (1 if kept else 0)

        candidate_body = ("\n".join(kept) + "\n" + line) if kept else line
        closing_cost = len(_closing_tags_suffix(_collect_unclosed_html_tags(candidate_body)))

        if cur_len + line_cost + closing_cost + hint_cost <= max_chars:
            kept.append(line)
            cur_len += line_cost
        else:
            break

    omitted = total - len(kept)
    if omitted > 0:
        while kept:
            omitted = total - len(kept)
            body = close_unclosed_html_tags("\n".join(kept))
            hint_str = _render_hint(omitted)
            candidate = f"{body}\n{hint_str}" if hint_str else body
            if len(candidate) <= max_chars:
                return candidate
            kept.pop()

        # Not even one full line fits alongside closing tags & hint -> truncate line 0 safely.
        # Since line 0 is rendered (truncated), only (total - 1) lines are actually omitted!
        first_omitted = total - 1
        hint_str = _render_hint(first_omitted)
        if hint_str and len(hint_str) + 2 < max_chars:
            first_budget = max_chars - len(hint_str) - 1
            first_clipped = truncate_html_line_safe(all_lines[0], first_budget)
            return f"{first_clipped}\n{hint_str}"
        return truncate_html_line_safe(all_lines[0], max_chars)

    return close_unclosed_html_tags("\n".join(kept))


def clip_html_text_to_budget(
    text: str,
    max_chars: int = TG_TEXT_LIMIT,
    *,
    overflow_hint: Optional[str] = None,
) -> str:
    """Clip a full HTML message strictly within `max_chars` while keeping all tags balanced."""
    raw = str(text or "")
    if len(raw) <= max_chars:
        return raw
    return clip_html_lines_to_budget(raw.splitlines(), max_chars, overflow_hint=overflow_hint)
