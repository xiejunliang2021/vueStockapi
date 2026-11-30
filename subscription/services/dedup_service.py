from __future__ import annotations

import base64
import json
import re
import urllib.parse
from typing import Iterable


_COMMENT_PREFIXES = ("#", "//")


def _split_input_lines(value: str) -> list[str]:
    """Split real newlines and escaped \n sequences from imported textarea data."""
    return re.split(r"\r\n|\n|\r|\\r\\n|\\n|\\r", value)


def unique_list_preserve_order(items: Iterable[str] | None) -> list[str]:
    """Trim lines, drop blanks/comments, and keep the first occurrence."""
    result: list[str] = []
    seen: set[str] = set()
    for item in items or []:
        value = str(item).strip()
        if not value or value.startswith(_COMMENT_PREFIXES):
            continue
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


def _node_identity(value: str) -> str:
    """Build an identity that ignores a node's display name/fragment."""
    if value.lower().startswith("vmess://"):
        payload = value[len("vmess://"):].strip()
        payload += "=" * ((-len(payload)) % 4)
        try:
            data = json.loads(base64.b64decode(payload).decode("utf-8"))
            data.pop("ps", None)
            return "vmess:" + json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
            return value.lower()

    try:
        parsed = urllib.parse.urlsplit(value)
        if parsed.scheme and parsed.netloc:
            return urllib.parse.urlunsplit((parsed.scheme.lower(), parsed.netloc, parsed.path, parsed.query, ""))
    except ValueError:
        pass
    return value


def dedup_nodes(value: str | Iterable[str] | None) -> list[str]:
    """Deduplicate node lines by semantic URI identity, preserving first order."""
    lines = _split_input_lines(value) if isinstance(value, str) else value
    result: list[str] = []
    seen: set[str] = set()
    for node in unique_list_preserve_order(lines):
        identity = _node_identity(node)
        if identity not in seen:
            seen.add(identity)
            result.append(node)
    return result


def _strip_inline_comment(value: str) -> str:
    value = value.strip()
    # Target rows may contain a display/latency suffix such as #US 优选[host 161ms].
    # It is metadata, not part of the host or port.
    value = re.split(r"#|\s+//", value, maxsplit=1)[0].strip()
    return value


def _canonical_target(value: str, default_port: int = 443) -> str | None:
    value = _strip_inline_comment(value)
    if not value or value.startswith(_COMMENT_PREFIXES):
        return None
    value = re.sub(r"^https?://", "", value, flags=re.IGNORECASE).strip().rstrip("/")
    if not value:
        return None

    # IPv6 forms: [2001:db8::1] or [2001:db8::1]:443
    if value.startswith("[") and "]" in value:
        end = value.index("]")
        host = value[1:end].lower()
        suffix = value[end + 1:]
        port = int(suffix[1:]) if suffix.startswith(":") and suffix[1:].isdigit() else default_port
        return f"[{host}]:{port}"

    host = value
    port = default_port
    if ":" in value:
        maybe_host, maybe_port = value.rsplit(":", 1)
        if maybe_port.isdigit():
            host, port = maybe_host, int(maybe_port)

    host = host.strip().lower()
    if not host:
        return None
    return f"{host}:{port}"


def dedup_targets(value: str | Iterable[str] | None, default_port: int = 443) -> list[str]:
    """Normalize target lines and deduplicate them by lowercase host + port."""
    lines = _split_input_lines(value) if isinstance(value, str) else value
    result: list[str] = []
    seen: set[str] = set()
    for line in lines or []:
        canonical = _canonical_target(str(line), default_port=default_port)
        if canonical and canonical not in seen:
            seen.add(canonical)
            result.append(canonical)
    return result


def clean_profile_fields(raw_nodes: str = "", preferred_domains: str = "", preferred_ips: str = "") -> dict[str, str]:
    return {
        "raw_nodes": "\n".join(dedup_nodes(raw_nodes)),
        "preferred_domains": "\n".join(dedup_targets(preferred_domains)),
        "preferred_ips": "\n".join(dedup_targets(preferred_ips)),
    }
