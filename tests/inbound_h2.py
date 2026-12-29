import pathlib
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing

import h2.config
import h2.connection
import h2.events


class Session:
    def __init__(self, port, cert, source="127.0.0.1"):
        tls = ssl.create_default_context(cafile=cert)
        tls.set_alpn_protocols(["h2"])
        tcp = socket.create_connection(("127.0.0.1", port), timeout=4, source_address=(source, 0))
        self.sock = tls.wrap_socket(tcp, server_hostname="localhost")
        if self.sock.selected_alpn_protocol() != "h2":
            raise RuntimeError("HTTP/2 not negotiated")
        config = h2.config.H2Configuration(client_side=True, header_encoding="utf-8",
                                            validate_outbound_headers=False)
        self.conn = h2.connection.H2Connection(config=config)
        self.conn.initiate_connection()
        self.flush()
        self.headers = {}
        self.trailers = {}
        self.bodies = {}
        self.ended = set()

    def flush(self):
        self.sock.sendall(self.conn.data_to_send())

    def request(self, target, method="CONNECT", path="/", body=b"", trailers=None, extra_headers=()):
        stream = self.conn.get_next_available_stream_id()
        self.bodies[stream] = bytearray()
        headers = [(":method", method), (":authority", target)]
        if method != "CONNECT":
            headers.extend([(":scheme", "http"), (":path", path)])
        headers.extend(extra_headers)
        self.conn.send_headers(stream, headers, end_stream=method != "CONNECT" and not body and not trailers)
        if body:
            self.conn.send_data(stream, body, end_stream=method != "CONNECT" and not trailers)
        if trailers:
            self.conn.send_headers(stream, trailers, end_stream=True)
        self.flush()
        return stream

    def until(self, done):
        while not done():
            data = self.sock.recv(65536)
            if not data:
                raise RuntimeError("HTTP/2 socket closed")
            for event in self.conn.receive_data(data):
                if isinstance(event, h2.events.ResponseReceived):
                    self.headers[event.stream_id] = dict(event.headers)
                elif isinstance(event, h2.events.TrailersReceived):
                    self.trailers[event.stream_id] = event.headers
                elif isinstance(event, h2.events.DataReceived):
                    self.bodies[event.stream_id].extend(event.data)
                    self.conn.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
                elif isinstance(event, h2.events.StreamEnded):
                    self.ended.add(event.stream_id)
                elif isinstance(event, (h2.events.StreamReset, h2.events.ConnectionTerminated)):
                    raise RuntimeError(str(event))
            self.flush()

    def status(self, stream):
        self.until(lambda: stream in self.headers)
        return self.headers[stream][":status"]


