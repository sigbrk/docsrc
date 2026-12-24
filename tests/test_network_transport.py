"""Exercise the shared transport without contacting live providers."""
from __future__ import annotations

import socket
import ssl
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from docsrc.acquisition.network import (
    MAX_ERROR_JSON_BYTES, NetworkFailure, ProviderResponseError, connect_public, fetch, failure_detail,
)

V6 = (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("2606:4700::1111",443,0,0))
V4 = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("1.1.1.1",443))
HOST = "api.fxtwitter.com"


class NetworkTransportTest(unittest.TestCase):
    def test_try_all_validated_dns_addresses_without_reresolution(self):
        first,second,secure=Mock(),Mock(),Mock()
        first.connect.side_effect=OSError(51,"synthetic unavailable route")
        context=Mock()
        context.wrap_socket.return_value=secure
        with patch("socket.getaddrinfo",return_value=[V6,V4]) as dns, \
                patch("socket.socket",side_effect=[first,second]) as sockets, \
                patch("docsrc.acquisition.network.tls_context",return_value=context):
            self.assertIs(connect_public(HOST,port=443,timeout=15,tls=True),secure)
        dns.assert_called_once_with(HOST,443,type=socket.SOCK_STREAM)
        self.assertEqual(sockets.call_count,2)
        first.connect.assert_called_once_with(V6[4])
        first.close.assert_called_once()
        second.connect.assert_called_once_with(V4[4])
        context.wrap_socket.assert_called_once_with(second,server_hostname=HOST)
        secure.settimeout.assert_called_once_with(15)

    def test_mixed_dns_and_untrusted_certificate_fail_closed(self):
        private=(socket.AF_INET,socket.SOCK_STREAM,socket.IPPROTO_TCP,"",("127.0.0.1",443))
        with patch("socket.getaddrinfo",return_value=[V4,private]),patch("socket.socket") as sockets:
            with self.assertRaisesRegex(ValueError,"non-public"):
                connect_public(HOST,port=443,timeout=15,tls=True)
            sockets.assert_not_called()
        sock=Mock()
        context=Mock()
        context.wrap_socket.side_effect=ssl.SSLCertVerificationError("synthetic trust failure")
        with patch("socket.getaddrinfo",return_value=[V4,V6]),patch("socket.socket",return_value=sock) as sockets, \
                patch("docsrc.acquisition.network.tls_context",return_value=context):
            with self.assertRaisesRegex(NetworkFailure,"TLS certificate verification failed"):
                connect_public(HOST,port=443,timeout=15,tls=True)
            sockets.assert_called_once()
            sock.close.assert_called_once()

    def test_dns_failure_has_safe_reason(self):
        with patch("socket.getaddrinfo",side_effect=socket.gaierror(8,"private system detail")):
            with self.assertRaisesRegex(NetworkFailure,HOST+": DNS resolution failed") as err:
                connect_public(HOST,port=443,timeout=15,tls=True)
            self.assertNotIn("private system detail",str(err.exception))

    def fixture(self,response,operation):
        # Inject a socketpair at the already-validated transport boundary.
        # The real HTTPConnection parser, request bytes, Content-Length,
        # connection-close and bounded read code run unchanged.
        client,peer=socket.socketpair()
        client.settimeout(3)
        peer.settimeout(3)
        received=[]
        errors=[]
        def serve():
            try:
                with peer:
                    raw=bytearray()
                    while b"\r\n\r\n" not in raw:
                        data=peer.recv(4096)
                        if not data:
                            raise AssertionError("request ended before headers")
                        raw.extend(data)
                    received.append(bytes(raw))
                    peer.sendall(response)
            except Exception as exc:
                errors.append(exc)
        thread=threading.Thread(target=serve,daemon=True)
        thread.start()
        try:
            with patch("docsrc.acquisition.network.connect_public",return_value=client):
                operation()
        finally:
            client.close()
            thread.join(timeout=4)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors,[])
        return received[0]

    def test_twex_bearer_and_json_are_origin_bound(self):
        host="api.twexapi.io"
        url=f"https://{host}/twitter/tweets/lookup"
        options={"bearer":"synthetic","json_body":["42"]}
        wire=self.fixture(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}",
                          lambda:fetch(url,100,host,**options))
        self.assertTrue(wire.startswith(b"POST /twitter/tweets/lookup HTTP/1.1"))
        self.assertIn(b"Authorization: Bearer synthetic\r\n",wire)
        self.assertIn(b"Content-Type: application/json\r\n",wire)
        with self.assertRaises(ValueError):
            fetch(url,100,host,allow_redirects=True,**options)
        with self.assertRaises(ValueError):
            fetch(f"https://{HOST}/",100,HOST,**options)

    def test_http_response_close_and_exact_byte_limits(self):
        url=f"https://{HOST}/2/thread/42"
        def success():
            self.assertEqual(fetch(url,3,HOST,user_agent="fixture",accept="application/json",
                                  http_errors=True),b"abc")
        raw=self.fixture(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 3\r\nConnection: close\r\n\r\nabc",success)
        self.assertIn(b"GET /2/thread/42 HTTP/1.1\r\n",raw)
        self.assertIn(b"Host: api.fxtwitter.com\r\n",raw)
        self.assertIn(b"User-Agent: fixture\r\n",raw)
        self.assertIn(b"Accept: application/json\r\n",raw)
        def incomplete():
            with self.assertRaisesRegex(ProviderResponseError,"incomplete provider response"):
                fetch(url,10,HOST,http_errors=True)
        self.fixture(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\nConnection: close\r\n\r\nabc",incomplete)
        def excessive():
            with self.assertRaisesRegex(ProviderResponseError,"exceeds byte limit"):
                fetch(url,3,HOST,http_errors=True)
        self.fixture(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\nabcd",excessive)

    def test_http_error_status_without_provider_body(self):
        def denied():
            with self.assertRaises(HTTPError) as err:
                fetch(f"https://{HOST}/2/thread/42",4096,HOST,http_errors=True)
            self.assertEqual(failure_detail(err.exception),"HTTP 403")
        self.fixture(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 7\r\nConnection: close\r\n\r\nprivate",denied)

    def test_http_error_json_preview_redacts_request_credentials_cursor_and_credential_fields(self):
        body = b'{"error":{"message":"Invalid cursor for session-fixture: page+secret","accessToken":"private-token"}}'
        def denied():
            with self.assertRaises(HTTPError) as err:
                fetch(f"https://{HOST}/error?cursor=page%2Bsecret",2 * MAX_ERROR_JSON_BYTES,HOST,http_errors=True,
                      capture_error_json=True,cookie_header="substack.sid=session-fixture")
            self.assertEqual(err.exception.code,400)
            self.assertEqual(err.exception.body_json, '{\n  "error": {\n    "message": "Invalid cursor for [redacted]: [redacted]",\n'
                                                      '    "accessToken": "[redacted]"\n  }\n}')
        self.fixture(b"HTTP/1.1 400 Bad Request\r\nContent-Type: application/problem+json\r\nConnection: close\r\n\r\n"+body,denied)

    def test_unavailable_json_preview_preserves_original_http_error(self):
        def denied():
            with self.assertRaises(HTTPError) as err:
                fetch(f"https://{HOST}/error",2 * MAX_ERROR_JSON_BYTES,HOST,http_errors=True,capture_error_json=True)
            self.assertEqual(err.exception.code,400)
            self.assertIsNone(err.exception.body_json)
        for media, body in [(b"text/html",b"<html>error</html>"),(b"application/json",b'{"unfinished":'),
                            (b"application/json",b'"'+b'x'*MAX_ERROR_JSON_BYTES+b'"')]:
            with self.subTest(media=media, body_bytes=len(body)):
                self.fixture(b"HTTP/1.1 400 Bad Request\r\nContent-Type: "+media+b"\r\nConnection: close\r\n\r\n"+body,denied)
