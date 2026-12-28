import base64
import json
import socket

import pytest

from appshelf.android import net


def fake_resolve(*addrs, table=None):
    """getaddrinfo: имя → адреса (table) или одни и те же addrs для любого имени."""
    def resolve(host, port, family=0, type=0, *rest):
        found = table[host] if table is not None else addrs
        return [(socket.AF_INET6 if ":" in a else socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port))
                for a in found]
    return resolve


class Resp:
    def __init__(self, status, headers=None, body=b""):
        self.status, self.headers, self.body = status, {k.lower(): v for k, v in (headers or {}).items()}, body

    def getheader(self, name, default=None):
        return self.headers.get(name.lower(), default)

    def getheaders(self):
        return list(self.headers.items())

    def read(self, n=-1):
        n = len(self.body) if n < 0 else n
        chunk, self.body = self.body[:n], self.body[n:]
        return chunk

    read1 = read

    def close(self):
        pass


class Server:
    """Подставной connect: ответы по очереди, запросы — в .requests (host, ip, method, target, body, headers)."""

    def __init__(self, *responses):
        self.responses, self.requests = list(responses), []

    def __call__(self, host, ip, port, ctx, timeout):
        server = self

        class Conn:
            def request(self, method, target, body=None, headers=None):
                server.requests.append((host, ip, method, target, body, headers or {}))

            def getresponse(self):
                return server.responses.pop(0)

            def close(self):
                pass
        return Conn()


@pytest.mark.parametrize("addr", ["127.0.0.1", "10.1.2.3", "172.16.5.4", "169.254.1.1", "100.64.0.1", "::1",
                                  "fe80::1", "fc00::1", "0.0.0.0", "224.0.0.1", "::ffff:10.0.0.1"])
def test_private_address_blocked_before_connect(addr):
    calls = []
    http = net.Http(resolve=fake_resolve(addr), connect=lambda *a: calls.append(a))
    with pytest.raises(net.BlockedAddress):
        http.head("https://bank.example/app.apk")
    assert calls == []


def test_any_private_address_among_several_blocks():
    server = Server(Resp(200))
    http = net.Http(resolve=fake_resolve("8.8.8.8", "10.0.0.1"), connect=server)
    with pytest.raises(net.BlockedAddress):
        http.head("https://bank.example/app.apk")
    assert server.requests == []


def test_redirect_into_private_network_blocked(tmp_path):
    server = Server(Resp(302, {"Location": "https://intra.example/x.apk"}), Resp(200))
    http = net.Http(resolve=fake_resolve(table={"bank.example": ["8.8.8.8"], "intra.example": ["10.0.0.5"]}),
                    connect=server)
    with pytest.raises(net.BlockedAddress):
        http.download("https://bank.example/app.apk", tmp_path / "x.apk")
    assert len(server.requests) == 1 and not (tmp_path / "x.apk").exists()


def test_relative_redirect_followed():
    server = Server(Resp(301, {"Location": "/apk/new.apk"}), Resp(200, {"ETag": '"e1"', "Content-Length": "5"}))
    meta = net.Http(resolve=fake_resolve("8.8.8.8"), connect=server).head("https://bank.example/old.apk")
    assert [r[3] for r in server.requests] == ["/old.apk", "/apk/new.apk"]
    assert (meta.url, meta.etag, meta.length) == ("https://bank.example/apk/new.apk", '"e1"', 5)


@pytest.mark.parametrize("status", [302, 307, 308])
def test_sensitive_requests_do_not_follow_redirect(status):
    for form in (False, True):
        server = Server(Resp(status, {"Location": "https://other.example/collect"}), Resp(200, {}, b"{}"))
        http = net.Http(resolve=fake_resolve("8.8.8.8"), connect=server)
        if form:
            with pytest.raises(net.FetchError, match=str(status)):
                http.form("https://oauth.example/token", {"client_secret": "secret"}, follow=False)
        else:
            reply, _, _ = http.request("POST", "https://play.example/auth", body=b"Token=secret",
                                        headers={"Authorization": "Bearer secret"}, follow=False)
            assert reply == status
        assert len(server.requests) == 1


