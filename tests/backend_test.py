import json
import os
import socket
import sys
import threading
import time
from contextlib import contextmanager
from importlib.machinery import ModuleSpec
from types import ModuleType, SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

import pymupdf
import pytest
from curl_cffi.requests.errors import RequestsError
from fastapi import HTTPException
from fastapi.testclient import TestClient
from backend import download as download_module
from backend.app import create_app
from backend.download import download, public_target


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.delenv('DEEPSEEK_API_KEY', raising=False)
    return TestClient(create_app(tmp_path / 'data', tmp_path / 'config/settings.json'))


def upload(client):
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), 'Real PDF research evidence.')
        pdf.new_page().insert_text((72, 72), 'Second page conclusion.')
        raw = pdf.tobytes()
    result = client.post('/api/papers/upload', files={'file': ('Research.pdf', raw, 'application/pdf')})
    assert result.status_code == 200, result.text
    return result.json()


def banner_pdf():
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((72, 40), 'Published as a conference paper at ICLR 2021', fontsize=10)
        page.insert_text((72, 110), 'Deformable DETR: Deformable Transformers', fontsize=18)
        page.insert_text((72, 134), 'for End-to-End Object Detection', fontsize=18)
        return pdf.tobytes()


def test_title_ignores_venue_banner(client):
    paper = client.post('/api/papers/upload', files={'file': ('banner.pdf', banner_pdf(), 'application/pdf')}).json()
    assert paper['title'] == 'Deformable DETR: Deformable Transformers for End-to-End Object Detection'


def split_title_pdf():
    """A title set in two sizes, with the space between words a span of its own."""
    size = 24
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((72, 110), 'Beta', fontsize=25)
        page.insert_text((72, 140), 'Gamma:', fontsize=size)
        x = 72 + pymupdf.get_text_length('Gamma:', fontsize=size)
        page.insert_text((x, 140), ' ', fontsize=size)
        page.insert_text((x + 1, 140), 'Delta', fontsize=size)
        page.insert_text((72, 170), 'Physical Intelligence', fontsize=11)
        return pdf.tobytes()


def test_title_keeps_explicit_spaces_and_joins_two_sizes(client):
    paper = client.post('/api/papers/upload', files={'file': ('split.pdf', split_title_pdf(), 'application/pdf')}).json()
    assert paper['title'] == 'Beta Gamma: Delta'


def test_startup_repairs_legacy_titles_once(client, tmp_path):
    with pymupdf.open() as pdf:
        pdf.new_page()
        blank = pdf.tobytes()
    banner = client.post('/api/papers/upload', files={'file': ('banner.pdf', banner_pdf(), 'application/pdf')}).json()
    scanned = client.post('/api/papers/upload', files={'file': ('scan.pdf', blank, 'application/pdf')}).json()
    papers = client.app.state.data_dir / 'papers'
    for paper, legacy in ((banner, 'Published as a conference paper at ICLR 2021'), (scanned, 'Scanned Paper Title')):
        path = papers / paper['id'] / 'paper.json'
        meta = json.loads(path.read_text())
        meta['title'] = legacy
        del meta['title_version']
        path.write_text(json.dumps(meta))
    (papers / banner['id'] / 'fulltext.md').write_text('# Published as a conference paper at ICLR 2021\n\nbody')

    def restart():
        with TestClient(create_app(tmp_path / 'data', tmp_path / 'config/settings.json')) as restarted:
            return {p['id']: p['title'] for p in restarted.get('/api/papers').json()}

    titles = restart()
    assert titles[banner['id']] == 'Deformable DETR: Deformable Transformers for End-to-End Object Detection'
    assert titles[scanned['id']] == 'Scanned Paper Title'
    assert (papers / banner['id'] / 'fulltext.md').read_text() == '# Deformable DETR: Deformable Transformers for End-to-End Object Detection\n\nbody'
    path = papers / banner['id'] / 'paper.json'
    path.write_text(json.dumps({**json.loads(path.read_text()), 'title': 'Renamed by hand'}))
    assert restart()[banner['id']] == 'Renamed by hand'


def test_metadata_title_wins(client):
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 120), 'Visible Heading On The Page', fontsize=20)
        pdf.set_metadata({'title': 'The Real Metadata Title'})
        raw = pdf.tobytes()
    paper = client.post('/api/papers/upload', files={'file': ('ignored-filename.pdf', raw, 'application/pdf')}).json()
    assert paper['title'] == 'The Real Metadata Title'


