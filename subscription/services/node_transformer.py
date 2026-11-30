import base64
import json
import ipaddress
import logging
import os
import re
import socket
import urllib.parse
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .dedup_service import dedup_nodes, dedup_targets

logger = logging.getLogger(__name__)

GEOIP_DB_PATH = Path(os.getenv(
    "GEOIP_COUNTRY_DB",
    str(Path(__file__).resolve().parents[1] / "data" / "GeoLite2-Country.mmdb")
))


def country_code_to_flag(code: str) -> str:
    """Convert a two-letter ISO 3166-1 code to its flag emoji."""
    normalized = (code or "").strip().upper()
    if len(normalized) != 2 or not normalized.isalpha() or not normalized.isascii():
        return "🌐"
    return "".join(chr(ord(char) + 127397) for char in normalized)


@lru_cache(maxsize=1)
def _geoip_reader():
    """Open the local MaxMind database once per worker, if available."""
    if not GEOIP_DB_PATH.is_file():
        logger.warning("GeoIP country database not found: %s", GEOIP_DB_PATH)
        return None
    try:
        import geoip2.database
        return geoip2.database.Reader(str(GEOIP_DB_PATH))
    except Exception:
        logger.exception("Unable to open GeoIP country database: %s", GEOIP_DB_PATH)
        return None


def _resolve_country_code(address: str) -> str:
    """Resolve a node's original address to an ISO country code."""
    host = (address or "").strip().strip("[]")
    if not host:
        return ""
    try:
        ipaddress.ip_address(host)
        resolved_ip = host
    except ValueError:
        try:
            resolved_ip = socket.gethostbyname(host)
        except (OSError, socket.gaierror):
            logger.info("Unable to resolve node address: %s", host)
            return ""
    reader = _geoip_reader()
    if reader is None:
        return ""
    try:
        return (reader.country(resolved_ip).country.iso_code or "").upper()
    except Exception:
        logger.info("No GeoIP country match for %s", resolved_ip)
        return ""


def _strip_flag_emoji(name: str) -> str:
    """Remove existing regional-indicator flag pairs from a node name."""
    if not name:
        return ""
    return re.sub(r"[\U0001F1E6-\U0001F1FF]{2}", "", name).strip()


_COUNTRY_NAME_RULES = [
    ("HK", (r"香港", r"港", r"\bhk\b", r"hong[ _-]?kong")),
    ("TW", (r"台湾", r"台灣", r"台湾省", r"\btw\b", r"taiwan")),
    ("JP", (r"日本", r"日", r"\bjp\b", r"japan", r"tokyo")),
    ("SG", (r"新加坡", r"狮城", r"\bsg\b", r"singapore")),
    ("KR", (r"韩国", r"韓國", r"\bkr\b", r"korea", r"seoul")),
    ("GB", (r"英国", r"英國", r"\buk\b", r"\bgb\b", r"united[ _-]?kingdom", r"london")),
    ("DE", (r"德国", r"德國", r"\bde\b", r"germany", r"frankfurt")),
    ("US", (r"美国", r"美國", r"\bus\b", r"usa", r"united[ _-]?states")),
]


def _country_from_name(name: str) -> str:
    value = _strip_flag_emoji(name or "").lower()
    for country, patterns in _COUNTRY_NAME_RULES:
        if any(re.search(pattern, value, flags=re.IGNORECASE) for pattern in patterns):
            return country
    return ""


def _country_flag(original_name: str, address: str) -> str:
    named_country = _country_from_name(original_name)
    return country_code_to_flag(named_country or _resolve_country_code(address))


def _display_name(address: str, original_name: str) -> str:
    flag = _country_flag(original_name, address)
    clean_name = _strip_flag_emoji(original_name) or "Node"
    return f"{flag} {clean_name}"