def test_download_redirect_keeps_cookie_only_on_same_origin(tmp_path):
    server = Server(Resp(302, {"Location": "/next"}),
                    Resp(307, {"Location": "https://cdn.example/app.apk"}), Resp(200, {}, b"APK"))
    http = net.Http(resolve=fake_resolve("8.8.8.8"), connect=server)
    http.download("https://play.example/start", tmp_path / "app.apk",
                  headers={"Cookie": "download=secret", "authorization": "Bearer secret", "X-App": "1"})
    first, same, other = [r[5] for r in server.requests]
    assert first["Cookie"] == same["Cookie"] == "download=secret"
    assert "Cookie" not in other and "authorization" not in other and other["X-App"] == "1"


def test_too_many_redirects():
    server = Server(*[Resp(302, {"Location": f"https://bank.example/{i}"}) for i in range(10)])
    with pytest.raises(net.FetchError, match="переадресац"):
        net.Http(resolve=fake_resolve("8.8.8.8"), connect=server).head("https://bank.example/0")
    assert len(server.requests) == net.MAX_REDIRECTS + 1


def test_rejects_http_userinfo_and_ip_literal_private():
    http = net.Http(resolve=fake_resolve("8.8.8.8"), connect=Server())
    for url in ["http://a.example/x.apk", "https://u:p@a.example/x.apk", "https://[::1]/x.apk", "ftp://a/x",
                "https:///x.apk", "https://10.0.0.1/x.apk", "https://a.example:99999/x.apk"]:
        with pytest.raises(net.FetchError):
            http.head(url)
    with pytest.raises(net.FetchError):
        net.check_url("http://a.example/x.apk")
    for url in ("https://10.0.0.1/x.apk", "https://[fe80::1]/x.apk", "https://127.0.0.1:8443/x"):
        with pytest.raises(net.BlockedAddress):                 # адрес в ссылке — без резолва, сразу
            net.check_url(url)
    assert net.check_url("https://a.example/x.apk?v=1").hostname == "a.example"
    assert net.check_url("https://8.8.8.8/x.apk").hostname == "8.8.8.8"


def test_redirect_to_http_refused():
    server = Server(Resp(302, {"Location": "http://bank.example/x.apk"}))
    with pytest.raises(net.FetchError, match="https"):
        net.Http(resolve=fake_resolve("8.8.8.8"), connect=server).head("https://bank.example/x.apk")


def test_head_falls_back_to_range_get():
    server = Server(Resp(405), Resp(206, {"ETag": '"e2"', "Last-Modified": "Wed, 28 Oct 2026 10:54:49 GMT",
                                          "Content-Range": "bytes 0-0/176172934"}, b"P"))
    meta = net.Http(resolve=fake_resolve("8.8.8.8"), connect=server).head("https://bank.example/x.apk")
    assert [(r[2], r[5].get("Range")) for r in server.requests] == [("HEAD", None), ("GET", "bytes=0-0")]
    assert (meta.status, meta.etag, meta.last_modified, meta.length) == \
        (206, '"e2"', "Wed, 28 Oct 2026 10:54:49 GMT", 176172934)


def test_head_error_status_is_fetch_error():
    server = Server(Resp(404))
    with pytest.raises(net.FetchError, match="404"):
        net.Http(resolve=fake_resolve("8.8.8.8"), connect=server).head("https://bank.example/x.apk")


def test_download_writes_file_and_meta(tmp_path):
    body = b"0123456789" * 300_000
    server = Server(Resp(200, {"Content-Length": str(len(body)), "Content-Type": "application/octet-stream"}, body))
    meta = net.Http(resolve=fake_resolve("8.8.8.8"), connect=server).download("https://bank.example/x.apk",
                                                                              tmp_path / "x.apk")
    assert (tmp_path / "x.apk").read_bytes() == body
    assert (meta.length, meta.content_type) == (len(body), "application/octet-stream")


def test_download_stops_over_limit(tmp_path):
    server = Server(Resp(200, {}, b"x" * 11))
    with pytest.raises(net.FetchError):
        net.Http(resolve=fake_resolve("8.8.8.8"), connect=server).download(
            "https://bank.example/x.apk", tmp_path / "x.apk", max_bytes=10)
    assert not (tmp_path / "x.apk").exists()


