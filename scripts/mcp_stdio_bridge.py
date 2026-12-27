#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Zero-dependency Stdio-to-Streamable-HTTP MCP bridge for Telegram-115Bot.

Reads newline-delimited JSON-RPC 2.0 messages from stdin, forwards each via HTTP POST
to `TG115_MCP_URL` (default `http://127.0.0.1:8115/mcp`) with Bearer `TG115_MCP_TOKEN`,
and writes JSON responses to stdout (`HTTP 202` notifications produce no stdout output).

Environment variables:
  TG115_MCP_URL      Target MCP HTTP endpoint (default: http://127.0.0.1:8115/mcp)
  TG115_MCP_TOKEN    MCP Token or Web API Key (sent as Authorization: Bearer <token>)
  TG115_MCP_TIMEOUT  HTTP request timeout in seconds (default: 60)
"""

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Optional


def _normalized_origin(url: str):
    parsed = urllib.parse.urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port
    if port is None:
        port = 443 if scheme == "https" else (80 if scheme == "http" else None)
    return scheme, host, port


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """默认拒绝所有重定向；即使显式放行也严格禁止跨源或 HTTPS 降级，避免 Bearer 凭据泄露。"""

    def __init__(self, *, allow_same_origin: bool = False):
        self.allow_same_origin = bool(allow_same_origin)

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved_new = urllib.parse.urljoin(req.full_url, newurl)
        if not self.allow_same_origin:
            raise urllib.error.HTTPError(
                req.full_url,
                code,
                f"Redirect blocked by MCP bridge ({code} -> {resolved_new})",
                headers,
                fp,
            )

        old_scheme, old_host, old_port = _normalized_origin(req.full_url)
        new_scheme, new_host, new_port = _normalized_origin(resolved_new)
        if (old_scheme == "https" and new_scheme != "https") or (
            (old_scheme, old_host, old_port) != (new_scheme, new_host, new_port)
        ):
            raise urllib.error.HTTPError(
                req.full_url,
                code,
                f"Cross-origin or downgrade redirect blocked ({code} -> {resolved_new})",
                headers,
                fp,
            )
        return super().redirect_request(req, fp, code, msg, headers, resolved_new)


def _build_safe_opener(*, allow_same_origin: bool = False) -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_SafeRedirectHandler(allow_same_origin=allow_same_origin))


def _has_request_id(parsed: Any) -> bool:
    if isinstance(parsed, dict):
        return "id" in parsed and not str(parsed.get("method") or "").startswith("notifications/")
    if isinstance(parsed, list):
        return any(
            isinstance(item, dict)
            and "id" in item
            and not str(item.get("method") or "").startswith("notifications/")
            for item in parsed
        )
    return False


def forward_message(raw_line: str, url: str, token: str, timeout: float) -> Optional[str]:
    """Forward one raw JSON-RPC line via HTTP POST. Returns response JSON line or None (for 202)."""
    try:
        parsed = json.loads(raw_line)
    except json.JSONDecodeError as e:
        return json.dumps(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {e}"}},
            ensure_ascii=False,
            separators=(",", ":"),
        )

    headers: Dict[str, str] = {
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json",
    }

    req = urllib.request.Request(
        url,
        data=raw_line.encode("utf-8"),
        headers=headers,
        method="POST",
    )
    if token:
        # 纵深防御：标记为不可随重定向转发的请求头，同时由 _SafeRedirectHandler 默认阻断重定向
        req.add_unredirected_header("Authorization", f"Bearer {token}")

    opener = _build_safe_opener(allow_same_origin=False)

    try:
        with opener.open(req, timeout=timeout) as resp:
            status_code = getattr(resp, "status", None) or resp.getcode()
            body = resp.read()
            if status_code in (202, 204) or not body or not body.strip():
                return None
            # Normalize to single-line JSON for strict stdio framing
            parsed_resp = json.loads(body.decode("utf-8"))
            return json.dumps(parsed_resp, ensure_ascii=False, separators=(",", ":"))
    except urllib.error.HTTPError as e:
        err_body = b""
        try:
            err_body = e.read()
        except Exception:
            pass
        sys.stderr.write(f"[tg115-mcp-bridge] HTTP {e.code} from {url}\n")
        sys.stderr.flush()
        if not _has_request_id(parsed):
            return None
        req_id = parsed.get("id") if isinstance(parsed, dict) else None
        if err_body:
            try:
                err_json = json.loads(err_body.decode("utf-8"))
                if isinstance(err_json, dict) and err_json.get("jsonrpc") == "2.0":
                    if err_json.get("id") is None and req_id is not None:
                        err_json["id"] = req_id
                    return json.dumps(err_json, ensure_ascii=False, separators=(",", ":"))
            except Exception:
                pass
        return json.dumps(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32000, "message": f"MCP HTTP error {e.code}: {e.reason}"},
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
    except Exception as e:
        sys.stderr.write(f"[tg115-mcp-bridge] Transport error: {e}\n")
        sys.stderr.flush()
        if not _has_request_id(parsed):
            return None
        req_id = parsed.get("id") if isinstance(parsed, dict) else None
        return json.dumps(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32000, "message": f"MCP bridge transport error: {e}"},
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )


def main() -> int:
    url = (os.environ.get("TG115_MCP_URL") or "http://127.0.0.1:8115/mcp").strip()
    token = (os.environ.get("TG115_MCP_TOKEN") or "").strip()
    try:
        timeout = max(5.0, float(os.environ.get("TG115_MCP_TIMEOUT") or "60"))
    except ValueError:
        timeout = 60.0

    for line in sys.stdin:
        stripped = line.strip()
        if not stripped:
            continue
        out = forward_message(stripped, url=url, token=token, timeout=timeout)
        if out is not None:
            sys.stdout.write(out + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