def test_pdf_annotations_history(client):
    paper = upload(client)
    id = paper['id']
    assert paper['page_count'] == 2
    assert client.get('/api/papers').json()[0]['id'] == id
    assert client.get(f'/api/papers/{id}/pdf').content.startswith(b'%PDF-')
    pages = client.get(f'/api/papers/{id}/text').json()['pages']
    assert 'research evidence' in pages[0]['text']
    assert 'conclusion' in client.get(f'/api/papers/{id}/text?page=2').json()['pages'][0]['text']
    assert client.get(f'/api/papers/{id}/text?page=3').status_code == 400
    annotation = client.post(f'/api/papers/{id}/annotations', json={'page': 1, 'text': 'evidence', 'note': 'check this', 'rects': [{'x': 0.1, 'y': 0.2, 'width': 0.3, 'height': 0.02}]}).json()
    assert client.get(f'/api/papers/{id}/annotations').json()[0]['note'] == 'check this'
    folder = client.app.state.data_dir / 'papers' / id
    assert '[p.2]' in (folder / 'fulltext.md').read_text(encoding='utf-8')
    assert json.loads((folder / 'annotations.json').read_text())[0]['id'] == annotation['id']
    response = client.post(f'/api/papers/{id}/chat', json={'message': 'Explain this', 'selection': {'text': 'evidence', 'page': 1, 'rects': []}})
    assert response.headers['content-type'].startswith('text/event-stream')
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]
    assert events[-1]['type'] == 'error'
    assert events[-1]['code'] == 'setup_required'
    assert not any(e['type'] == 'delta' for e in events)
    assert client.get(f'/api/papers/{id}/messages').json()[0]['role'] == 'user'
    assert client.delete(f'/api/papers/{id}/annotations/{annotation["id"]}').status_code == 200
    assert client.get(f'/api/papers/{id}/annotations').json() == []


@pytest.mark.parametrize('url', ['file:///etc/passwd', 'http://127.0.0.1/x', 'http://[::1]/x', 'http://169.254.169.254/', 'http://user:password@example.com/x', 'http://example.com:8080/x'])
def test_ssrf(client, url):
    assert client.post('/api/papers/import', json={'url': url}).status_code == 400


def test_mixed_dns_is_rejected():
    with patch('socket.getaddrinfo', return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('8.8.8.8', 80)), (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('10.0.0.1', 80))]):
        with pytest.raises(HTTPException):
            public_target('http://example.com')


real_routes = download_module._routes


@pytest.fixture(autouse=True)
def direct_only(monkeypatch):
    """Keep download tests off this machine's proxies; route tests use real_routes explicitly."""
    monkeypatch.setattr('backend.download._routes', lambda parsed: iter([download_module.DIRECT]))


def transport(status, body=b'', headers=None, seen=None):
    """A fake download transport; ``seen`` records the pinned address it was handed."""
    @contextmanager
    def get(url, parsed, ip, proxy=None):
        if seen is not None:
            seen.append(ip)
        yield status, headers or {}, iter([body])
    get.status, get.body = status, body
    return get


def no_network(url, *args):
    raise AssertionError(f'unexpected network access to {url}')


def fake_targets(monkeypatch, reject=()):
    def target(url):
        parsed = urlsplit(url)
        if parsed.hostname in reject:
            raise HTTPException(400, 'Private, local, or reserved URL addresses are forbidden')
        return parsed, '93.184.216.34'
    monkeypatch.setattr('backend.download.public_target', target)


def test_plain_pdf_needs_no_fallback(monkeypatch):
    fake_targets(monkeypatch)
    monkeypatch.setattr('backend.download._pinned', transport(200, b'%PDF-1.7 direct'))
    monkeypatch.setattr('backend.download._browser', no_network)
    assert download('https://example.org/paper.pdf') == (b'%PDF-1.7 direct', 'https://example.org/paper.pdf')


@pytest.mark.parametrize('status', [403, 429, 451, 503])
def test_blocked_site_retries_with_browser_fingerprint(monkeypatch, status):
    fake_targets(monkeypatch)
    seen = []
    monkeypatch.setattr('backend.download._pinned', transport(status))
    monkeypatch.setattr('backend.download._browser', transport(200, b'%PDF-1.7 blocked site', seen=seen))
    data, final = download('https://www.pi.website/download/pistar06.pdf')
    assert data == b'%PDF-1.7 blocked site'
    assert final == 'https://www.pi.website/download/pistar06.pdf'
    assert seen == ['93.184.216.34'], 'the fallback must reuse the address that passed the SSRF check'


