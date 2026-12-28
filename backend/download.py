"""Public-only, DNS-pinned downloads. Redirects are validated independently.

A download tries several network routes in turn: the proxy a browser would use (HTTPS_PROXY /
HTTP_PROXY or the OS settings), a direct connection, the system SOCKS proxy, then loopback ports
of running proxy tools and the usual default proxy ports. A route is abandoned only on network failures; HTTP
answers such as 404 are final. Through a proxy the proxy resolves the hostname, so pinning only
holds for direct connections; the pre-flight public_target check still applies to every hop.
"""
import base64
import importlib.util
import ipaddress
import re
import socket
import ssl
import subprocess
import http.client
from collections import namedtuple
from contextlib import contextmanager
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit, urljoin, urlunsplit
from urllib.request import getproxies, proxy_bypass
from fastapi import HTTPException

MAX_BYTES = 60 * 1024 * 1024
TIMEOUT = 20
CONNECT_TIMEOUT = 10
# Bot checks and WAFs answer with an HTML challenge instead of the file. These statuses
# trigger a retry through a browser-fingerprint client rather than a hard failure.
BLOCKED = (403, 429, 451, 503)
REDIRECTS = (301, 302, 303, 307, 308)
BLOCKED_HINT = '网站拦截了自动下载（HTTP {status}）。请在浏览器中打开链接，下载 PDF 后用“选择 PDF”上传'
NOT_PDF = '链接返回的是网页而不是 PDF，页面里也没有找到 PDF 地址（citation_pdf_url）。请确认链接指向 PDF 文件，或在浏览器中下载后上传'
STATUS_HINTS = {401: '需要登录才能访问', 402: '需要付费订阅才能访问', 404: '文件不存在，请检查链接', 410: '文件已被删除'}
# Default ports of common proxy tools: Clash / Clash Verge, v2rayN, ShadowsocksX-NG, Surge, v2rayA.
LOCAL_PROXY_PORTS = (7890, 7897, 7891, 10809, 10808, 1087, 1080, 6152, 6153, 20171, 20170)
PROXY_PROCESSES = re.compile(r'mihomo|clash|verge|v2ray|xray|sing-?box|hysteria|trojan|ss-?local|shadowsocks|surge|shadowrocket|stash|nekoray|nekobox|privoxy', re.I)

Route = namedtuple('Route', 'label proxy')
DIRECT = Route('直连', None)


class _Retry(Exception):
    """The attempt was refused or served a challenge page; another transport may do better."""

    def __init__(self, status, detail):
        self.status, self.detail = status, detail


class _Unreachable(Exception):
    """The route could not carry the request at all; another route may."""

    def __init__(self, reason):
        self.reason = reason


def public_target(url):
    p = urlsplit(url)
    if p.scheme not in ('http', 'https') or not p.hostname or p.username or p.password:
        raise HTTPException(400, '只支持不带账号密码的公开 http/https 链接')
    if p.port not in (None, 80, 443):
        raise HTTPException(400, '只支持 80 和 443 端口的链接')
    try:
        addresses = socket.getaddrinfo(p.hostname, p.port or (443 if p.scheme == 'https' else 80), type=socket.SOCK_STREAM)
    except OSError:
        raise HTTPException(400, f'无法解析域名 {p.hostname}，请检查链接拼写和网络连接')
    if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
        raise HTTPException(400, '出于安全考虑，不能下载内网、本机或保留地址')
    return p, addresses[0][4][0]


def _proxy_url(value, default_scheme='http'):
    proxy = urlsplit(value if '://' in value else f'{default_scheme}://{value}')
    if proxy.scheme in ('socks5', 'socks'):
        proxy = proxy._replace(scheme='socks5h')
    return proxy if proxy.scheme in ('http', 'socks5h') and proxy.hostname else None


def system_proxy(parsed):
    """The proxy a browser on this machine would use for this URL, or None."""
    if proxy_bypass(parsed.hostname):
        return None
    value = getproxies().get(parsed.scheme)
    return _proxy_url(value) if value else None