def _flagged_original_node(uri: str) -> str:
    """Keep an incompatible node unchanged except for its landing-country flag."""
    clean = uri.strip()
    scheme = clean.split("://", 1)[0].lower() if "://" in clean else ""
    original_name = ""
    address = ""
    if scheme in {"vless", "trojan"}:
        parsed = urllib.parse.urlsplit(clean)
        original_name = urllib.parse.unquote(parsed.fragment) if parsed.fragment else ""
        address = parsed.hostname or ""
        if not address and parsed.netloc:
            address = parsed.netloc.rsplit("@", 1)[-1].split(":", 1)[0]
        new_name = _display_name(address, original_name)
        return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, urllib.parse.quote(new_name, safe=" -_[]():/.@")))
    if scheme == "vmess":
        payload = clean[len("vmess://"):].strip()
        payload += "=" * ((-len(payload)) % 4)
        try:
            data = json.loads(base64.b64decode(payload).decode("utf-8"))
            address = str(data.get("add", "")).strip()
            data["ps"] = _display_name(address, str(data.get("ps", "")))
            return "vmess://" + base64.b64encode(json.dumps(data, ensure_ascii=False).encode("utf-8")).decode("utf-8")
        except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
            return clean
    if scheme == "ss":
        parsed = urllib.parse.urlsplit(clean)
        original_name = urllib.parse.unquote(parsed.fragment) if parsed.fragment else ""
        hostport = parsed.netloc.rsplit("@", 1)[-1]
        address = hostport.rsplit(":", 1)[0].strip("[]")
        new_name = _display_name(address, original_name)
        return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, urllib.parse.quote(new_name, safe=" -_[]():/.@")))
    return clean


def is_cdn_compatible(protocol: str, data: dict) -> bool:
    """Return whether a node can safely use a CDN IP/domain target.

    CDN replacement is restricted to WebSocket, gRPC, or HTTPUpgrade transports.
    Reality, classic Trojan TCP, and bare Shadowsocks are deliberately excluded.
    """
    protocol = (protocol or "").lower().strip()
    data = data or {}
    name = str(data.get("name") or data.get("ps") or "").lower()
    security = str(data.get("security") or data.get("tls") or "").lower()
    if security == "reality" or data.get("pbk") or "reality" in name:
        return False

    transport = str(
        data.get("type") or data.get("network") or data.get("net") or data.get("transport") or ""
    ).lower().replace("_", "").replace("-", "")
    if transport in {"ws", "websocket", "grpc", "httpupgrade"}:
        return True

    if protocol == "trojan":
        return False
    if protocol in {"ss", "shadowsocks"}:
        plugin = str(data.get("plugin") or "").lower()
        return "v2ray-plugin" in plugin or "ws" in plugin
    return False


def _node_compatibility(uri: str) -> tuple[str, dict]:
    """Parse enough protocol data for the CDN compatibility gate."""
    clean = uri.strip()
    protocol = clean.split("://", 1)[0].lower() if "://" in clean else ""
    if protocol in {"vless", "trojan"}:
        parsed = urllib.parse.urlsplit(clean)
        data = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
        data["name"] = urllib.parse.unquote(parsed.fragment) if parsed.fragment else ""
        return protocol, data
    if protocol == "vmess":
        payload = clean[len("vmess://"):].strip()
        payload += "=" * ((-len(payload)) % 4)
        try:
            return protocol, json.loads(base64.b64decode(payload).decode("utf-8"))
        except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
            return protocol, {}
    if protocol == "ss":
        parsed = urllib.parse.urlsplit(clean)
        data = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
        data["name"] = urllib.parse.unquote(parsed.fragment) if parsed.fragment else ""
        return protocol, data
    return protocol, {}

GEOIP_DB_PATH = Path(os.getenv(
    "GEOIP_COUNTRY_DB",
    str(Path(__file__).resolve().parents[1] / "data" / "GeoLite2-Country.mmdb")
))


def country_code_to_flag(code: str) -> str:
    """Convert a two-letter ISO 3166-1 code to its flag emoji."""
    normalized = (code or "").strip().upper()
    if len(normalized) != 2 or not normalized.isalpha() or not normalized.isascii():
        return "🌐"
    return "".join(chr(ord(char) + 127397) for char in normalized)


@lru_cache(maxsize=1)
def _geoip_reader():
    """Open the local MaxMind database once per worker, if available."""
    if not GEOIP_DB_PATH.is_file():
        logger.warning("GeoIP country database not found: %s", GEOIP_DB_PATH)
        return None
    try:
        import geoip2.database
        return geoip2.database.Reader(str(GEOIP_DB_PATH))
    except Exception:
        logger.exception("Unable to open GeoIP country database: %s", GEOIP_DB_PATH)
        return None