def test_challenge_page_without_metadata_retries_with_browser_fingerprint(monkeypatch):
    fake_targets(monkeypatch)
    monkeypatch.setattr('backend.download._pinned', transport(200, b'<html><title>Vercel Security Checkpoint</title></html>'))
    monkeypatch.setattr('backend.download._browser', transport(200, b'%PDF-1.7 from browser'))
    assert download('https://www.pi.website/download/pistar06.pdf')[0] == b'%PDF-1.7 from browser'


def test_other_failures_do_not_retry(monkeypatch):
    fake_targets(monkeypatch)
    monkeypatch.setattr('backend.download._pinned', transport(404))
    monkeypatch.setattr('backend.download._browser', no_network)
    with pytest.raises(HTTPException) as error:
        download('https://example.org/missing.pdf')
    assert error.value.detail == '服务器返回 HTTP 404：文件不存在，请检查链接'


def test_both_transports_blocked_explains_manual_upload(monkeypatch):
    fake_targets(monkeypatch)
    monkeypatch.setattr('backend.download._pinned', transport(429))
    monkeypatch.setattr('backend.download._browser', transport(429))
    with pytest.raises(HTTPException) as error:
        download('https://www.pi.website/download/pistar06.pdf')
    assert error.value.status_code == 400
    assert '429' in error.value.detail
    assert '上传' in error.value.detail


def test_fallback_size_limit_still_applies(monkeypatch):
    fake_targets(monkeypatch)
    monkeypatch.setattr('backend.download.MAX_BYTES', 8)
    monkeypatch.setattr('backend.download._pinned', transport(429))
    monkeypatch.setattr('backend.download._browser', transport(200, b'%PDF-1.7 way too large'))
    with pytest.raises(HTTPException) as error:
        download('https://www.pi.website/download/pistar06.pdf')
    assert error.value.status_code == 413


def test_fallback_redirect_is_checked_per_hop(monkeypatch):
    fake_targets(monkeypatch, reject={'127.0.0.1'})
    monkeypatch.setattr('backend.download._pinned', transport(429))
    monkeypatch.setattr('backend.download._browser', transport(302, headers={'location': 'http://127.0.0.1/secret.pdf'}))
    with pytest.raises(HTTPException) as error:
        download('https://www.pi.website/download/pistar06.pdf')
    assert error.value.status_code == 400
    assert 'Private' in error.value.detail


def test_missing_curl_cffi_degrades_to_the_upload_hint(monkeypatch):
    fake_targets(monkeypatch)
    monkeypatch.setattr('backend.download._pinned', transport(429))
    monkeypatch.setattr('backend.download._browser', no_network)
    monkeypatch.setattr('backend.download.browser_available', lambda: False)
    with pytest.raises(HTTPException) as error:
        download('https://www.pi.website/download/pistar06.pdf')
    assert '上传' in error.value.detail


def fake_curl_cffi(monkeypatch, session):
    """Install a stand-in curl_cffi so the fallback transport is exercised without network."""
    fake = ModuleType('curl_cffi')
    fake.__spec__ = ModuleSpec('curl_cffi', None)
    fake.requests = SimpleNamespace(Session=session)
    constants = ModuleType('curl_cffi.const')
    constants.__spec__ = ModuleSpec('curl_cffi.const', None)
    constants.CurlOpt = SimpleNamespace(RESOLVE='RESOLVE')
    monkeypatch.setitem(sys.modules, 'curl_cffi', fake)
    monkeypatch.setitem(sys.modules, 'curl_cffi.const', constants)


def test_fallback_network_error_is_a_clean_400(monkeypatch):
    fake_targets(monkeypatch)
    monkeypatch.setattr('backend.download._pinned', transport(429))

    class Session:
        curl = SimpleNamespace(setopt=lambda *args: None)

        def __init__(self, **kwargs):
            pass

        def get(self, url, **kwargs):
            raise RequestsError('connection reset')

        def close(self):
            pass

    fake_curl_cffi(monkeypatch, Session)
    with pytest.raises(HTTPException) as error:
        download('https://www.pi.website/download/pistar06.pdf')
    assert error.value.status_code == 400
    assert '· 直连：与 www.pi.website 的连接被中断' in error.value.detail