def _proxy_ports():
    """Loopback ports opened by running proxy tools, whatever port they were configured with."""
    try:
        out = subprocess.run(['lsof', '-nP', '-iTCP', '-sTCP:LISTEN', '+c', '0', '-F', 'cn'], capture_output=True, text=True, timeout=3).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    ports, command = [], ''
    for line in out.splitlines():
        if line.startswith('c'):
            command = line[1:]
        elif line.startswith('n') and PROXY_PROCESSES.search(command):
            host, _, port = line[1:].rpartition(':')
            if host in ('127.0.0.1', '*', '[::1]', 'localhost') and port.isdigit() and int(port) not in ports:
                ports.append(int(port))
    return ports


def _local_proxy(port):
    """The proxy URL a loopback port speaks, or None when nothing listens there.

    A SOCKS5 greeting gets an answer from SOCKS and mixed ports; HTTP proxies wait for more
    bytes and time out, so trying SOCKS on them would stall for the whole connect timeout.
    """
    try:
        sock = socket.create_connection(('127.0.0.1', port), timeout=0.3)
    except OSError:  # Windows times out on closed loopback ports instead of refusing.
        return None
    with sock:
        try:
            sock.settimeout(0.5)
            sock.sendall(b'\x05\x01\x00')
            socks = sock.recv(2)[:1] == b'\x05'
        except OSError:
            socks = False
    return urlsplit(f'{"socks5h" if socks and browser_available() else "http"}://127.0.0.1:{port}')


def _routes(parsed):
    """Yield network routes lazily, so local ports are probed only after earlier routes fail."""
    if proxy_bypass(parsed.hostname):
        yield DIRECT
        return
    configured = system_proxy(parsed)
    if configured:
        yield Route(f'系统代理 {configured.netloc}', configured)
    yield DIRECT
    seen = {configured.netloc} if configured else set()
    proxies = getproxies()
    # macOS reports its SOCKS proxy with an http:// prefix; ALL_PROXY usually carries its own scheme.
    socks = proxies.get('socks', '').replace('http://', 'socks5h://', 1)
    for value in (socks, proxies.get('all')):
        proxy = _proxy_url(value) if value else None
        if proxy and proxy.netloc not in seen:
            seen.add(proxy.netloc)
            yield Route(f'系统{" SOCKS " if proxy.scheme == "socks5h" else ""}代理 {proxy.netloc}', proxy)
    for port in dict.fromkeys(_proxy_ports() + list(LOCAL_PROXY_PORTS)):
        if f'127.0.0.1:{port}' in seen:
            continue
        seen.add(f'127.0.0.1:{port}')
        proxy = _local_proxy(port)
        if proxy:
            yield Route(f'本机代理 127.0.0.1:{port}{"（SOCKS）" if proxy.scheme == "socks5h" else ""}', proxy)


def _proxy_auth(proxy):
    if not proxy.username:
        return {}
    token = base64.b64encode(f'{unquote(proxy.username)}:{unquote(proxy.password or "")}'.encode()).decode()
    return {'Proxy-Authorization': 'Basic ' + token}


def _network_error(error, parsed, proxy):
    """Explain a transport failure in terms the reader can act on."""
    names = {c.__name__ for c in type(error).__mro__}
    text = str(error).lower()
    host = parsed.hostname
    if names & {'TimeoutError', 'timeout', 'Timeout'} or 'timed out' in text:
        reason = f'连接 {host} 超时'
    elif proxy and (names & {'ProxyError', 'ConnectionRefusedError'} or 'tunnel' in text or 'proxy' in text):
        reason = f'代理无法连接 {host}（{str(error)[:120]}）'
    elif names & {'SSLError', 'CertificateVerifyError'}:
        reason = f'与 {host} 建立 HTTPS 连接失败（证书或 TLS 握手错误）'
    elif 'ConnectionRefusedError' in names:
        reason = f'{host} 拒绝了连接'
    elif names & {'ConnectionResetError', 'RemoteDisconnected'} or 'reset' in text:
        reason = f'与 {host} 的连接被中断'
    elif names & {'DNSError', 'gaierror'}:
        reason = f'无法解析域名 {host}'
    else:
        reason = f'网络错误（{type(error).__name__}：{str(error)[:120]}）'
    return _Unreachable(reason)