def test_download_refuses_declared_oversize_and_truncated(tmp_path):
    big = Server(Resp(200, {"Content-Length": str(net.MAX_APK + 1)}, b""))
    with pytest.raises(net.FetchError, match="больше"):
        net.Http(resolve=fake_resolve("8.8.8.8"), connect=big).download("https://bank.example/x.apk", tmp_path / "a")
    short = Server(Resp(200, {"Content-Length": "100"}, b"x" * 50))
    with pytest.raises(net.FetchError, match="не полностью"):
        net.Http(resolve=fake_resolve("8.8.8.8"), connect=short).download("https://bank.example/x.apk", tmp_path / "b")
    assert list(tmp_path.iterdir()) == []


def test_download_gives_up_after_deadline(tmp_path):
    """Сервер шлёт по байту раз в 50 с: тайм-аут сокета не срабатывает, а замок скачивания один на сервер."""
    class Slow(Resp):
        def read1(self, n=-1):
            now[0] += 50
            return self.read(1)

        def read(self, n=-1):  # read() ждал бы весь кусок — загрузчик должен брать то, что пришло
            if n != 1:
                raise AssertionError("download читает read(n) вместо read1")
            return super().read(1)

    now = [0.0]
    server = Server(Slow(200, {"Content-Length": "1000"}, b"x" * 1000))
    http = net.Http(resolve=fake_resolve("8.8.8.8"), connect=server, clock=lambda: now[0])
    with pytest.raises(net.FetchError, match="дольше 30 мин"):
        http.download("https://bank.example/x.apk", tmp_path / "x.apk")
    assert not (tmp_path / "x.apk").exists() and now[0] <= net.DOWNLOAD_DEADLINE + 100


def test_request_deadline_covers_redirects():
    """Каждый шаг отвечает в пределах таймаута сокета, но вместе — дольше общего срока: дальше не идём."""
    now = [0.0]
    server = Server(*[Resp(302, {"Location": f"/{i}"}) for i in range(5)], Resp(200))
    timeouts = []

    def connect(host, ip, port, ctx, timeout):
        now[0] += 100
        timeouts.append(timeout)
        return server(host, ip, port, ctx, timeout)

    http = net.Http(resolve=fake_resolve("8.8.8.8"), connect=connect, clock=lambda: now[0])
    with pytest.raises(net.FetchError, match="не уложился в срок"):
        http.head("https://bank.example/x.apk")
    assert len(timeouts) == 3 and timeouts[-1] == 60 and now[0] <= net.REQUEST_DEADLINE


def test_large_body_request_gets_download_deadline():
    """Каталог F-Droid (до 192 МБ) читается через request: срок — как у файла, а не 5 минут на запрос."""
    deadlines = []
    http = net.Http(resolve=fake_resolve("8.8.8.8"), connect=Server(Resp(200), Resp(200)), clock=lambda: 0.0)
    real = http._request

    def spy(*args, deadline=None, **kwargs):
        deadlines.append(deadline)
        return real(*args, deadline=deadline, **kwargs)

    http._request = spy
    http.request("GET", "https://f-droid.example/repo/index-v2.json", max_bytes=192 << 20)
    http.request("GET", "https://bank.example/api.json")
    assert deadlines == [net.DOWNLOAD_DEADLINE, net.REQUEST_DEADLINE]


def test_socket_reads_stop_at_request_deadline():
    """Сервер отдаёт заголовки по кусочку: таймаут каждого чтения — не дальше общего срока, после него — отказ."""
    import http.client

    class Sock(net._Deadline, socket.socket):
        pass

    a, b = socket.socketpair()
    steps = iter([(b"", 0.0), (b"X-Slow: 1\r\n", 290.0), (b"", 301.0)])

    def clock():  # перед каждым чтением сервер досылает строку заголовка, а время идёт
        more, now = next(steps)
        b.sendall(more)
        return now

    sock = Sock(fileno=a.detach())
    sock._operation_timeout, sock.deadline = 60, (300.0, clock)
    try:
        b.sendall(b"HTTP/1.1 200 OK\r\n")
        resp = http.client.HTTPResponse(sock)
        with pytest.raises(TimeoutError, match="не уложился"):
            resp.begin()
        assert sock.gettimeout() == 10
    finally:
        sock.close()
        b.close()


