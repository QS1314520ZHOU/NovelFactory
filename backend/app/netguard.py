"""出站 URL 安全校验：市场采集防 SSRF、模型 base_url 私网限制。

口径：
- 市场采集只允许公网地址；回环/私网/链路本地/保留地址一律拒绝。
  本地联调可用环境变量 NF_MARKET_COLLECT_ALLOW_HOSTS=host:port[,host:port]
  精确放行（仅建议测试环境使用）。
- 模型 base_url 允许回环（本机 Ollama / mock 服务是正常用法，风险见 README），
  非回环私网地址默认拒绝，设置 NF_ALLOW_PRIVATE_MODEL_URL=1 后放行
  （例如局域网内的推理服务器）。
注意：DNS 解析校验与实际连接之间仍有 TOCTOU（DNS rebinding）残余风险，
本地单机工具场景下以解析校验 + 重定向逐跳校验为主防线。
"""
from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
from urllib.parse import urlparse


def _allow_hosts() -> set[str]:
    raw = os.environ.get("NF_MARKET_COLLECT_ALLOW_HOSTS", "")
    return {h.strip().lower() for h in raw.split(",") if h.strip()}


def _host_port(parsed) -> str:
    host = (parsed.hostname or "").lower()
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return f"{host}:{port}"


def _resolve_ips(host: str) -> list[ipaddress._BaseAddress]:
    infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    ips = []
    for info in infos:
        sockaddr = info[4]
        try:
            ips.append(ipaddress.ip_address(sockaddr[0]))
        except ValueError:
            continue
    return ips


def _check_url_shape(parsed, url: str) -> None:
    try:
        _ = parsed.port  # 非法端口（:99999/:abc）在此抛 ValueError，统一转业务错误
    except ValueError:
        raise ValueError("URL 端口非法") from None
    if parsed.username or parsed.password:
        raise ValueError("URL 不得内嵌用户名/密码凭据")
    if parsed.fragment:
        raise ValueError("URL 不得包含 fragment")
    if any(c in (url or "") for c in ("\\", " ", "\t", "\r", "\n")):
        raise ValueError("URL 包含非法字符")


def _is_translated_ip(ip) -> bool:
    # NAT64 / SIIT 翻译前缀内嵌 IPv4，is_global 可能为 True，显式拒绝
    return isinstance(ip, ipaddress.IPv6Address) and (
        ip in ipaddress.ip_network("64:ff9b::/96")
        or ip in ipaddress.ip_network("64:ff9b:1::/48")
        or ip in ipaddress.ip_network("::ffff:0:0/96"))


def validate_http_url(url: str, *, allow_empty: bool = True) -> str:
    """来源/发布 URL 入库校验（只验形状不解析 DNS）：http/https+主机名，
    无内嵌凭据/fragment/控制字符。违规抛 ValueError，返回 strip 后 URL。"""
    text = str(url or "").strip()
    if not text:
        if allow_empty:
            return ""
        raise ValueError("链接不能为空")
    text = text.split("#", 1)[0]  # 分享链接常带片段，去掉即可不拒绝
    if len(text) > 4096:
        raise ValueError("链接过长")
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("链接必须以 http:// 或 https:// 开头")
    _check_url_shape(parsed, text)
    if not parsed.hostname:
        raise ValueError("URL 缺少主机名")
    return text


def is_valid_http_url(url: str) -> bool:
    try:
        return bool(validate_http_url(url, allow_empty=False))
    except ValueError:
        return False


def sanitize_url_for_log(url: str) -> str:
    """日志/落库用：只保留 scheme+host+path，去掉凭据与 query。"""
    try:
        p = urlparse(url or "")
        host = p.hostname or ""
        try:
            port_val = p.port
        except ValueError:
            port_val = None  # 非法端口不抛错、直接省略
        port = f":{port_val}" if port_val else ""
        return f"{p.scheme}://{host}{port}{p.path}"
    except Exception:
        return "(invalid-url)"


def normalize_url_path(url: str) -> str:
    """规范化 URL 路径点段（/a/../private → /private），防 robots 规则绕过。"""
    import posixpath
    p = urlparse(url or "")
    path = p.path or "/"
    trailing = path.endswith("/")
    norm = posixpath.normpath(path)
    if not norm.startswith("/"):
        norm = "/" + norm
    if trailing and not norm.endswith("/"):
        norm += "/"
    return p._replace(path=norm).geturl()


def is_loopback_host(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    if host in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


async def validate_public_url(url: str) -> None:
    """市场采集用：只允许公网 http/https。违规抛 ValueError。"""
    parsed = urlparse(url or "")
    if parsed.scheme not in ("http", "https"):
        raise ValueError("仅支持 http/https 公开页面")
    _check_url_shape(parsed, url)
    host = parsed.hostname
    if not host:
        raise ValueError("URL 缺少主机名")
    if _host_port(parsed) in _allow_hosts():
        return
    if is_loopback_host(host):
        raise ValueError("禁止采集回环地址（SSRF 防护）")
    try:
        literal = ipaddress.ip_address(host)
        ips = [literal]
    except ValueError:
        try:
            ips = await asyncio.to_thread(_resolve_ips, host)
        except OSError as e:
            raise ValueError(f"域名解析失败：{e}") from e
    if not ips:
        raise ValueError("域名解析无结果")
    for ip in ips:
        if _is_translated_ip(ip) or not ip.is_global:
            raise ValueError(f"禁止采集非公网地址 {ip}（SSRF 防护）")


def validate_model_base_url(url: str, *, resolve_dns: bool = False) -> None:
    """模型 base_url 校验：回环允许，非回环私网默认拒绝。违规抛 ValueError。"""
    parsed = urlparse(url or "")
    if parsed.scheme not in ("http", "https"):
        raise ValueError("接口地址必须以 http:// 或 https:// 开头")
    _check_url_shape(parsed, url)
    if parsed.query:
        raise ValueError("接口地址不得包含查询参数")
    host = parsed.hostname
    if not host:
        raise ValueError("接口地址缺少主机名")
    if os.environ.get("NF_ALLOW_PRIVATE_MODEL_URL") == "1":
        return
    if is_loopback_host(host):
        return
    ips: list[ipaddress._BaseAddress] = []
    try:
        ips = [ipaddress.ip_address(host)]
    except ValueError:
        if resolve_dns:
            try:
                ips = _resolve_ips(host)
            except OSError as e:
                raise ValueError(f"接口地址域名解析失败，拒绝保存：{e}") from e
            if not ips:
                raise ValueError("接口地址域名解析无结果，拒绝保存")
    for ip in ips:
        if ip.is_loopback:
            continue
        if _is_translated_ip(ip) or not ip.is_global:
            raise ValueError(
                "base_url 指向非回环私网地址，默认拒绝；如确为局域网推理服务，"
                "请设置环境变量 NF_ALLOW_PRIVATE_MODEL_URL=1 后重试")