def _unreachable_error(host, failures):
    lines = '\n'.join(f'· {route.label}：{reason}' for route, reason in failures)
    if any(route.proxy for route, _ in failures):
        hint = '请确认代理软件正在运行、规则或节点能访问该网站；也可以在浏览器中下载 PDF 后用“选择 PDF”上传。'
    else:
        hint = '本机没有找到可用的代理，该网站在当前网络下可能无法直连。请开启代理软件后重试，或在浏览器中下载 PDF 后上传。'
    return HTTPException(400, f'无法下载 {host} 上的文件，已尝试的网络路径都失败了：\n{lines}\n{hint}')


def _status_error(status):
    hint = STATUS_HINTS.get(status) or ('服务器内部错误，请稍后重试' if status >= 500 else '')
    return f'服务器返回 HTTP {status}' + (f'：{hint}' if hint else '')


def browser_available():
    try:
        return importlib.util.find_spec('curl_cffi') is not None
    except (ImportError, ValueError):  # A broken or half-installed module is as good as missing.
        return False


class PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, ip, port):
        super().__init__(host, port, timeout=TIMEOUT, context=ssl.create_default_context())
        self.ip = ip

    def connect(self):
        raw = socket.create_connection((self.ip, self.port), CONNECT_TIMEOUT)
        raw.settimeout(self.timeout)
        self.sock = self._context.wrap_socket(raw, server_hostname=self.host)


class Metadata(HTMLParser):
    def __init__(self):
        super().__init__()
        self.pdf = None
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'meta' and a.get('name', '').lower() == 'citation_pdf_url':
            self.pdf = a.get('content')


@contextmanager
def _pinned(url, parsed, ip, proxy=None):
    """Plain HTTP/1.1 request; without a proxy it goes to the address that passed the SSRF check."""
    port = parsed.port or (443 if parsed.scheme == 'https' else 80)
    target = urlunsplit(('', '', parsed.path or '/', parsed.query, ''))
    headers = {'Host': parsed.netloc, 'User-Agent': 'LocalResearchReader/1.0', 'Accept-Encoding': 'identity'}
    if proxy is None:
        conn = PinnedHTTPS(parsed.hostname, ip, port) if parsed.scheme == 'https' else http.client.HTTPConnection(ip, port, timeout=TIMEOUT)
    elif parsed.scheme == 'https':
        conn = http.client.HTTPSConnection(proxy.hostname, proxy.port or 80, timeout=TIMEOUT, context=ssl.create_default_context())
        conn.set_tunnel(parsed.hostname, port, headers=_proxy_auth(proxy))
    else:
        conn = http.client.HTTPConnection(proxy.hostname, proxy.port or 80, timeout=TIMEOUT)
        target = urlunsplit((parsed.scheme, parsed.netloc, parsed.path or '/', parsed.query, ''))
        headers.update(_proxy_auth(proxy))
    try:
        conn.request('GET', target, headers=headers)
        response = conn.getresponse()
        headers = {k.lower(): v for k, v in response.getheaders()}
        yield response.status, headers, _chunks(response.read)
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise _network_error(error, parsed, proxy)
    finally:
        conn.close()