def _resolve_country_code(address: str) -> str:
    """Resolve a node's original address to an ISO country code."""
    host = (address or "").strip().strip("[]")
    if not host:
        return ""
    try:
        ipaddress.ip_address(host)
        resolved_ip = host
    except ValueError:
        try:
            resolved_ip = socket.gethostbyname(host)
        except (OSError, socket.gaierror):
            logger.info("Unable to resolve node address: %s", host)
            return ""
    reader = _geoip_reader()
    if reader is None:
        return ""
    try:
        return (reader.country(resolved_ip).country.iso_code or "").upper()
    except Exception:
        logger.info("No GeoIP country match for %s", resolved_ip)
        return ""


def _strip_flag_emoji(name: str) -> str:
    """Remove existing regional-indicator flag pairs from a node name."""
    if not name:
        return ""
    return re.sub(r"[\U0001F1E6-\U0001F1FF]{2}", "", name).strip()


def _display_name(address: str, original_name: str) -> str:
    flag = _country_flag(original_name, address)
    clean_name = _strip_flag_emoji(original_name) or "Node"
    return f"{flag} {clean_name}"

def _flagged_original_node(uri: str) -> str:
    """Keep an incompatible node unchanged except for its landing-country flag."""
    clean = uri.strip()
    scheme = clean.split("://", 1)[0].lower() if "://" in clean else ""
    original_name = ""
    address = ""
    if scheme in {"vless", "trojan"}:
        parsed = urllib.parse.urlsplit(clean)
        original_name = urllib.parse.unquote(parsed.fragment) if parsed.fragment else ""
        address = parsed.hostname or ""
        if not address and parsed.netloc:
            address = parsed.netloc.rsplit("@", 1)[-1].split(":", 1)[0]
        new_name = _display_name(address, original_name)
        return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, urllib.parse.quote(new_name, safe=" -_[]():/.@")))
    if scheme == "vmess":
        payload = clean[len("vmess://"):].strip()
        payload += "=" * ((-len(payload)) % 4)
        try:
            data = json.loads(base64.b64decode(payload).decode("utf-8"))
            address = str(data.get("add", "")).strip()
            data["ps"] = _display_name(address, str(data.get("ps", "")))
            return "vmess://" + base64.b64encode(json.dumps(data, ensure_ascii=False).encode("utf-8")).decode("utf-8")
        except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
            return clean
    if scheme == "ss":
        parsed = urllib.parse.urlsplit(clean)
        original_name = urllib.parse.unquote(parsed.fragment) if parsed.fragment else ""
        hostport = parsed.netloc.rsplit("@", 1)[-1]
        address = hostport.rsplit(":", 1)[0].strip("[]")
        new_name = _display_name(address, original_name)
        return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, urllib.parse.quote(new_name, safe=" -_[]():/.@")))
    return clean


def is_cdn_compatible(protocol: str, data: dict) -> bool:
    """Return whether a node can safely use a CDN IP/domain target.

    CDN replacement is restricted to WebSocket, gRPC, or HTTPUpgrade transports.
    Reality, classic Trojan TCP, and bare Shadowsocks are deliberately excluded.
    """
    protocol = (protocol or "").lower().strip()
    data = data or {}
    name = str(data.get("name") or data.get("ps") or "").lower()
    security = str(data.get("security") or data.get("tls") or "").lower()
    if security == "reality" or data.get("pbk") or "reality" in name:
        return False

    transport = str(
        data.get("type") or data.get("network") or data.get("net") or data.get("transport") or ""
    ).lower().replace("_", "").replace("-", "")
    if transport in {"ws", "websocket", "grpc", "httpupgrade"}:
        return True

    if protocol == "trojan":
        return False
    if protocol in {"ss", "shadowsocks"}:
        plugin = str(data.get("plugin") or "").lower()
        return "v2ray-plugin" in plugin or "ws" in plugin
    return False