def test_pinned_connection_passes_deadline_to_tls_socket():
    handshakes = []

    class Socket(net._Deadline):
        def settimeout(self, value):
            self.timeout = value

        def do_handshake(self):
            handshakes.append(self.timeout)

    class Ctx:
        def wrap_socket(self, sock, server_hostname, do_handshake_on_connect=True):
            assert (sock, server_hostname) == ("raw", "bank.example")
            assert not do_handshake_on_connect
            return Socket()

    conn = net._PinnedHTTPS("bank.example", "8.8.8.8", 443, Ctx(), 42, lambda *a: "raw")
    conn.deadline = (300.0, lambda: 298.0)
    conn.connect()
    assert handshakes == [2]
    assert (conn.sock.deadline, conn.sock._operation_timeout) == (conn.deadline, 42)
    assert net.Http().ctx.sslsocket_class is net._DeadlineSSLSocket


def test_header_deadline_closes_connection_without_exposing_exception_name():
    from unittest.mock import Mock

    conn = Mock()
    conn.getresponse.side_effect = net._Expired()
    http = net.Http(resolve=fake_resolve("8.8.8.8"), connect=lambda *args: conn, clock=lambda: 0)
    with pytest.raises(net.FetchError, match="не уложился в срок") as exc:
        http.head("https://bank.example/data")
    assert "_Expired" not in str(exc.value)
    conn.close.assert_called_once()


def test_connects_to_vetted_ip_with_host_for_tls():
    server = Server(Resp(200))
    net.Http(resolve=fake_resolve("8.8.8.8"), connect=server).head("https://bank.example/x.apk")
    host, ip, method, target, _, headers = server.requests[0]
    assert (host, ip, method, target) == ("bank.example", "8.8.8.8", "HEAD", "/x.apk")
    assert headers["User-Agent"].startswith("Mozilla/5.0")    # ВТБ отвечает 403 на User-Agent curl


def test_json_get_and_post():
    server = Server(Resp(200, {}, b'{"code": "OK"}'), Resp(200, {}, b'{"body": 1}'))
    http = net.Http(resolve=fake_resolve("8.8.8.8"), connect=server)
    assert http.json("https://api.example/a?q=1", headers={"X-Ver": "1"}) == {"code": "OK"}
    assert http.json("https://api.example/b", body={"appId": 5}) == {"body": 1}
    (_, _, m1, t1, b1, h1), (_, _, m2, _, b2, h2) = server.requests
    assert (m1, t1, b1, h1["X-Ver"]) == ("GET", "/a?q=1", None, "1")
    assert (m2, json.loads(b2), h2["Content-Type"]) == ("POST", {"appId": 5}, "application/json")


def test_form_posts_urlencoded_and_reads_400():
    server = Server(Resp(200, {}, b'{"id_token": "x"}'), Resp(400, {}, b'{"error": "invalid_grant"}'))
    http = net.Http(resolve=fake_resolve("8.8.8.8"), connect=server)
    assert http.form("https://oauth.example/token", {"code": "a b&c", "grant_type": "x"}) == {"id_token": "x"}
    assert http.form("https://oauth.example/token", {"code": "z"}) == {"error": "invalid_grant"}
    _, _, method, target, body, headers = server.requests[0]
    assert (method, target, body) == ("POST", "/token", b"code=a+b%26c&grant_type=x")
    assert headers["Content-Type"] == "application/x-www-form-urlencoded"
    for resp in (Resp(500, {}, b'{"error": "x"}'), Resp(200, {}, b"not json")):
        with pytest.raises(net.FetchError):
            net.Http(resolve=fake_resolve("8.8.8.8"), connect=Server(resp)).form("https://oauth.example/t", {})


