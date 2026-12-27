"""S4 — SMTP relay SSRF guard + error-oracle scrub (hosted mode).

The per-tenant SMTP relay is dialed with raw smtplib (not the pinned httpx
transport), so none of the SSRF machinery applies. In multi mode the relay
address must be a public host on a standard SMTP port, and the test route must
not leak the connection's error detail (a port/banner oracle). Single mode is
unchanged: localhost/LAN relays and arbitrary ports stay legal, and the
operator keeps the raw error text.
"""

import socket
import ssl
import threading

import pytest
from fastapi.testclient import TestClient

import security
from database import get_db, init_db
from feed_parser import SSRFError, resolve_public_host


@pytest.fixture
def multi_client(monkeypatch, tmp_path):
    """A signed-in multi-mode TestClient over a fresh temp DB."""
    import app as app_module

    monkeypatch.setattr(app_module.settings, "MULTI", True)
    monkeypatch.setattr(app_module.settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(app_module.settings, "SESSION_SECRET", "s" * 40)
    monkeypatch.setattr(app_module.settings, "STATE_SECRET", "s" * 40)
    monkeypatch.setattr("database.DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr(app_module, "_smtp_test_attempts", {})
    init_db()

    with get_db() as db:
        db.execute(
            "INSERT INTO users (id, email, password_hash, email_verified)"
            " VALUES (42, 'u42@example.com', '', 1)"
        )
    c = TestClient(app_module.app)
    c.cookies.set("feedecho_session", security.sign_session(42, "u42@example.com"))
    return app_module, c


def _save(c, host="smtp.gmail.com", port="587"):
    return c.post(
        "/api/settings/smtp",
        data={
            "smtp_host": host,
            "smtp_port": port,
            "smtp_from_email": "a@example.com",
            "smtp_from_name": "FeedEcho",
        },
        follow_redirects=False,
    )


class TestSmtpSaveSsrFGuard:
    def test_private_ip_host_rejected(self, multi_client):
        _, c = multi_client
        r = _save(c, host="10.0.0.5")
        assert r.status_code == 400
        assert "public hostname" in r.text

    def test_loopback_host_rejected(self, multi_client):
        _, c = multi_client
        r = _save(c, host="127.0.0.1")
        assert r.status_code == 400
        assert "public hostname" in r.text

    def test_hostname_resolving_to_private_rejected(self, multi_client, monkeypatch):
        app_module, c = multi_client

        def _block(url):
            raise SSRFError("Blocked: private/reserved")

        monkeypatch.setattr(app_module, "validate_outbound_url", _block)
        r = _save(c, host="internal.example.com")
        assert r.status_code == 400
        assert "public hostname" in r.text

    def test_non_smtp_port_rejected(self, multi_client, monkeypatch):
        app_module, c = multi_client
        monkeypatch.setattr(app_module, "validate_outbound_url", lambda u: u)
        r = _save(c, port="22")
        assert r.status_code == 400
        assert "25, 465, 587, or 2525" in r.text

    def test_public_host_on_smtp_port_accepted(self, multi_client, monkeypatch):
        app_module, c = multi_client
        monkeypatch.setattr(app_module, "validate_outbound_url", lambda u: u)
        r = _save(c, host="smtp.gmail.com", port="587")
        assert r.status_code == 303

    def test_malformed_host_returns_400_not_500(self, multi_client):
        _, c = multi_client
        # Unbracketed IPv6 makes urlparse raise ValueError on .hostname —
        # the guard must catch it and return 400, not a 500.
        r = _save(c, host="::1")
        assert r.status_code == 400
        assert "public hostname" in r.text

    def test_private_ip_not_reached_by_the_guard_passthrough(self, multi_client, monkeypatch):
        """The SSRF rejection happens before any DB write; a rejected save
        must not persist a partial row."""
        app_module, c = multi_client
        r = _save(c, host="169.254.169.254")
        assert r.status_code == 400
        with get_db() as db:
            row = db.execute(
                "SELECT value FROM settings WHERE key = 'smtp_host' AND user_id = 42"
            ).fetchone()
        assert row is None, "rejected save must not persist smtp_host"


class TestSmtpTestRoute:
    def test_error_detail_scrubbed(self, multi_client, monkeypatch):
        app_module, c = multi_client
        monkeypatch.setattr(app_module, "validate_outbound_url", lambda u: u)
        _save(c, host="smtp.gmail.com", port="587")

        def _revealing(to_email, user_id=1):
            return False, "Connection refused to 10.0.0.5:22 (got a non-SMTP banner)"

        monkeypatch.setattr(app_module, "test_smtp_connection", _revealing)
        r = c.post("/api/settings/smtp/test", data={"test_email": "x@example.com"})
        body = r.json()
        assert body["success"] is False
        assert "Connection refused" not in body["message"]
        assert body["message"] == "SMTP connection failed. Check the server settings and try again."

    def test_throttled_after_limit(self, multi_client, monkeypatch):
        app_module, c = multi_client
        monkeypatch.setattr(
            app_module, "test_smtp_connection", lambda to, user_id=1: (True, "sent")
        )
        for _ in range(app_module._SMTP_TEST_LIMIT):
            c.post("/api/settings/smtp/test", data={"test_email": "x@example.com"})
        r = c.post("/api/settings/smtp/test", data={"test_email": "x@example.com"})
        body = r.json()
        assert body["success"] is False
        assert "Too many test attempts" in body["message"]

    def test_success_passes_through_unscrubbed(self, multi_client, monkeypatch):
        app_module, c = multi_client
        monkeypatch.setattr(
            app_module, "test_smtp_connection", lambda to, user_id=1: (True, "Test email sent to x@example.com")
        )
        r = c.post("/api/settings/smtp/test", data={"test_email": "x@example.com"})
        body = r.json()
        assert body["success"] is True
        assert "x@example.com" in body["message"]

    def test_dial_time_revalidation_rejects_now_private_host(self, multi_client, monkeypatch):
        """Save-time validation passes (public), but at dial time the host
        resolves private — _send_via must refuse rather than dial it."""
        import email_sender

        app_module, c = multi_client
        monkeypatch.setattr(app_module, "validate_outbound_url", lambda u: u)
        _save(c, host="smtp.gmail.com", port="587")

        def _now_private(host):
            raise SSRFError("Blocked: private/reserved")

        monkeypatch.setattr(email_sender, "resolve_public_host", _now_private)
        r = c.post("/api/settings/smtp/test", data={"test_email": "x@example.com"})
        body = r.json()
        assert body["success"] is False
        assert "SMTP connection failed" in body["message"]

    def test_bucket_cap_refuses_new_ips_under_spray(self, multi_client, monkeypatch):
        """At the tracked-IP ceiling a brand-new source is refused (fail-closed),
        so a source-IP spray cannot grow the bucket map unboundedly."""
        app_module, _ = multi_client
        monkeypatch.setattr(app_module, "_SMTP_TEST_MAX_IPS", 2)
        monkeypatch.setattr(app_module, "_smtp_last_sweep", 0.0)
        monkeypatch.setattr(app_module, "_smtp_test_attempts", {})

        assert app_module._check_and_record_smtp_test("1.1.1.1") is False
        assert app_module._check_and_record_smtp_test("2.2.2.2") is False
        # Third distinct IP hits the cap → refused.
        assert app_module._check_and_record_smtp_test("3.3.3.3") is True
        # An already-tracked IP still proceeds (under its own per-IP limit).
        assert app_module._check_and_record_smtp_test("1.1.1.1") is False


class TestSingleModeUnchanged:
    @pytest.fixture
    def single_client(self, monkeypatch, tmp_path):
        import app as app_module

        monkeypatch.setattr(app_module.settings, "MULTI", False)
        monkeypatch.setattr(app_module.settings, "AUTH_TOKEN", None)
        monkeypatch.setattr("database.DB_PATH", str(tmp_path / "test.db"))
        init_db()
        return app_module, TestClient(app_module.app)

    def test_lan_host_and_arbitrary_port_accepted(self, single_client):
        _, c = single_client
        r = _save(c, host="localhost", port="1025")
        assert r.status_code == 303

    def test_error_detail_not_scrubbed(self, single_client, monkeypatch):
        app_module, c = single_client
        _save(c, host="localhost", port="1025")

        def _revealing(to_email, user_id=1):
            return False, "Connection refused to localhost:1025"

        monkeypatch.setattr(app_module, "test_smtp_connection", _revealing)
        r = c.post("/api/settings/smtp/test", data={"test_email": "x@example.com"})
        body = r.json()
        assert body["success"] is False
        assert "Connection refused" in body["message"]


class TestResolvePublicHost:
    def test_public_hostname_returns_pinned_ip(self, monkeypatch):
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda host, port, *a, **kw: [
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 0))
            ],
        )
        assert resolve_public_host("smtp.example.com") == "93.184.216.34"

    def test_dual_stack_prefers_ipv4(self, monkeypatch):
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda host, port, *a, **kw: [
                (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("2606:2800:220:1::1", 0, 0, 0)),
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 0)),
            ],
        )
        assert resolve_public_host("dual.example.com") == "93.184.216.34"

    def test_ipv6_only_hostname_returns_ipv6(self, monkeypatch):
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda host, port, *a, **kw: [
                (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("2606:2800:220:1::1", 0, 0, 0)),
            ],
        )
        assert resolve_public_host("v6.example.com") == "2606:2800:220:1::1"

    def test_mixed_public_and_private_rejected(self, monkeypatch):
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda host, port, *a, **kw: [
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 0)),
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 0)),
            ],
        )
        with pytest.raises(SSRFError, match="private/reserved"):
            resolve_public_host("mixed.example.com")

    def test_unresolvable_hostname_rejected(self, monkeypatch):
        def _fail(*args, **kwargs):
            raise socket.gaierror(1, "Name or service not known")

        monkeypatch.setattr(socket, "getaddrinfo", _fail)
        with pytest.raises(SSRFError, match="cannot resolve"):
            resolve_public_host("missing.invalid")

    def test_literal_public_ipv4_skips_dns(self, monkeypatch):
        def _no_dns(*args, **kwargs):
            raise AssertionError("literal IP should not trigger DNS lookup")

        monkeypatch.setattr(socket, "getaddrinfo", _no_dns)
        assert resolve_public_host("93.184.216.34") == "93.184.216.34"

    @pytest.mark.parametrize("addr", ["127.0.0.1", "10.0.0.1", "169.254.169.254", "100.64.0.1"])
    def test_literal_private_ipv4_rejected(self, addr):
        with pytest.raises(SSRFError, match="private/reserved"):
            resolve_public_host(addr)

    @pytest.mark.parametrize("addr", ["2606:2800:220:1::1", "[2606:2800:220:1::1]"])
    def test_literal_public_ipv6_raw_and_bracketed(self, addr, monkeypatch):
        def _no_dns(*args, **kwargs):
            raise AssertionError("literal IPv6 should not trigger DNS lookup")

        monkeypatch.setattr(socket, "getaddrinfo", _no_dns)
        assert resolve_public_host(addr) == "2606:2800:220:1::1"

    @pytest.mark.parametrize("addr", ["::1", "[::1]", "fc00::1", "[fe80::1]"])
    def test_literal_private_ipv6_rejected(self, addr):
        with pytest.raises(SSRFError, match="private/reserved"):
            resolve_public_host(addr)

    @pytest.mark.parametrize(
        "bad",
        [
            "",
            "   ",
            "smtp.example.com:587",
            "user:pass@smtp.example.com",
            "smtp.example.com/path",
            "http://smtp.example.com",
            "bad host.example.com",
            "[not-an-ip]",
        ],
    )
    def test_malformed_hosts_rejected(self, bad):
        with pytest.raises(SSRFError):
            resolve_public_host(bad)