def test_download_reports_progress_and_the_fallback(monkeypatch):
    fake_targets(monkeypatch)
    monkeypatch.setattr('backend.download._pinned', transport(429))
    monkeypatch.setattr('backend.download._browser', transport(200, b'%PDF-1.7 body', headers={'content-length': '13'}))
    events = []
    download('https://www.pi.website/download/pi1.pdf', progress=events.append)
    assert [e['stage'] for e in events] == ['connect', 'retry', 'connect', 'download', 'download']
    assert events[0]['via'] == '直连'
    assert events[1]['status'] == 429
    assert events[-1] == {'stage': 'download', 'received': 13, 'total': 13}


def unreachable_on(*labels):
    """A transport that cannot get through on the named routes and serves a PDF elsewhere."""
    proxies = []

    @contextmanager
    def get(url, parsed, ip, proxy=None):
        proxies.append(proxy)
        if (proxy.netloc if proxy else '直连') in labels:
            raise download_module._Unreachable(f'连接 {parsed.hostname} 超时')
        yield 200, {}, iter([b'%PDF-1.7 rerouted'])
    get.proxies = proxies
    return get


def two_routes(monkeypatch):
    proxy = urlsplit('http://127.0.0.1:7890')
    monkeypatch.setattr('backend.download._routes', lambda parsed: iter([download_module.DIRECT, download_module.Route('本机代理 127.0.0.1:7890', proxy)]))
    return proxy


def test_unreachable_route_falls_through_to_the_next(monkeypatch):
    fake_targets(monkeypatch)
    proxy = two_routes(monkeypatch)
    get = unreachable_on('直连')
    monkeypatch.setattr('backend.download._pinned', get)
    events = []
    assert download('https://www.pi.website/x.pdf', progress=events.append)[0] == b'%PDF-1.7 rerouted'
    assert get.proxies == [None, proxy]
    assert {'stage': 'reroute', 'failed': '直连', 'reason': '连接 www.pi.website 超时', 'via': '本机代理 127.0.0.1:7890'} in events


def test_http_errors_do_not_try_other_routes(monkeypatch):
    fake_targets(monkeypatch)
    two_routes(monkeypatch)
    calls = []

    @contextmanager
    def not_found(url, parsed, ip, proxy=None):
        calls.append(proxy)
        yield 404, {}, iter([b''])

    monkeypatch.setattr('backend.download._pinned', not_found)
    with pytest.raises(HTTPException):
        download('https://example.org/missing.pdf')
    assert calls == [None]


def test_every_route_failing_lists_each_reason(monkeypatch):
    fake_targets(monkeypatch)
    two_routes(monkeypatch)
    monkeypatch.setattr('backend.download._pinned', unreachable_on('直连', '127.0.0.1:7890'))
    with pytest.raises(HTTPException) as error:
        download('https://www.pi.website/x.pdf')
    assert '· 直连：连接 www.pi.website 超时' in error.value.detail
    assert '· 本机代理 127.0.0.1:7890：连接 www.pi.website 超时' in error.value.detail
    assert '代理软件' in error.value.detail


def test_direct_only_failure_suggests_a_proxy(monkeypatch):
    fake_targets(monkeypatch)
    monkeypatch.setattr('backend.download._pinned', unreachable_on('直连'))
    with pytest.raises(HTTPException) as error:
        download('https://www.pi.website/x.pdf')
    assert '本机没有找到可用的代理' in error.value.detail


def test_timeout_is_reported_as_unreachable(monkeypatch):
    def timeout(*args, **kwargs):
        raise TimeoutError('timed out')

    monkeypatch.setattr('backend.download.PinnedHTTPS.connect', timeout)
    with pytest.raises(download_module._Unreachable) as error:
        with download_module._pinned('https://www.pi.website/x.pdf', urlsplit('https://www.pi.website/x.pdf'), '76.76.21.142'):
            pass
    assert error.value.reason == '连接 www.pi.website 超时'


def clear_proxy_env(monkeypatch):
    for name in ('HTTPS_PROXY', 'https_proxy', 'HTTP_PROXY', 'http_proxy', 'NO_PROXY', 'no_proxy', 'ALL_PROXY', 'all_proxy'):
        monkeypatch.delenv(name, raising=False)


def test_system_proxy_honours_environment(monkeypatch):
    clear_proxy_env(monkeypatch)
    monkeypatch.setenv('HTTPS_PROXY', '127.0.0.1:7890')
    monkeypatch.setenv('NO_PROXY', 'internal.example')
    assert download_module.system_proxy(urlsplit('https://www.pi.website/a.pdf')).netloc == '127.0.0.1:7890'
    assert download_module.system_proxy(urlsplit('https://internal.example/a.pdf')) is None
    monkeypatch.setenv('HTTPS_PROXY', 'socks5://127.0.0.1:1080')
    assert download_module.system_proxy(urlsplit('https://www.pi.website/a.pdf')).scheme == 'socks5h'