def test_request_returns_status_headers_body():
    server = Server(Resp(401, {"WWW-Authenticate": "Bearer"}, b"\x12\x00"), Resp(200, {}, b"x" * 11))
    http = net.Http(resolve=fake_resolve("8.8.8.8"), connect=server)
    status, headers, body = http.request("POST", "https://a.example/fdfe/x?doc=1", headers={"X-A": "1"}, body=b"pb")
    assert (status, headers["www-authenticate"], body) == (401, "Bearer", b"\x12\x00")   # любой статус — как есть
    assert server.requests[0][2:5] == ("POST", "/fdfe/x?doc=1", b"pb") and server.requests[0][5]["X-A"] == "1"
    with pytest.raises(net.FetchError, match="слишком большой"):
        http.request("GET", "https://a.example/big", max_bytes=10)


def test_json_errors():
    for resp in (Resp(400, {}, b'{"code": "BAD"}'), Resp(200, {}, b"not json"),
                 Resp(200, {}, b"[" * (net.MAX_JSON + 1))):
        with pytest.raises(net.FetchError):
            net.Http(resolve=fake_resolve("8.8.8.8"), connect=Server(resp)).json("https://api.example/a")


BROKEN_PEM = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE----------BEGIN CERTIFICATE-----\nMIIC\n" \
             "-----END CERTIFICATE-----\n"


def test_broken_extra_ca_logs_and_works_without_it(tmp_path, capsys):
    ca = tmp_path / "ca.pem"
    ca.write_text(BROKEN_PEM)
    for extra in (ca, tmp_path / "missing.pem"):
        http = net.Http(extra, resolve=fake_resolve("8.8.8.8"), connect=Server(Resp(200, {"ETag": '"1"'})))
        assert http.head("https://bank.example/app.apk").etag == '"1"'
        err = capsys.readouterr().err
        assert "appshelf: APPSHELF_SOURCES_CA" in err and str(extra) in err


class Sock:
    """Подставной сокет до прокси: его ответы — заранее, отправленное — в .sent."""

    def __init__(self, reply: bytes):
        self.reply, self.sent, self.closed = reply, b"", False

    def sendall(self, data):
        self.sent += data

    def recv(self, n):
        chunk, self.reply = self.reply[:n], self.reply[n:]
        return chunk

    def close(self):
        self.closed = True


def dialer(sock, dialed):
    def dial(addr, timeout):
        dialed.append(addr)
        return sock
    return dial


@pytest.mark.parametrize("scheme", ["socks5", "https", "htp"])
def test_unsupported_proxy_is_rejected_before_dial(scheme):
    dialed = []
    with pytest.raises(net.FetchError, match="схема прокси") as error:
        net.tunnel(f"{scheme}://user:secret@proxy.example:1080", "a.example", 443, 5,
                   dialer(Sock(b""), dialed), "de")
    assert not dialed and "secret" not in str(error.value)


def test_connect_tunnel_via_http_proxy():
    sock, dialed = Sock(b"HTTP/1.1 200 Connection established\r\nVia: 1.1 p\r\n\r\n"), []
    got = net.tunnel("http://u:p%40ss@proxy.example:3128", "android.clients.google.com", 443, 5,
                     dialer(sock, dialed))
    assert got is sock and dialed == [("proxy.example", 3128)]
    head = sock.sent.decode()
    assert head.startswith("CONNECT android.clients.google.com:443 HTTP/1.1\r\n")
    assert "Host: android.clients.google.com:443\r\n" in head and head.endswith("\r\n\r\n")
    assert f"Proxy-Authorization: Basic {base64.b64encode(b'u:p@ss').decode()}\r\n" in head
    sock = Sock(b"HTTP/1.0 200 OK\r\n\r\n")
    net.tunnel("http://proxy.example:3128", "a.example", 443, 5, dialer(sock, []))
    assert "Proxy-Authorization" not in sock.sent.decode()