class _FakeSMTPSocket:
    """Minimal in-memory socket speaking enough SMTP for _send_via tests."""

    def __init__(self, responses: list[bytes]):
        self._responses = list(responses)
        self.sent: list[bytes] = []
        self.closed = False

    def makefile(self, mode="r"):
        outer = self

        class _Reader:
            def readline(self_r, size=-1):
                if outer._responses:
                    return outer._responses.pop(0)
                return b""

            def close(self_r):
                pass

        return _Reader()

    def sendall(self, data: bytes):
        self.sent.append(data)

    def settimeout(self, timeout):
        pass

    def close(self):
        self.closed = True


class TestSmtpIpPinning:
    def test_dns_rebinding_dials_pinned_ip_not_loopback(self, monkeypatch):
        """If DNS returns a public IP on the first lookup and 127.0.0.1 on
        subsequent lookups, _send_via must dial the pinned public IP and never
        re-resolve or connect to 127.0.0.1."""
        import email_sender

        monkeypatch.setattr(email_sender.settings, "MULTI", True)

        dns_calls = []
        orig_getaddrinfo = socket.getaddrinfo

        def rebinding_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
            if host == "rebind-test.example":
                call_num = len(dns_calls) + 1
                ip = "93.184.216.34" if call_num == 1 else "127.0.0.1"
                dns_calls.append((call_num, port, ip))
                return [
                    (socket.AF_INET, type or socket.SOCK_STREAM, proto or socket.IPPROTO_TCP, "", (ip, int(port or 0)))
                ]
            return orig_getaddrinfo(host, port, family, type, proto, flags)

        monkeypatch.setattr(socket, "getaddrinfo", rebinding_getaddrinfo)

        dialed = []

        def fake_create_connection(address, timeout=None, source_address=None):
            dialed.append(address)
            return _FakeSMTPSocket([
                b"220 rebind-test.example ESMTP\r\n",
                b"250-rebind-test.example\r\n",
                b"250 SIZE 1024\r\n",
                b"250 OK\r\n",
                b"250 OK\r\n",
                b"354 End data\r\n",
                b"250 Queued\r\n",
                b"221 Bye\r\n",
            ])

        monkeypatch.setattr(socket, "create_connection", fake_create_connection)

        cfg = {
            "host": "rebind-test.example",
            "port": 2525,
            "username": "",
            "password": "",
            "from_email": "from@example.com",
            "from_name": "FeedEcho",
            "use_tls": False,
        }
        email_sender._send_via(cfg, "to@example.com", "Test", "Hello")

        assert len(dns_calls) == 1
        assert dialed == [("93.184.216.34", 2525)]

    def test_api_smtp_test_blocks_dns_rebinding_against_local_listener(self, multi_client, monkeypatch):
        """End-to-end check: save + test with a rebinding DNS stub (public on
        calls 1-2, 127.0.0.1 on call 3+) must not perform a third DNS lookup or
        connect to a local listener on 127.0.0.1."""
        _, c = multi_client

        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)
        listener.settimeout(0.05)
        accepted = []
        stop = threading.Event()

        def _accept_loop():
            while not stop.is_set():
                try:
                    conn, addr = listener.accept()
                    accepted.append(addr)
                    conn.close()
                except socket.timeout:
                    continue
                except OSError:
                    break

        t = threading.Thread(target=_accept_loop, daemon=True)
        t.start()

        try:
            dns_calls = []
            orig_getaddrinfo = socket.getaddrinfo

            def rebinding_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
                if host == "rebind-test.example":
                    call_num = len(dns_calls) + 1
                    ip = "93.184.216.34" if call_num <= 2 else "127.0.0.1"
                    dns_calls.append((call_num, port, ip))
                    return [
                        (socket.AF_INET, type or socket.SOCK_STREAM, proto or socket.IPPROTO_TCP, "", (ip, int(port or 0)))
                    ]
                return orig_getaddrinfo(host, port, family, type, proto, flags)

            monkeypatch.setattr(socket, "getaddrinfo", rebinding_getaddrinfo)

            dialed = []

            def fake_create_connection(address, timeout=None, source_address=None):
                dialed.append(address)
                raise OSError("Simulated connect failure to public IP")

            monkeypatch.setattr(socket, "create_connection", fake_create_connection)

            save_resp = _save(c, host="rebind-test.example", port="2525")
            assert save_resp.status_code == 303

            test_resp = c.post("/api/settings/smtp/test", data={"test_email": "x@example.com"})
            assert test_resp.status_code == 200
            assert len(dns_calls) == 2
            assert dialed == [("93.184.216.34", 2525)]
            assert accepted == []
        finally:
            stop.set()
            t.join(timeout=1)
            listener.close()

    def test_implicit_tls_preserves_original_hostname_for_sni(self, monkeypatch):
        """Port 465 implicit TLS dials the pinned IP but passes cfg['host'] as
        server_hostname to SSLContext.wrap_socket."""
        import email_sender

        monkeypatch.setattr(email_sender.settings, "MULTI", True)
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda host, port, *a, **kw: [
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 0))
            ],
        )

        dialed = []
        wrap_calls = []

        def fake_create_connection(address, timeout=None, source_address=None):
            dialed.append(address)
            return _FakeSMTPSocket([
                b"220 mail.example.com ESMTP\r\n",
                b"250-mail.example.com\r\n",
                b"250 SIZE 1024\r\n",
                b"250 OK\r\n",
                b"250 OK\r\n",
                b"354 End data\r\n",
                b"250 Queued\r\n",
                b"221 Bye\r\n",
            ])

        class _FakeContext:
            def wrap_socket(self, sock, server_hostname=None):
                wrap_calls.append(server_hostname)
                return sock

        monkeypatch.setattr(socket, "create_connection", fake_create_connection)
        monkeypatch.setattr(ssl, "create_default_context", lambda: _FakeContext())

        cfg = {
            "host": "mail.example.com",
            "port": 465,
            "username": "",
            "password": "",
            "from_email": "from@example.com",
            "from_name": "FeedEcho",
            "use_tls": True,
        }
        email_sender._send_via(cfg, "to@example.com", "Test", "Hello")

        assert dialed == [("93.184.216.34", 465)]
        assert wrap_calls == ["mail.example.com"]

    def test_starttls_preserves_original_hostname_for_sni(self, monkeypatch):
        """Port 587 STARTTLS dials the pinned IP but passes cfg['host'] as
        server_hostname to SSLContext.wrap_socket during STARTTLS."""
        import email_sender

        monkeypatch.setattr(email_sender.settings, "MULTI", True)
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda host, port, *a, **kw: [
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 0))
            ],
        )

        dialed = []
        wrap_calls = []

        def fake_create_connection(address, timeout=None, source_address=None):
            dialed.append(address)
            return _FakeSMTPSocket([
                b"220 mail.example.com ESMTP\r\n",
                b"250-mail.example.com\r\n",
                b"250 STARTTLS\r\n",
                b"220 Ready to start TLS\r\n",
                b"250-mail.example.com\r\n",
                b"250 SIZE 1024\r\n",
                b"250 OK\r\n",
                b"250 OK\r\n",
                b"354 End data\r\n",
                b"250 Queued\r\n",
                b"221 Bye\r\n",
            ])

        class _FakeContext:
            def wrap_socket(self, sock, server_hostname=None):
                wrap_calls.append(server_hostname)
                return sock

        monkeypatch.setattr(socket, "create_connection", fake_create_connection)
        monkeypatch.setattr(ssl, "create_default_context", lambda: _FakeContext())

        cfg = {
            "host": "mail.example.com",
            "port": 587,
            "username": "",
            "password": "",
            "from_email": "from@example.com",
            "from_name": "FeedEcho",
            "use_tls": True,
        }
        email_sender._send_via(cfg, "to@example.com", "Test", "Hello")

        assert dialed == [("93.184.216.34", 587)]
        assert wrap_calls == ["mail.example.com"]

    def test_bracketed_ipv6_literal_dials_unbracketed_ip(self, monkeypatch):
        """A bracketed public IPv6 literal in cfg['host'] is dialed unbracketed
        and passes the unbracketed IP as server_hostname."""
        import email_sender

        monkeypatch.setattr(email_sender.settings, "MULTI", True)

        dialed = []
        wrap_calls = []

        def fake_create_connection(address, timeout=None, source_address=None):
            dialed.append(address)
            return _FakeSMTPSocket([
                b"220 ipv6.example ESMTP\r\n",
                b"250-ipv6.example\r\n",
                b"250 SIZE 1024\r\n",
                b"250 OK\r\n",
                b"250 OK\r\n",
                b"354 End data\r\n",
                b"250 Queued\r\n",
                b"221 Bye\r\n",
            ])

        class _FakeContext:
            def wrap_socket(self, sock, server_hostname=None):
                wrap_calls.append(server_hostname)
                return sock

        monkeypatch.setattr(socket, "create_connection", fake_create_connection)
        monkeypatch.setattr(ssl, "create_default_context", lambda: _FakeContext())

        cfg = {
            "host": "[2606:2800:220:1::1]",
            "port": 465,
            "username": "",
            "password": "",
            "from_email": "from@example.com",
            "from_name": "FeedEcho",
            "use_tls": True,
        }
        email_sender._send_via(cfg, "to@example.com", "Test", "Hello")

        assert dialed == [("2606:2800:220:1::1", 465)]
        assert wrap_calls == ["2606:2800:220:1::1"]

    def test_single_mode_does_not_pin_or_block_localhost(self, monkeypatch):
        """Single-tenant mode leaves smtplib.SMTP unpinned and permits localhost."""
        import email_sender

        monkeypatch.setattr(email_sender.settings, "MULTI", False)

        used_hosts = []

        class _FakeSMTP:
            def __init__(self, host, port, timeout=30):
                used_hosts.append((host, port))

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def starttls(self, context=None):
                pass

            def sendmail(self, from_addr, to_addrs, msg):
                pass

        monkeypatch.setattr(email_sender.smtplib, "SMTP", _FakeSMTP)
        cfg = {
            "host": "localhost",
            "port": 1025,
            "username": "",
            "password": "",
            "from_email": "from@localhost",
            "from_name": "FeedEcho",
            "use_tls": False,
        }
        email_sender._send_via(cfg, "to@localhost", "Test", "Hello")
        assert used_hosts == [("localhost", 1025)]