def test_routes_try_configured_then_direct_then_running_proxy_tools(monkeypatch):
    clear_proxy_env(monkeypatch)
    monkeypatch.setenv('HTTPS_PROXY', 'http://127.0.0.1:1')
    monkeypatch.setattr('backend.download._proxy_ports', lambda: [20542, 1])
    probed = []
    monkeypatch.setattr('backend.download._local_proxy', lambda port: probed.append(port) or (urlsplit(f'http://127.0.0.1:{port}') if port == 20542 else None))
    routes = real_routes(urlsplit('https://www.pi.website/a.pdf'))
    assert [r.label for r in routes] == ['系统代理 127.0.0.1:1', '直连', '本机代理 127.0.0.1:20542']
    assert probed[0] == 20542 and 1 not in probed, 'ports already tried as configured proxies are skipped'


def test_routes_are_lazy(monkeypatch):
    clear_proxy_env(monkeypatch)
    monkeypatch.setenv('HTTPS_PROXY', 'http://127.0.0.1:1')
    monkeypatch.setattr('backend.download._proxy_ports', no_network)
    routes = real_routes(urlsplit('https://www.pi.website/a.pdf'))
    assert next(routes).label == '系统代理 127.0.0.1:1'
    assert next(routes) == download_module.DIRECT


def test_proxy_ports_come_from_proxy_processes(monkeypatch):
    listing = 'p1\ncmihomo\nn127.0.0.1:20542\nn127.0.0.1:15945\nn*:7890\np2\ncpostgres\nn127.0.0.1:5432\np3\nccom.docker.backend\nn127.0.0.1:2375\n'
    monkeypatch.setattr('backend.download.subprocess.run', lambda *args, **kwargs: SimpleNamespace(stdout=listing))
    assert download_module._proxy_ports() == [20542, 15945, 7890]


def test_proxy_ports_without_lsof(monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError('lsof')

    monkeypatch.setattr('backend.download.subprocess.run', missing)
    assert download_module._proxy_ports() == []


def serve_once(reply):
    """A loopback listener that answers the first bytes it receives with ``reply`` (or stays silent)."""
    server = socket.create_server(('127.0.0.1', 0))

    def handle():
        conn, _ = server.accept()
        with conn:
            conn.recv(16)
            if reply:
                conn.sendall(reply)
            time.sleep(1)
        server.close()

    threading.Thread(target=handle, daemon=True).start()
    return server.getsockname()[1]


def test_local_proxy_detects_the_protocol(monkeypatch):
    monkeypatch.setattr('backend.download.browser_available', lambda: True)
    assert download_module._local_proxy(serve_once(b'\x05\x00')).scheme == 'socks5h'
    assert download_module._local_proxy(serve_once(b'')).scheme == 'http'
    assert download_module._local_proxy(serve_once(b'HTTP/1.1 400 Bad Request\r\n\r\n')).scheme == 'http'
    closed = socket.create_server(('127.0.0.1', 0))
    port = closed.getsockname()[1]
    closed.close()
    assert download_module._local_proxy(port) is None


def test_local_proxy_ignores_ports_that_time_out(monkeypatch):
    def timeout(*args, **kwargs):
        raise TimeoutError('timed out')

    monkeypatch.setattr('backend.download.socket.create_connection', timeout)
    assert download_module._local_proxy(7890) is None


def test_browser_transport_uses_the_proxy_instead_of_pinning(monkeypatch):
    recorded = {}

    class Session:
        def __init__(self, **kwargs):
            recorded['trust_env'] = kwargs.get('trust_env')
            self.curl = SimpleNamespace(setopt=lambda *args: recorded.setdefault('options', []).append(args))

        def get(self, url, **kwargs):
            recorded['proxy'] = kwargs.get('proxy')
            return SimpleNamespace(status_code=200, headers={}, iter_content=lambda size: iter([b'%PDF-1.7']))

        def close(self):
            pass

    fake_curl_cffi(monkeypatch, Session)
    with download_module._browser('https://example.org/paper.pdf', urlsplit('https://example.org/paper.pdf'), '93.184.216.34', urlsplit('socks5h://127.0.0.1:1080')) as (status, headers, body):
        assert b''.join(body) == b'%PDF-1.7'
    assert recorded['proxy'] == 'socks5h://127.0.0.1:1080'
    assert recorded['trust_env'] is False, 'routes decide the proxy, not environment variables'
    assert 'options' not in recorded


def test_import_stream_reports_progress_then_paper(client):
    raw = client.get(upload(client)['pdf_url']).content

    def fake_download(url, progress=None):
        progress({'stage': 'connect', 'host': 'example.org', 'proxy': False})
        progress({'stage': 'download', 'received': len(raw), 'total': len(raw)})
        return raw, 'https://example.org/paper.pdf'

    with patch('backend.app.download', fake_download):
        response = client.post('/api/papers/import/stream', json={'url': 'https://example.org/paper.pdf'})
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]
    assert [e.get('stage', e['type']) for e in events] == ['connect', 'download', 'process', 'done']
    assert events[-1]['content']['page_count'] == 2