@contextmanager
def _browser(url, parsed, ip, proxy=None):
    """Same request with a real Chrome TLS/HTTP2 fingerprint, which passes more bot checks.

    Without a proxy the hostname is pinned to the pre-checked address, so impersonation
    cannot be turned into a DNS-rebinding request.
    """
    from curl_cffi import requests
    from curl_cffi.const import CurlOpt
    port = parsed.port or (443 if parsed.scheme == 'https' else 80)
    session = requests.Session(impersonate='chrome', trust_env=False)
    try:
        if proxy is None:
            session.curl.setopt(CurlOpt.RESOLVE, [f'{parsed.hostname}:{port}:{f"[{ip}]" if ":" in ip else ip}'])
        response = session.get(url, allow_redirects=False, timeout=(CONNECT_TIMEOUT, TIMEOUT), stream=True, proxy=urlunsplit(proxy) if proxy else None)
        yield response.status_code, {k.lower(): v for k, v in response.headers.items()}, response.iter_content(65536)
    except (OSError, ValueError) as error:
        raise _network_error(error, parsed, proxy)
    finally:
        session.close()


def _chunks(read):
    while chunk := read(65536):
        yield chunk


def _fetch(url, get, metadata, progress, route):
    """Follow redirects with one transport and route; every hop is re-validated by public_target."""
    for _ in range(6):
        parsed, ip = public_target(url)
        progress({'stage': 'connect', 'host': parsed.hostname, 'via': route.label})
        with get(url, parsed, ip, route.proxy) as (status, headers, body):
            if status in REDIRECTS:
                location = headers.get('location')
                if not location:
                    raise HTTPException(400, '服务器返回了没有目标地址的跳转')
                url = urljoin(url, location)
                continue
            if status != 200:
                if status in BLOCKED:
                    raise _Retry(status, BLOCKED_HINT.format(status=status))
                raise HTTPException(400, _status_error(status))
            size = headers.get('content-length', '')
            total = int(size) if size.isdigit() else None
            if total and total > MAX_BYTES:
                raise HTTPException(413, f'PDF 有 {total / 1024 / 1024:.0f} MB，超过 60 MB 上限')
            chunks, received = [], 0
            progress({'stage': 'download', 'received': 0, 'total': total})
            for chunk in body:
                received += len(chunk)
                if received > MAX_BYTES:
                    raise HTTPException(413, '下载内容超过 60 MB 上限')
                chunks.append(chunk)
                progress({'stage': 'download', 'received': received, 'total': total})
            data = b''.join(chunks)
            if data.lstrip().startswith(b'%PDF-'):
                return data, url
            if metadata:
                parser = Metadata()
                parser.feed(data.decode('utf-8', errors='replace'))
                if parser.pdf:
                    return _via(urljoin(url, parser.pdf), False, progress, route)
            raise _Retry(200, NOT_PDF)
    raise HTTPException(400, '跳转次数过多，链接可能失效')


def _via(url, metadata, progress, route):
    """One route: a plain request first, then a browser fingerprint if the site refuses it."""
    if route.proxy is None or route.proxy.scheme == 'http':
        try:
            return _fetch(url, _pinned, metadata, progress, route)
        except _Retry as blocked:
            if not browser_available():
                raise HTTPException(400, blocked.detail)
            progress({'stage': 'retry', 'status': blocked.status})
    elif not browser_available():
        raise _Unreachable('SOCKS 代理需要 curl_cffi，请重新安装依赖')
    try:
        return _fetch(url, _browser, metadata, progress, route)
    except _Retry as retried:
        raise HTTPException(400, retried.detail)


def download(url, metadata=True, progress=None):
    """Fetch a PDF over the first network route that reaches the site.

    ``progress`` receives dicts with a ``stage`` of connect, retry, reroute, or download.
    """
    progress = progress or (lambda event: None)
    p = urlsplit(url)
    if p.hostname in ('arxiv.org', 'www.arxiv.org') and p.path.startswith('/abs/'):
        url = urlunsplit(('https', 'arxiv.org', '/pdf/' + p.path[5:], '', ''))
    parsed, _ = public_target(url)
    failures = []
    for route in _routes(parsed):
        if failures:
            progress({'stage': 'reroute', 'failed': failures[-1][0].label, 'reason': failures[-1][1], 'via': route.label})
        try:
            return _via(url, metadata, progress, route)
        except _Unreachable as error:
            failures.append((route, error.reason))
    raise _unreachable_error(parsed.hostname, failures)