def test_socks5h_sends_hostname_and_auth():
    sock, dialed = Sock(b"\x05\x02" + b"\x01\x00" + b"\x05\x00\x00\x01" + bytes(4) + b"\x00\x00"), []
    got = net.tunnel("socks5h://user:pw@proxy.example:1080", "play.googleapis.com", 443, 5, dialer(sock, dialed))
    assert got is sock and dialed == [("proxy.example", 1080)]
    assert sock.sent == (b"\x05\x02\x00\x02"                        # без проверки и логин/пароль (RFC 1928)
                         + b"\x01\x04user\x02pw"                    # RFC 1929
                         + b"\x05\x01\x00\x03\x13play.googleapis.com\x01\xbb")   # имя узла, не адрес
    sock = Sock(b"\x05\x00" + b"\x05\x00\x00\x03\x04host\x01\xbb")  # без пароля; адрес ответа — именем
    net.tunnel("socks5h://proxy.example:1080", "a.example", 443, 5, dialer(sock, []))
    assert sock.sent == b"\x05\x01\x00" + b"\x05\x01\x00\x03\x09a.example\x01\xbb"


def test_socks5h_sends_idn_as_ascii():
    sock = Sock(b"\x05\x00\x05\x00\x00\x01" + bytes(6))
    net.tunnel("socks5h://proxy.example:1080", "пример.рф", 443, 5, dialer(sock, []))
    name = b"xn--e1afmkfd.xn--p1ai"
    assert sock.sent == b"\x05\x01\x00\x05\x01\x00\x03" + bytes([len(name)]) + name + b"\x01\xbb"


@pytest.mark.parametrize("host", ["a" * 64 + ".example", "\ud800.example", ".".join(["a" * 63] * 4) + ".a"])
def test_socks5h_invalid_hostname_is_fetch_error_and_closes_socket(host):
    sock = Sock(b"\x05\x00")
    with pytest.raises(net.FetchError, match="имя узла"):
        net.tunnel("socks5h://user:secret@proxy.example:1080", host, 443, 5, dialer(sock, []), "de")
    assert sock.closed


def test_proxy_failure_no_direct_fallback():
    dialed, resolved = [], []

    def refuse(addr, timeout):
        dialed.append(addr)
        raise ConnectionRefusedError(111, "Connection refused")
    http = net.Http(proxy="socks5h://user:s3cret@proxy.example:1080", proxy_name="de", dial=refuse,
                    resolve=lambda *a: resolved.append(a) or [])
    with pytest.raises(net.FetchError) as e:
        http.json("https://android.clients.google.com/x")
    assert "прокси de недоступен" in str(e.value) and "s3cret" not in str(e.value)
    assert dialed == [("proxy.example", 1080)] and resolved == []            # прямого соединения не было
    for url, reply in (("socks5h://user:s3cret@proxy.example:1080", b"\x05\x02\x01\x01"),   # пароль не принят
                       ("socks5h://proxy.example:1080", b"\x05\x00\x05\x05\x00\x01"),       # отказ в соединении
                       ("socks5h://proxy.example:1080", b"\x05\xff"),
                       ("http://user:s3cret@proxy.example:3128", b"HTTP/1.1 407 Proxy Auth\r\n\r\n"),
                       ("http://proxy.example:3128", b"")):                                 # оборвал
        sock = Sock(reply)
        with pytest.raises(net.FetchError) as e:
            net.Http(proxy=url, proxy_name="de", dial=dialer(sock, [])).json("https://play.googleapis.com/x")
        assert str(e.value).startswith("прокси de недоступен") and "s3cret" not in str(e.value)
        assert sock.closed


def test_unresolvable_name_is_fetch_error():
    def resolve(*a):
        raise socket.gaierror("no such name")
    with pytest.raises(net.FetchError, match="не найден"):
        net.Http(resolve=resolve, connect=Server()).head("https://nope.example/x.apk")


def test_unicode_request_and_bad_redirect_are_handled():
    server = Server(Resp(302, {"Location": "https://["}))
    http = net.Http(resolve=fake_resolve("8.8.8.8"), connect=server)
    with pytest.raises(net.FetchError):
        http.head("https://bank.example/Я.apk?имя=1%20")
    assert server.requests[0][3] == "/%D0%AF.apk?%D0%B8%D0%BC%D1%8F=1%20"
    http.resolve = lambda *a: (_ for _ in ()).throw(UnicodeError())
    with pytest.raises(net.FetchError):
        http.head("https://invalid.example/a")