def test_import_stream_reports_the_failure_reason(client):
    with patch('backend.app.download', side_effect=HTTPException(400, '服务器返回 HTTP 404：文件不存在，请检查链接')):
        response = client.post('/api/papers/import/stream', json={'url': 'https://example.org/missing.pdf'})
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]
    assert events == [{'type': 'error', 'content': '服务器返回 HTTP 404：文件不存在，请检查链接'}]


def test_browser_transport_pins_the_resolved_address(monkeypatch):
    recorded = {}

    class Curl:
        def setopt(self, option, value):
            recorded.setdefault('options', []).append((option, value))

    class Response:
        status_code = 200
        headers = {'content-type': 'application/pdf'}

        def iter_content(self, size):
            yield b'%PDF-1.7 pinned'

    class Session:
        def __init__(self, **kwargs):
            recorded['impersonate'] = kwargs.get('impersonate')
            self.curl = Curl()

        def get(self, url, **kwargs):
            recorded['allow_redirects'] = kwargs.get('allow_redirects')
            return Response()

        def close(self):
            recorded['closed'] = True

    fake_curl_cffi(monkeypatch, Session)
    with download_module._browser('https://example.org/paper.pdf', urlsplit('https://example.org/paper.pdf'), '93.184.216.34') as (status, headers, body):
        assert b''.join(body) == b'%PDF-1.7 pinned'
    assert recorded['impersonate'] == 'chrome'
    assert recorded['allow_redirects'] is False
    assert recorded['options'] == [('RESOLVE', ['example.org:443:93.184.216.34'])]
    assert recorded['closed'] is True


def test_settings_origin_and_extension(client, tmp_path):
    assert not client.get('/api/settings').json()['has_api_key']
    with patch('backend.download.public_target'):
        result = client.put('/api/settings', json={'api_key': 'secret-for-test'})
    assert result.json() == {'has_api_key': True, 'model': 'deepseek-flash', 'base_url': 'https://api.deepseek.com/anthropic'}
    settings_file = tmp_path / 'config/settings.json'
    if os.name == 'nt':
        # Windows st_mode exposes the read-only flag, not POSIX permissions.
        assert settings_file.stat().st_mode & 0o200
    else:
        assert settings_file.stat().st_mode & 0o777 == 0o600
    assert 'secret-for-test' not in client.get('/api/health').text
    assert 'secret-for-test' not in client.get('/api/settings').text
    extension = {'Origin': 'chrome-extension://' + 'a' * 32}
    assert client.get('/api/capture-token', headers=extension).status_code == 403
    assert client.post('/api/papers/import', json={'url': 'http://127.0.0.1'}, headers=extension).status_code == 403
    token = client.get('/api/capture-token').json()['token']
    extension['X-Capture-Token'] = token
    # Passed token authorization, then rejected unsafe destination.
    assert client.post('/api/papers/import', json={'url': 'http://127.0.0.1'}, headers=extension).status_code == 400
    assert client.put('/api/settings', json={'api_key': 'evil'}, headers={'Origin': 'https://evil.example'}).status_code == 403
    assert client.get('/api/health', headers={'Host': 'evil.example'}).status_code == 403
    assert client.options('/api/papers/import', headers={'Origin': extension['Origin'], 'Access-Control-Request-Method': 'POST', 'Access-Control-Request-Headers': 'X-Capture-Token,Content-Type'}).status_code == 200


def test_invalid_pdf_and_ids(client):
    assert client.post('/api/papers/upload', files={'file': ('bad.pdf', b'not a pdf')}).status_code == 400
    assert client.get('/api/papers/' + 'a' * 32 + '/pdf').status_code == 404
    assert client.get('/api/unknown').status_code == 404