class Inbound(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.cert = str(pathlib.Path(tmp.name) / "cert.pem")
        key = str(pathlib.Path(tmp.name) / "key.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt",
                        "ec_paramgen_curve:P-256", "-nodes", "-subj", "/CN=localhost",
                        "-addext", "subjectAltName=DNS:localhost", "-days", "1",
                        "-keyout", key, "-out", cls.cert], check=True, stderr=subprocess.PIPE)
        cls.proxy = subprocess.Popen([sys.argv[1]], stdout=subprocess.DEVNULL)
        cls.addClassCleanup(cls.proxy.wait)
        cls.addClassCleanup(cls.proxy.terminate)
        for _ in range(100):
            if cls.proxy.poll() is not None:
                raise RuntimeError("Blood proxy failed to start")
            try:
                socket.create_connection(("127.0.0.1", 8899), timeout=2).close()
                break
            except ConnectionRefusedError:
                time.sleep(0.02)
        cls.front = subprocess.Popen([sys.argv[2], cls.cert, key, "8899"], stdout=subprocess.PIPE)
        cls.addClassCleanup(cls.front.wait)
        cls.addClassCleanup(cls.front.terminate)
        cls.port = int(cls.front.stdout.readline())

    def setUp(self):
        self.h2 = Session(self.port, self.cert)
        self.addCleanup(self.h2.sock.close)
        self.origin = socket.create_server(("127.0.0.1", 0))
        self.origin.settimeout(3)
        self.addCleanup(self.origin.close)
        self.target = f"127.0.0.1:{self.origin.getsockname()[1]}"

    def test_connect_denied(self):
        stream = self.h2.request(self.target.replace("127.0.0.1", "localhost"))
        self.assertEqual(self.h2.status(stream), "403")
        self.origin.settimeout(0.15)
        with self.assertRaises(socket.timeout):
            self.origin.accept()

    def test_admission_rejects_before_tls_and_keeps_listening(self):
        self.h2.sock.close()
        with self.assertRaises((ssl.SSLEOFError, ConnectionResetError, BrokenPipeError)):
            Session(self.port, self.cert, source="127.0.0.2")
        allowed = Session(self.port, self.cert, source="127.0.0.1")
        self.addCleanup(allowed.sock.close)
        self.assertEqual(allowed.status(allowed.request("example.invalid", "GET", "/blocked")), "403")

    def test_forwarded_headers_do_not_set_peer(self):
        spoofed = [("forwarded", "for=127.0.0.2"), ("x-forwarded-for", "127.0.0.2"),
                   ("x-real-ip", "127.0.0.2"), ("x-test-control", "kept")]
        stream = self.h2.request(self.target, "GET", extra_headers=spoofed)
        with closing(self.origin.accept()[0]) as origin:
            origin.settimeout(3)
            data = b""
            while b"\r\n\r\n" not in data:
                part = origin.recv(8192)
                self.assertTrue(part)
                data += part
            self.assertIn(b"x-test-control: kept", data.lower())
            for key in (b"forwarded:", b"x-forwarded-for:", b"x-real-ip:", b"127.0.0.2"):
                self.assertNotIn(key, data.lower())
            origin.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
            self.assertEqual(self.h2.status(stream), "200")

    def test_connect_failure(self):
        self.origin.close()
        self.assertEqual(self.h2.status(self.h2.request(self.target)), "502")

    def test_custom_denial_and_implicit_port(self):
        stream = self.h2.request("denied.invalid")
        self.h2.until(lambda: stream in self.h2.ended)
        self.assertEqual(self.h2.status(stream), "403")
        self.assertEqual(self.h2.bodies[stream], b"blocked port 80")
        self.assertEqual(self.h2.headers[stream]["content-type"], "text/plain; charset=utf-8")

    def test_stream_reset_keeps_other_streams_alive(self):
        stream = self.h2.request(self.target)
        with closing(self.origin.accept()[0]) as origin:
            origin.settimeout(3)
            self.assertEqual(self.h2.status(stream), "200")
            self.h2.conn.reset_stream(stream)
            self.h2.flush()
            self.assertEqual(origin.recv(1), b"")
        blocked = self.h2.request("example.invalid", "GET", "/blocked")
        self.assertEqual(self.h2.status(blocked), "403")

    def test_post_with_hooks(self):
        stream = self.h2.request(self.target, "POST", "/route?a=1", b"payload")
        with closing(self.origin.accept()[0]) as origin:
            origin.settimeout(3)
            data = b""
            while not data.endswith(b"payload"):
                part = origin.recv(8192)
                self.assertTrue(part)
                data += part
            self.assertIn(b"POST /route?a=1 HTTP/1.1", data)
            self.assertIn(b"X-Request-Hook: yes", data)
            origin.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nreply")
            self.h2.until(lambda: stream in self.h2.ended)
            self.assertEqual(self.h2.headers[stream]["x-response-hook"], "yes")
            self.assertEqual(self.h2.bodies[stream], b"reply")

    def test_bidirectional_trailers(self):
        stream = self.h2.request(self.target, "POST", "/route", b"body", [("x-proof", "done")])
        with closing(self.origin.accept()[0]) as origin:
            origin.settimeout(3)
            data = b""
            while not data.endswith(b"x-proof: done\r\n\r\n"):
                part = origin.recv(8192)
                self.assertTrue(part)
                data += part
            self.assertIn(b"4\r\nbody\r\n0\r\nx-proof: done", data)
            origin.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nTrailer: Grpc-Status\r\n\r\n"
                           b"b\r\nhello world\r\n0\r\nGrpc-Status: 0\r\nX-Late-Trailer: abc\r\n\r\n")
            self.h2.until(lambda: stream in self.h2.ended)
            self.assertEqual(self.h2.bodies[stream], b"hello world")
            self.assertEqual(self.h2.trailers[stream], [("grpc-status", "0"), ("x-late-trailer", "abc")])
            self.assertNotIn("transfer-encoding", self.h2.headers[stream])

    def test_stream_flush_and_late_trailer(self):
        stream = self.h2.request(self.target, "GET", "/stream")
        with closing(self.origin.accept()[0]) as origin:
            origin.settimeout(3)
            self.assertIn(b"GET /stream ", origin.recv(16384))
            origin.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
            self.assertEqual(self.h2.status(stream), "200")
            origin.sendall(b"3\r\none\r\n")
            self.h2.until(lambda: len(self.h2.bodies[stream]) == 3)
            origin.sendall(b"3\r\ntwo\r\n0\r\nX-Late: yes\r\n\r\n")
            self.h2.until(lambda: stream in self.h2.ended)
            self.assertEqual(self.h2.bodies[stream], b"onetwo")
            self.assertEqual(self.h2.trailers[stream], [("x-late", "yes")])

    def test_concurrent_connect_and_http(self):
        stream = self.h2.request(self.target, body=b"\x00\xff")
        with closing(self.origin.accept()[0]) as origin:
            origin.settimeout(3)
            self.assertEqual(self.h2.status(stream), "200")
            self.assertEqual(origin.recv(2, socket.MSG_WAITALL), b"\x00\xff")
            blocked = self.h2.request("example.invalid", "GET", "/blocked")
            self.assertEqual(self.h2.status(blocked), "403")
            self.h2.until(lambda: blocked in self.h2.ended)
            self.assertEqual(self.h2.bodies[blocked], b"blocked")
            data = bytes(range(256)) * 512
            origin.sendall(data)
            self.h2.until(lambda: len(self.h2.bodies[stream]) >= len(data))
            self.assertEqual(self.h2.bodies[stream], data)
            self.h2.conn.send_data(stream, b"end", end_stream=True)
            self.h2.flush()
            self.assertEqual(origin.recv(3, socket.MSG_WAITALL), b"end")
            self.assertEqual(origin.recv(1), b"")
            origin.sendall(b"done")
            origin.shutdown(socket.SHUT_WR)
            self.h2.until(lambda: stream in self.h2.ended)
            self.assertTrue(self.h2.bodies[stream].endswith(b"done"))


if __name__ == "__main__":
    unittest.main(argv=sys.argv[:1], verbosity=2)