def _node_compatibility(uri: str) -> tuple[str, dict]:
    """Parse enough protocol data for the CDN compatibility gate."""
    clean = uri.strip()
    protocol = clean.split("://", 1)[0].lower() if "://" in clean else ""
    if protocol in {"vless", "trojan"}:
        parsed = urllib.parse.urlsplit(clean)
        data = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
        data["name"] = urllib.parse.unquote(parsed.fragment) if parsed.fragment else ""
        return protocol, data
    if protocol == "vmess":
        payload = clean[len("vmess://"):].strip()
        payload += "=" * ((-len(payload)) % 4)
        try:
            return protocol, json.loads(base64.b64decode(payload).decode("utf-8"))
        except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
            return protocol, {}
    if protocol == "ss":
        parsed = urllib.parse.urlsplit(clean)
        data = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
        data["name"] = urllib.parse.unquote(parsed.fragment) if parsed.fragment else ""
        return protocol, data
    return protocol, {}


class NodeTransformer:
    """
    节点与 Cloudflare 优选 IP/域名转换与矩阵组合服务
    支持协议：
      - vless:// (URI RFC 3986)
      - vmess:// (Base64 JSON)
    核心特性：
      - 笛卡尔积矩阵组合
      - 穿透回源保障：备份原地址至 host / sni
      - 节点名称追加备注：[优选地址]
    """

    @classmethod
    def parse_target(cls, target_str: str) -> Optional[Dict[str, Any]]:
        """
        解析优选目标（IP 或域名），支持可选端口。
        例如：
          cf.example.com:8443   -> host: cf.example.com, port: 8443
          104.16.1.1:443        -> host: 104.16.1.1, port: 443
          104.16.1.1            -> host: 104.16.1.1, port: None
          [2606:4700::1]:443    -> host: 2606:4700::1, port: 443
        """
        if not target_str:
            return None
        target = target_str.strip()
        if not target or target.startswith("#") or target.startswith("//"):
            return None

        # 处理中英文注释或行内备注 (如 "104.16.1.1:443 #香港电信")
        for comment_delim in ("#", "//", " "):
            if comment_delim in target:
                parts = target.split(comment_delim, 1)
                target = parts[0].strip()
                break

        if not target:
            return None

        # IPv6 [2606:...]:port or [2606:...]
        if target.startswith("["):
            end_idx = target.find("]")
            if end_idx != -1:
                host = target[1:end_idx].strip()
                rest = target[end_idx + 1:].strip()
                port = int(rest[1:]) if rest.startswith(":") and rest[1:].isdigit() else None
                return {
                    "host": host,
                    "port": port,
                    "display": target,
                    "is_ipv6": True
                }

        # host:port (IPv4 或 域名)
        if ":" in target:
            parts = target.rsplit(":", 1)
            if parts[1].isdigit():
                return {
                    "host": parts[0].strip(),
                    "port": int(parts[1]),
                    "display": target,
                    "is_ipv6": False
                }
            # 无端口的裸 IPv6 地址
            return {
                "host": target,
                "port": None,
                "display": target,
                "is_ipv6": True
            }

        # 仅域名或仅 IPv4，无端口
        return {
            "host": target,
            "port": None,
            "display": target,
            "is_ipv6": False
        }

    @classmethod
    def extract_targets(
        cls,
        preferred_domains: str = "",
        preferred_ips: str = "",
        targets: Optional[List[str]] = None
    ) -> List[Dict[str, Any]]:
        """
        提取并归一化优选目标列表，去重并保持顺序。
        """
        raw_list: List[str] = []
        if targets:
            if isinstance(targets, str):
                raw_list.extend(targets.splitlines())
            else:
                raw_list.extend(targets)

        if preferred_domains:
            raw_list.extend(preferred_domains.splitlines())

        if preferred_ips:
            raw_list.extend(preferred_ips.splitlines())

        parsed_targets: List[Dict[str, Any]] = []
        seen = set()

        for line in dedup_targets(raw_list):
            t = cls.parse_target(line)
            if t:
                key = (t["host"], t["port"])
                if key not in seen:
                    seen.add(key)
                    t["label"] = t.get("label") or t["display"]
                    parsed_targets.append(t)

        return parsed_targets

    @classmethod
    def extract_raw_nodes(cls, raw_nodes_text: str) -> List[str]:
        """
        提取原始节点列表（去除空白行与注释行）。
        """
        if not raw_nodes_text:
            return []
        return dedup_nodes(raw_nodes_text)

    @classmethod
    def _parse_host_port(cls, hostport: str, default_port: int = 443) -> Tuple[str, int]:
        """
        从 hostport 字符串中提取 host 和 port。
        """
        hostport = hostport.strip()
        if hostport.startswith("["):
            end_idx = hostport.find("]")
            if end_idx != -1:
                host = hostport[1:end_idx]
                rest = hostport[end_idx + 1:]
                port = int(rest[1:]) if rest.startswith(":") and rest[1:].isdigit() else default_port
                return host, port

        if ":" in hostport:
            parts = hostport.rsplit(":", 1)
            if parts[1].isdigit():
                return parts[0], int(parts[1])

        return hostport, default_port

    @classmethod
    def extract_origin_address(cls, uri: str) -> str:
        """Extract the original landing address before any target replacement."""
        uri_clean = uri.strip()
        scheme = uri_clean.split("://", 1)[0].lower() if "://" in uri_clean else ""
        if scheme == "vless":
            parsed = urllib.parse.urlsplit(uri_clean)
            hostport = parsed.netloc.rsplit("@", 1)[-1]
            return cls._parse_host_port(hostport, default_port=443)[0]
        if scheme == "vmess":
            b64_part = uri_clean[len("vmess://"):].strip()
            b64_part += "=" * ((-len(b64_part)) % 4)
            try:
                payload = base64.b64decode(b64_part.encode("utf-8")).decode("utf-8")
                return str(json.loads(payload).get("add", "")).strip()
            except (ValueError, TypeError, json.JSONDecodeError, UnicodeDecodeError):
                return ""
        return ""

    @classmethod
    def transform_vless_node(cls, uri: str, target: Dict[str, Any]) -> str:
        """
        转换 vless:// 节点：
        vless://uuid@host:port?params#remarks
        穿透规则：
          - address -> target.host
          - port -> target.port or orig_port
          - 原 address 备份写入 host 和 sni 参数
          - remarks 追加 -[优选地址]
        """
        parsed = urllib.parse.urlsplit(uri)
        if parsed.scheme.lower() != "vless":
            raise ValueError(f"Not a vless URI: {uri}")

        netloc = parsed.netloc
        userinfo = ""
        hostport = netloc
        if "@" in netloc:
            userinfo, hostport = netloc.rsplit("@", 1)

        orig_host, orig_port = cls._parse_host_port(hostport, default_port=443)

        # 解析 query 参数
        query_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        query_dict = dict(query_pairs)

        # 核心穿透规则：原节点 address 备份写入 host 和 sni，确保 CDN 正确回源
        existing_host = query_dict.get("host")
        existing_sni = query_dict.get("sni")
        query_dict["host"] = existing_host if existing_host else orig_host
        query_dict["sni"] = existing_sni if existing_sni else orig_host

        # 只替换连接地址，端口必须始终保留原节点端口。
        # 优选目标中的 :port 仅用于目标数据去重/展示，不得覆盖节点端口。
        new_host = target["host"]
        new_port = orig_port

        # 格式化 IPv6 netloc
        if ":" in new_host and not new_host.startswith("["):
            formatted_host = f"[{new_host}]"
        else:
            formatted_host = new_host

        new_netloc = f"{userinfo}@{formatted_host}:{new_port}" if userinfo else f"{formatted_host}:{new_port}"

        # 节点重命名：原节点名追加 -[优选地址]
        orig_name = urllib.parse.unquote(parsed.fragment) if parsed.fragment else ""
        target_display = target.get("label") or target["display"]
        new_name = f"{_display_name(orig_host, orig_name)} [{target_display}]"
        # 保留常用字符可读性，对特殊字符转义
        new_fragment = urllib.parse.quote(new_name, safe=" -_[]():/.@")

        new_query = urllib.parse.urlencode(query_dict)
        return urllib.parse.urlunsplit((parsed.scheme, new_netloc, parsed.path, new_query, new_fragment))

    @classmethod
    def transform_vmess_node(cls, uri: str, target: Dict[str, Any]) -> str:
        """
        转换 vmess:// 节点：
        vmess://Base64(JSON)
        穿透规则：
          - add -> target.host
          - port -> target.port or orig_port
          - 原 add 备份写入 host 和 sni 字段
          - ps 追加 -[优选地址]
        """
        if not uri.lower().startswith("vmess://"):
            raise ValueError(f"Not a vmess URI: {uri}")

        b64_part = uri[len("vmess://"):].strip()
        # 补全 Base64 填充
        padding_needed = (-len(b64_part)) % 4
        if padding_needed:
            b64_part += "=" * padding_needed

        try:
            raw_json = base64.b64decode(b64_part.encode("utf-8")).decode("utf-8")
            data = json.loads(raw_json)
        except Exception as e:
            raise ValueError(f"Invalid vmess Base64 JSON payload: {e}") from e

        orig_add = str(data.get("add", "")).strip()

        # 核心穿透规则：原节点 address 备份写入 host 和 sni，确保 CDN 正确回源
        existing_host = str(data.get("host", "")).strip()
        existing_sni = str(data.get("sni", "")).strip()
        data["host"] = existing_host if existing_host else orig_add
        data["sni"] = existing_sni if existing_sni else orig_add

        # 只替换连接地址，端口始终保留原 VMess 节点端口。
        data["add"] = target["host"]

        # 节点重命名：原 ps 追加 -[优选地址]
        orig_ps = str(data.get("ps", "")).strip()
        target_display = target.get("label") or target["display"]
        data["ps"] = f"{_display_name(orig_add, orig_ps)} [{target_display}]"

        # 重新打包为 Base64 JSON
        out_json_bytes = json.dumps(data, ensure_ascii=False).encode("utf-8")
        out_b64 = base64.b64encode(out_json_bytes).decode("utf-8")
        return f"vmess://{out_b64}"

    @classmethod
    def transform_node(cls, uri: str, target: Dict[str, Any]) -> str:
        """
        根据节点协议类型自动分发转换
        """
        uri_clean = uri.strip()
        scheme = uri_clean.split("://", 1)[0].lower() if "://" in uri_clean else ""

        if scheme == "vless":
            return cls.transform_vless_node(uri_clean, target)
        elif scheme == "vmess":
            return cls.transform_vmess_node(uri_clean, target)
        else:
            raise ValueError(f"Unsupported node scheme: {scheme}")

    @classmethod
    def transform_matrix(
        cls,
        raw_nodes: Any,
        preferred_domains: str = "",
        preferred_ips: str = "",
        targets: Optional[List[str]] = None
    ) -> List[str]:
        """
        矩阵组合转换：
        每一个原始节点与每一个优选目标进行笛卡尔积组合生成新节点。
        若无优选目标，则返回原始清洗后的合法节点列表。
        """
        if isinstance(raw_nodes, str):
            node_list = cls.extract_raw_nodes(raw_nodes)
        elif isinstance(raw_nodes, (list, tuple)):
            node_list = dedup_nodes(raw_nodes)
        else:
            node_list = []

        target_list = cls.extract_targets(
            preferred_domains=preferred_domains,
            preferred_ips=preferred_ips,
            targets=targets
        )

        if not node_list:
            return []

        # 如果没有指定任何优选目标，则直接返回原始节点
        if not target_list:
            return node_list

        result_nodes: List[str] = []
        for raw_node in node_list:
            protocol, node_data = _node_compatibility(raw_node)
            if not is_cdn_compatible(protocol, node_data):
                # Incompatible nodes stay exactly one time in the subscription.
                result_nodes.append(_flagged_original_node(raw_node))
                continue
            for target in target_list:
                try:
                    new_node = cls.transform_node(raw_node, target)
                    if new_node:
                        result_nodes.append(new_node)
                except Exception as err:
                    logger.warning(
                        "Node transformation failed for node '%s' with target '%s': %s",
                        raw_node,
                        target.get("display"),
                        err
                    )
            # Protocols without a CDN transformer are retained once, not multiplied.
            if protocol not in {"vless", "vmess"}:
                result_nodes.append(_flagged_original_node(raw_node))
        return dedup_nodes(result_nodes)

    @classmethod
    def to_subscription_base64(cls, nodes: List[str]) -> str:
        """
        将节点列表以 \\n 拼接，UTF-8 编码为 Base64 纯文本字符串
        """
        content = "\n".join(nodes)
        return base64.b64encode(content.encode("utf-8")).decode("utf-8")
