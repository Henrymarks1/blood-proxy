import socket
import select
import ssl
import tempfile
from concurrent.futures import ThreadPoolExecutor
import subprocess
import sys
import time
import unittest
from contextlib import closing


def connect():
    return socket.create_connection(("127.0.0.1", 8899), timeout=3)


def read_until(sock, marker):
    data = b""
    while marker not in data:
        part = sock.recv(65536)
        if not part:
            break
        data += part
    return data


class Harness(unittest.TestCase):
    args = []

    @classmethod
    def setUpClass(cls):
        cls.proc = subprocess.Popen([sys.argv[1], *cls.args], stdout=subprocess.PIPE, bufsize=0)
        cls.addClassCleanup(cls.proc.wait)
        cls.addClassCleanup(cls.proc.terminate)
        for _ in range(100):
            if cls.proc.poll() is not None:
                raise RuntimeError("proxy failed to start")
            try:
                with connect() as client:
                    client.sendall(b"bad\r\n\r\n")
                    assert b"400 " in client.recv(1024)
                    assert select.select([cls.proc.stdout], [], [], 2)[0]
                    assert cls.proc.stdout.readline().startswith(b"invalid ")
                    break
            except ConnectionRefusedError:
                time.sleep(0.02)
        else:
            raise RuntimeError("proxy was not ready")

    def setUp(self):
        self.origin = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(self.origin.close)
        self.origin.settimeout(2)
        self.port = self.origin.getsockname()[1]
        self.client = connect()
        self.addCleanup(self.client.close)

    def send(self, head, early=b""):
        self.client.sendall(head.encode() + b"\r\n\r\n" + early)

    def tearDown(self):
        self.client.close()
        self.assertTrue(select.select([self.proc.stdout], [], [], 2)[0])
        event = self.proc.stdout.readline()
        self.assertRegex(event, rb"^\w+ sent=\d+ received=\d+ ns=\d+\n$")
        if self._testMethodName == "test_early_and_half_close":
            self.assertIn(b"tunnel sent=6 received=8", event)
        if self._testMethodName == "test_forward":
            self.assertIn(b"forwarded sent=4 received=3", event)
        if self._testMethodName == "test_disconnect_cancels_stalled_stream_body":
            self.assertIn(b"received=4 ", event)


class Chained(Harness):
    @classmethod
    def setUpClass(cls):
        cls.parent = socket.create_server(("127.0.0.1", 0))
        cls.addClassCleanup(cls.parent.close)
        cls.parent.settimeout(2)
        cls.args = [str(cls.parent.getsockname()[1])]
        super().setUpClass()

    def test_parent_preserves_explicit_default_port(self):
        self.send("GET http://Example.org:80?q=1 HTTP/1.1")
        with closing(self.parent.accept()[0]) as parent:
            parent.settimeout(2)
            req = read_until(parent, b"\r\n\r\n")
            self.assertTrue(req.startswith(b"GET http://Example.org:80/?q=1 HTTP/1.1\r\n"))
            self.assertIn(b"Host: Example.org:80\r\n", req)
            parent.sendall(b"HTTP/1.1 204 No Content\r\n\r\n")
            self.assertIn(b"204 ", read_until(self.client, b"\r\n\r\n"))

    def test_disconnect_closes_stalled_parent(self):
        self.send("GET http://origin.invalid/slow HTTP/1.1")
        with closing(self.parent.accept()[0]) as remote:
            remote.settimeout(2)
            read_until(remote, b"\r\n\r\n")
            self.client.close()
            self.assertEqual(remote.recv(1), b"")

    def test_parent_http(self):
        self.send("GET http://origin.invalid/path HTTP/1.1")
        with closing(self.parent.accept()[0]) as parent:
            parent.settimeout(2)
            self.assertIn(b"GET http://origin.invalid/path HTTP/1.1", read_until(parent, b"\r\n\r\n"))
            parent.sendall(b"HTTP/1.1 204 No Content\r\n\r\n")
            self.assertIn(b"204 ", self.client.recv(1024))

    def test_parent_connect(self):
        self.send("CONNECT 127.0.0.1:80 HTTP/1.1")
        with closing(self.parent.accept()[0]) as parent:
            parent.settimeout(2)
            self.assertIn(b"CONNECT 127.0.0.1:80 HTTP/1.1", read_until(parent, b"\r\n\r\n"))
            parent.sendall(b"HTTP/1.1 200 OK\r\n\r\nhello")
            self.assertIn(b"200 ", read_until(self.client, b"hello"))
            self.client.sendall(b"world")
            self.assertEqual(read_until(parent, b"world"), b"world")


class Proxy(Harness):
    def test_duplex(self):
        self.send(f"PUT http://127.0.0.1:{self.port}/upload HTTP/1.1\r\n"
                  "Content-Length: 8", b"half")
        with closing(self.origin.accept()[0]) as remote:
            remote.settimeout(2)
            self.assertTrue(read_until(remote, b"\r\n\r\nhalf").endswith(b"half"))
            remote.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 8\r\n\r\nping")
            self.assertTrue(read_until(self.client, b"ping").endswith(b"ping"))
            self.client.sendall(b"done")
            self.assertEqual(read_until(remote, b"done"), b"done")
            remote.sendall(b"pong")
            self.assertEqual(read_until(self.client, b"pong"), b"pong")

    def test_early_upload_rejection(self):
        self.send(f"PUT http://127.0.0.1:{self.port}/upload HTTP/1.1\r\n"
                  "Content-Length: 500000", b"half")
        with closing(self.origin.accept()[0]) as remote:
            remote.settimeout(2)
            self.assertTrue(read_until(remote, b"\r\n\r\nhalf").endswith(b"half"))
            remote.sendall(b"HTTP/1.1 413 Too Large\r\nContent-Length: 0\r\n\r\n")
            reply = read_until(self.client, b"\r\n\r\n")
            self.assertIn(b"413 ", reply)
            self.assertIn(b"Connection: close", reply)
            self.assertEqual(self.client.recv(32), b"")

    def test_stream_upload(self):
        self.send(f"PUT http://127.0.0.1:{self.port}/upload HTTP/1.1\r\n"
                  "Content-Length: 8\r\nExpect: 100-continue")
        self.assertIn(b"100 Continue", read_until(self.client, b"\r\n\r\n"))
        with closing(self.origin.accept()[0]) as remote:
            remote.settimeout(2)
            self.client.sendall(b"half")
            head = read_until(remote, b"\r\n\r\nhalf")
            self.assertIn(b"Content-Length: 8", head)
            self.assertTrue(head.endswith(b"half"))
            self.client.sendall(b"done")
            self.assertEqual(read_until(remote, b"done"), b"done")
            remote.sendall(b"HTTP/1.1 201 Created\r\nContent-Length: 0\r\n\r\n")
            self.assertIn(b"201 ", read_until(self.client, b"\r\n\r\n"))

    def test_stream_chunked_upload(self):
        self.send(f"PUT http://127.0.0.1:{self.port}/upload HTTP/1.1\r\n"
                  "Transfer-Encoding: chunked\r\nTrailer: X-End", b"3\r\nabc\r\n")
        with closing(self.origin.accept()[0]) as remote:
            remote.settimeout(2)
            head = read_until(remote, b"\r\n\r\n3\r\nabc\r\n")
            self.assertIn(b"Transfer-Encoding: chunked", head)
            self.assertNotIn(b"Content-Length", head)
            self.client.sendall(b"0\r\nX-End: done\r\n\r\n")
            self.assertEqual(read_until(remote, b"\r\n\r\n"), b"0\r\nx-end: done\r\n\r\n")
            remote.sendall(b"HTTP/1.1 204 No Content\r\n\r\n")
            self.assertIn(b"204 ", read_until(self.client, b"\r\n\r\n"))

    def test_local_health(self):
        self.send("GET /health HTTP/1.1\r\nHost: localhost\r\nX-Forwarded-For: 192.0.2.1")
        response = read_until(self.client, b"healthy")
        self.assertIn(b"HTTP/1.1 200 ", response)
        self.assertTrue(response.endswith(b"healthy"))

    def test_disconnect_closes_stalled_origin(self):
        self.send(f"GET http://127.0.0.1:{self.port}/slow HTTP/1.1")
        with closing(self.origin.accept()[0]) as remote:
            remote.settimeout(2)
            read_until(remote, b"\r\n\r\n")
            self.client.close()
            self.assertEqual(remote.recv(1), b"")

    def test_half_close_opt_out_reads_full_response(self):
        self.send(f"GET http://127.0.0.1:{self.port}/half-close HTTP/1.1")
        self.client.shutdown(socket.SHUT_WR)
        with closing(self.origin.accept()[0]) as remote:
            remote.settimeout(2)
            read_until(remote, b"\r\n\r\n")
            remote.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\ndone")
            self.assertTrue(read_until(self.client, b"done").endswith(b"done"))

    def test_half_close_cancels_stalled_stream_headers(self):
        self.send(f"GET http://127.0.0.1:{self.port}/stream HTTP/1.1")
        with closing(self.origin.accept()[0]) as remote:
            remote.settimeout(2)
            read_until(remote, b"\r\n\r\n")
            remote.sendall(b"HTTP/1.1 200")
            self.client.shutdown(socket.SHUT_WR)
            self.assertEqual(remote.recv(1), b"")

    def test_half_close_opt_out_preserves_stream_reply(self):
        self.send(f"GET http://127.0.0.1:{self.port}/half-close HTTP/1.1\r\nAccept: text/event-stream")
        self.client.shutdown(socket.SHUT_WR)
        with closing(self.origin.accept()[0]) as remote:
            remote.settimeout(2)
            read_until(remote, b"\r\n\r\n")
            remote.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
            self.assertIn(b"200 ", read_until(self.client, b"\r\n\r\n"))
            remote.sendall(b"4\r\ndone\r\n0\r\n\r\n")
            self.assertEqual(read_until(self.client, b"0\r\n\r\n"), b"4\r\ndone\r\n0\r\n\r\n")

    def test_disconnect_cancels_stalled_stream_body(self):
        self.send(f"GET http://127.0.0.1:{self.port}/stream HTTP/1.1")
        with closing(self.origin.accept()[0]) as remote:
            remote.settimeout(2)
            read_until(remote, b"\r\n\r\n")
            remote.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n8\r\npart")
            self.assertTrue(read_until(self.client, b"part").endswith(b"part"))
            self.client.close()
            self.assertEqual(remote.recv(1), b"")

    def test_disconnect_after_duplex_upload_cancels_waiting_read(self):
        self.send(f"PUT http://127.0.0.1:{self.port}/upload HTTP/1.1\r\nContent-Length: 8", b"part")
        with closing(self.origin.accept()[0]) as remote:
            remote.settimeout(2)
            self.assertTrue(read_until(remote, b"part").endswith(b"part"))
            self.client.sendall(b"done")
            self.assertEqual(read_until(remote, b"done"), b"done")
            self.client.close()
            self.assertEqual(remote.recv(1), b"")

    def test_queued_next_request_before_fin_does_not_cancel_stream(self):
        self.send(f"GET http://127.0.0.1:{self.port}/stream HTTP/1.1")
        with closing(self.origin.accept()[0]) as remote:
            remote.settimeout(2)
            read_until(remote, b"\r\n\r\n")
            remote.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\n")
            read_until(self.client, b"\r\n\r\n")
            self.send("GET http://origin.invalid/blocked HTTP/1.1\r\nConnection: close")
            self.client.shutdown(socket.SHUT_WR)
            remote.sendall(b"done")
            reply = read_until(self.client, b"blocked")
            self.assertTrue(reply.startswith(b"doneHTTP/1.1 403 "))
            self.assertIn(b"streamed ", self.proc.stdout.readline())

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux accept queue behavior")
    def test_disconnect_cancels_pending_tcp_connect(self):
        self.origin.listen(0)
        with socket.create_connection(self.origin.getsockname(), timeout=2):
            self.send(f"GET http://127.0.0.1:{self.port}/ HTTP/1.1")
            self.assertFalse(select.select([self.client], [], [], 0.1)[0])
            self.client.close()
            self.assertTrue(select.select([self.proc.stdout], [], [], 2)[0])

    def test_disconnect_monitor_does_not_consume_pipelined_bytes(self):
        self.send(f"GET http://127.0.0.1:{self.port}/slow HTTP/1.1")
        with closing(self.origin.accept()[0]) as remote:
            remote.settimeout(2)
            read_until(remote, b"\r\n\r\n")
            self.send("GET http://origin.invalid/blocked HTTP/1.1\r\nConnection: close")
            remote.sendall(b"HTTP/1.1 204 No Content\r\n\r\n")
            reply = read_until(self.client, b"blocked")
            self.assertIn(b"HTTP/1.1 204 ", reply)
            self.assertIn(b"HTTP/1.1 403 ", reply)
            self.assertIn(b"forwarded ", self.proc.stdout.readline())

    def test_context_dial_callback_for_upgrade(self):
        self.send(f"GET http://dial.invalid:{self.port}/chat HTTP/1.1\r\n"
                  "Connection: Upgrade\r\nUpgrade: tcp")
        with closing(self.origin.accept()[0]) as remote:
            remote.settimeout(2)
            self.assertIn(f"Host: dial.invalid:{self.port}\r\n".encode(), read_until(remote, b"\r\n\r\n"))
            remote.sendall(b"HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\nUpgrade: tcp\r\n\r\nready")
            self.assertIn(b"X-Response-Hook: custom", read_until(self.client, b"ready"))

    def test_dial_override_preserves_authority(self):
        self.send(f"GET http://Alias.invalid:{self.port}/ HTTP/1.1")
        with closing(self.origin.accept()[0]) as remote:
            remote.settimeout(2)
            self.assertIn(f"Host: Alias.invalid:{self.port}\r\n".encode(), read_until(remote, b"\r\n\r\n"))
            remote.sendall(b"HTTP/1.1 204 No Content\r\n\r\n")
            self.assertIn(b"204 ", read_until(self.client, b"\r\n\r\n"))

    def test_stream_dial_override_preserves_authority(self):
        self.send(f"GET http://alias.invalid:{self.port}/stream HTTP/1.1")
        with closing(self.origin.accept()[0]) as remote:
            remote.settimeout(2)
            self.assertIn(f"Host: alias.invalid:{self.port}\r\n".encode(), read_until(remote, b"\r\n\r\n"))
            remote.sendall(b"HTTP/1.1 204 No Content\r\n\r\n")
            self.assertIn(b"204 ", read_until(self.client, b"\r\n\r\n"))

    def test_stream_failure_runs_response_hook_once(self):
        self.send(f"GET http://127.0.0.1:{self.port}/stream HTTP/1.1")
        with closing(self.origin.accept()[0]) as remote:
            remote.settimeout(2)
            read_until(remote, b"\r\n\r\n")
        reply = read_until(self.client, b"Bad Gateway")
        self.assertIn(b"502 ", reply)
        self.assertEqual(reply.count(b"X-Response-Hook: yes"), 1)
        self.assertIn(b"Connection: close", reply)

    def test_upgrade_dial_override_preserves_authority(self):
        self.send(f"GET http://alias.invalid:{self.port}/chat HTTP/1.1\r\n"
                  "Connection: Upgrade\r\nUpgrade: tcp")
        with closing(self.origin.accept()[0]) as remote:
            remote.settimeout(2)
            self.assertIn(f"Host: alias.invalid:{self.port}\r\n".encode(), read_until(remote, b"\r\n\r\n"))
            remote.sendall(b"HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\nUpgrade: tcp\r\n\r\nready")
            self.assertTrue(read_until(self.client, b"ready").endswith(b"ready"))
            self.client.sendall(b"ack")
            self.assertEqual(read_until(remote, b"ack"), b"ack")

    def test_stream_truncation_does_not_append_error_response(self):
        self.send(f"GET http://127.0.0.1:{self.port}/stream HTTP/1.1")
        with closing(self.origin.accept()[0]) as remote:
            remote.settimeout(2)
            read_until(remote, b"\r\n\r\n")
            remote.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nshort")
        reply = read_until(self.client, b"never")
        self.assertEqual(reply.count(b"HTTP/1.1 "), 1)
        self.assertTrue(reply.endswith(b"\r\n\r\nshort"))

    def test_stream_headers_before_body(self):
        self.send(f"GET http://127.0.0.1:{self.port}/stream HTTP/1.1")
        with closing(self.origin.accept()[0]) as remote:
            remote.settimeout(2)
            read_until(remote, b"\r\n\r\n")
            remote.sendall(b"HTTP/1.1 103 Early Hints\r\n\r\nHTTP/1.1 200 OK\r\n"
                           b"Content-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n"
                           b"Trailer: Grpc-Status\r\n\r\n")
            head = read_until(self.client, b"\r\n\r\n")
            self.assertTrue(head.startswith(b"HTTP/1.1 200 "))
            self.assertIn(b"X-Response-Hook: yes", head)
            remote.sendall(b"d\r\ndata: ready\n\n\r\n")
            self.assertEqual(read_until(self.client, b"\n\n\r\n"), b"d\r\ndata: ready\n\n\r\n")
            remote.sendall(b"0\r\nGrpc-Status: 0\r\nX-Late: yes\r\n\r\n")
            self.assertEqual(read_until(self.client, b"\r\n\r\n"), b"0\r\ngrpc-status: 0\r\nx-late: yes\r\n\r\n")

    def test_stream_large(self):
        self.send(f"GET http://127.0.0.1:{self.port}/stream HTTP/1.1")
        with closing(self.origin.accept()[0]) as remote, ThreadPoolExecutor(1) as pool:
            remote.settimeout(5)
            read_until(remote, b"\r\n\r\n")
            length = 9 * 1024 * 1024
            remote.sendall(f"HTTP/1.1 200 OK\r\nContent-Length: {length}\r\n\r\n".encode())
            self.assertIn(b"200 ", read_until(self.client, b"\r\n\r\n"))
            sender = pool.submit(remote.sendall, b"x" * length)
            received = 0
            while received < length:
                data = self.client.recv(65536)
                self.assertTrue(data)
                self.assertEqual(data, b"x" * len(data))
                received += len(data)
            sender.result()

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux accept queue behavior")
    def test_disconnect_cancels_context_dial_before_upgrade(self):
        self.origin.listen(0)
        with socket.create_connection(self.origin.getsockname(), timeout=2):
            self.send(f"GET http://dial.invalid:{self.port}/chat HTTP/1.1\r\n"
                      "Connection: Upgrade\r\nUpgrade: tcp")
            self.assertFalse(select.select([self.client], [], [], 0.1)[0])
            self.client.close()
            self.assertTrue(select.select([self.proc.stdout], [], [], 2)[0])

    def test_fin_cancels_pending_upgrade(self):
        self.send(f"GET http://127.0.0.1:{self.port}/chat HTTP/1.1\r\n"
                  "Connection: Upgrade\r\nUpgrade: tcp")
        with closing(self.origin.accept()[0]) as remote:
            remote.settimeout(2)
            read_until(remote, b"\r\n\r\n")
            remote.sendall(b"HTTP/1.1 101 Switching Protocols\r\n")
            self.client.shutdown(socket.SHUT_WR)
            self.assertEqual(remote.recv(1), b"")

    def test_queued_upgrade_data_before_fin_preserves_late_reply(self):
        self.send(f"GET http://127.0.0.1:{self.port}/chat HTTP/1.1\r\n"
                  "Connection: Upgrade\r\nUpgrade: tcp")
        with closing(self.origin.accept()[0]) as remote:
            remote.settimeout(2)
            read_until(remote, b"\r\n\r\n")
            self.client.sendall(b"early")
            self.client.shutdown(socket.SHUT_WR)
            self.assertFalse(select.select([remote], [], [], 0.1)[0])
            remote.sendall(b"HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\nUpgrade: tcp\r\n\r\n")
            self.assertIn(b"101 ", read_until(self.client, b"\r\n\r\n"))
            self.assertEqual(read_until(remote, b"never"), b"early")
            remote.sendall(b"late")
            self.assertEqual(read_until(self.client, b"late"), b"late")

    def test_upgrade_opt_out_allows_fin_with_coalesced_bytes(self):
        self.send(f"GET http://127.0.0.1:{self.port}/half-close HTTP/1.1\r\n"
                  "Connection: Upgrade\r\nUpgrade: tcp", b"early")
        self.client.shutdown(socket.SHUT_WR)
        with closing(self.origin.accept()[0]) as remote:
            remote.settimeout(2)
            read_until(remote, b"\r\n\r\n")
            remote.sendall(b"HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\nUpgrade: tcp\r\n\r\n")
            self.assertIn(b"101 ", read_until(self.client, b"\r\n\r\n"))
            self.assertEqual(read_until(remote, b"never"), b"early")
            remote.sendall(b"late")
            self.assertEqual(read_until(self.client, b"late"), b"late")

    def test_upgrade(self):
        self.send(f"GET http://127.0.0.1:{self.port}/chat HTTP/1.1\r\n"
                  "Connection: keep-alive, Upgrade\r\nUpgrade: tcp", b"early")
        with closing(self.origin.accept()[0]) as remote:
            remote.settimeout(2)
            head = read_until(remote, b"\r\n\r\n")
            self.assertIn(b"Connection: Upgrade\r\nUpgrade: tcp", head)
            remote.sendall(b"HTTP/1.1 101 Switching Protocols\r\nConnection: keep-alive, Upgrade\r\n"
                           b"Upgrade: TCP\r\n\r\nfirst")
            self.assertIn(b"101 Switching Protocols", read_until(self.client, b"first"))
            self.assertEqual(read_until(remote, b"early"), b"early")
            self.client.shutdown(socket.SHUT_WR)
            self.assertEqual(remote.recv(32), b"")
            remote.sendall(b"last")
            self.assertEqual(read_until(self.client, b"last"), b"last")

    def test_bad_upgrade(self):
        self.send(f"GET http://127.0.0.1:{self.port}/chat HTTP/1.1\r\nConnection: Upgrade\r\nUpgrade: tcp")
        with closing(self.origin.accept()[0]) as remote:
            remote.settimeout(2)
            read_until(remote, b"\r\n\r\n")
            remote.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: tcp\r\n\r\n")
            self.assertIn(b"502 ", self.client.recv(1024))

    def test_http_while_tunnel_open(self):
        self.send(f"CONNECT 127.0.0.1:{self.port} HTTP/1.1")
        with closing(self.origin.accept()[0]) as remote:
            self.assertIn(b"200 ", read_until(self.client, b"\r\n\r\n"))
            with connect() as second:
                second.sendall(b"GET http://origin.invalid/blocked HTTP/1.1\r\n\r\n")
                self.assertIn(b"403 ", read_until(second, b"blocked"))
                self.assertTrue(select.select([self.proc.stdout], [], [], 2)[0])
                self.assertIn(b"synthetic ", self.proc.stdout.readline())
            remote.sendall(b"still connected")
            self.assertEqual(read_until(self.client, b"connected"), b"still connected")

    def test_auth_challenge(self):
        self.send("CONNECT challenge.invalid:443 HTTP/1.1")
        reply = read_until(self.client, b"\r\n\r\n")
        self.assertTrue(reply.startswith(b"HTTP/1.1 407 "))
        self.assertIn(b"Proxy-Authenticate: Basic", reply)

    def test_hijack(self):
        self.send("CONNECT echo.invalid:443 HTTP/1.1", b"hello")
        self.assertEqual(read_until(self.client, b"hello"), b"HTTP/1.1 200 OK\r\n\r\nhello")

    def test_redirect_tls(self):
        with tempfile.TemporaryDirectory() as tmp, ThreadPoolExecutor(1) as pool:
            key, cert = tmp + "/key.pem", tmp + "/cert.pem"
            subprocess.run(["openssl", "req", "-x509", "-newkey", "ec",
                            "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
                            "-subj", "/CN=alias.invalid", "-addext", "subjectAltName=DNS:alias.invalid",
                            "-days", "1", "-keyout", key, "-out", cert], check=True, stderr=subprocess.PIPE)
            server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server.load_cert_chain(cert, key)

            def origin():
                remote, _ = self.origin.accept()
                remote.settimeout(3)
                with server.wrap_socket(remote, server_side=True) as tls:
                    request = read_until(tls, b"\r\n\r\n")
                    tls.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                    return request

            self.send(f"CONNECT alias.invalid:{self.port} HTTP/1.1")
            self.assertIn(b"200 ", read_until(self.client, b"\r\n\r\n"))
            result = pool.submit(origin)
            context = ssl.create_default_context(cafile=cert)
            with context.wrap_socket(self.client, server_hostname="alias.invalid") as tls:
                request = b"GET / HTTP/1.1\r\nHost: alias.invalid\r\n\r\n"
                tls.sendall(request)
                reply = read_until(tls, b"\r\n\r\nok")
                self.assertTrue(reply.endswith(b"ok"))
                self.assertNotIn(b"X-Response-Hook", reply)
            self.assertEqual(result.result(), request)

    def test_chunked_continue(self):
        self.send(f"POST http://localhost:{self.port}/ HTTP/1.1\r\n"
                  "Expect: 100-continue\r\nTransfer-Encoding: chunked")
        self.assertIn(b"100 Continue", read_until(self.client, b"\r\n\r\n"))
        self.client.sendall(b"1\r\na\r\n2;flag=yes\r\nbc\r\n0\r\n\r\n")
        with closing(self.origin.accept()[0]) as remote:
            remote.settimeout(2)
            req = read_until(remote, b"\r\n\r\nabc")
            self.assertIn(b"Content-Length: 3", req)
            self.assertNotIn(b"transfer-encoding", req.lower())
            remote.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nx")
            remote.sendall(b"yz\r\n0\r\n\r\n")
            reply = read_until(self.client, b"\r\n\r\nxyz")
            self.assertIn(b"Content-Length: 3", reply)
            self.assertTrue(reply.endswith(b"xyz"))

    def test_reject_ambiguous_length(self):
        self.send(f"POST http://localhost:{self.port}/ HTTP/1.1\r\n"
                  "Transfer-Encoding: chunked\r\nContent-Length: 0")
        self.assertIn(b"400 ", self.client.recv(1024))

    def test_head(self):
        self.send(f"HEAD http://127.0.0.1:{self.port} HTTP/1.1\r\nConnection: close")
        with closing(self.origin.accept()[0]) as remote:
            remote.settimeout(2)
            read_until(remote, b"\r\n\r\n")
            remote.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 123\r\n\r\n")
            reply = read_until(self.client, b"never")
            self.assertIn(b"Content-Length: 123", reply)
            self.assertTrue(reply.endswith(b"\r\n\r\n"))

    def test_pipeline_after_body(self):
        self.send(f"POST http://127.0.0.1:{self.port}/blocked HTTP/1.1\r\nContent-Length: 3",
                  b"abcGET http://origin.invalid/blocked HTTP/1.1\r\nConnection: close\r\n\r\n")
        data = read_until(self.client, b"never")
        self.assertEqual(data.count(b"HTTP/1.1 403 "), 2)
        self.assertIn(b"Connection: keep-alive", data)
        self.assertIn(b"Connection: close", data)
        self.assertIn(b"synthetic ", self.proc.stdout.readline())

    def test_trailers(self):
        self.send(f"POST http://127.0.0.1:{self.port}/ HTTP/1.1\r\n"
                  "Transfer-Encoding: chunked\r\nTrailer: X-End",
                  b"1\r\nx\r\n0\r\nX-End: sent\r\n\r\n")
        with closing(self.origin.accept()[0]) as remote:
            remote.settimeout(2)
            req = read_until(remote, b"x-end: sent\r\n\r\n")
            self.assertIn(b"1\r\nx\r\n0\r\nx-end: sent", req)
            remote.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n"
                           b"Trailer: Grpc-Status\r\n\r\nb\r\nhello world\r\n0\r\n"
                           b"Grpc-Status: 0\r\nX-Late-Trailer: abc\r\n\r\n")
            data = read_until(self.client, b"x-late-trailer: abc\r\n\r\n")
            self.assertIn(b"Transfer-Encoding: chunked", data)
            self.assertIn(b"hello world\r\n0\r\ngrpc-status: 0\r\nx-late-trailer: abc\r\n\r\n", data)

    def test_forward(self):
        self.send(f"POST http://127.0.0.1:{self.port}/abc?q=1 HTTP/1.1\r\n"
                  "Host: wrong\r\nAccept-Encoding: gzip\r\nProxy-Authorization: secret\r\nConnection: X-Omit\r\n"
                  "X-Omit: private\r\nContent-Length: 4", b"test")
        with closing(self.origin.accept()[0]) as remote:
            remote.settimeout(2)
            req = read_until(remote, b"\r\n\r\ntest")
            self.assertIn(b"POST /abc?q=1 HTTP/1.1", req)
            self.assertIn(f"Host: 127.0.0.1:{self.port}".encode(), req)
            self.assertIn(b"X-Request-Hook: yes", req)
            self.assertNotIn(b"secret", req)
            self.assertNotIn(b"private", req)
            self.assertNotIn(b"accept-encoding", req.lower())
            remote.sendall(b"HTTP/1.1 201 Created\r\nVia: 1.1 parent\r\nContent-Length: 3\r\n\r\n\x00ok")
            reply = read_until(self.client, b"\x00ok")
            self.assertIn(b"201 ", reply)
            self.assertIn(b"Via: 1.1 blood-proxy", reply)
            self.assertIn(b"via: 1.1 parent", reply)
            self.assertIn(b"X-Response-Hook: yes", reply)
            self.assertTrue(reply.endswith(b"\x00ok"))

    def test_early_and_half_close(self):
        self.send(f"CONNECT 127.0.0.1:{self.port} HTTP/1.0", b"\x00\xff")
        with closing(self.origin.accept()[0]) as remote:
            remote.settimeout(2)
            self.assertIn(b"HTTP/1.0 200 ", read_until(self.client, b"\r\n\r\n"))
            self.assertEqual(read_until(remote, b"\xff"), b"\x00\xff")
            remote.sendall(b"ready")
            self.assertEqual(read_until(self.client, b"ready"), b"ready")
            self.client.sendall(b"next")
            self.client.shutdown(socket.SHUT_WR)
            self.assertEqual(read_until(remote, b"never"), b"next")
            remote.sendall(b"bye")
            remote.shutdown(socket.SHUT_WR)
            self.assertEqual(read_until(self.client, b"never"), b"bye")

    def test_deny(self):
        self.send(f"CONNECT localhost:{self.port} HTTP/1.1")
        self.assertIn(b"403 ", self.client.recv(1024))
        self.origin.settimeout(0.15)
        with self.assertRaises(socket.timeout):
            self.origin.accept()

    def test_short_circuit(self):
        self.send(f"GET http://127.0.0.1:{self.port}/blocked HTTP/1.1")
        data = read_until(self.client, b"blocked")
        self.assertIn(b"403 ", data)
        self.assertIn(b"X-Response-Hook: yes", data)
        self.origin.settimeout(0.15)
        with self.assertRaises(socket.timeout):
            self.origin.accept()

    def test_dial_failure(self):
        self.origin.close()
        self.send(f"CONNECT 127.0.0.1:{self.port} HTTP/1.1")
        reply = read_until(self.client, b"connection failed")
        self.assertIn(b"502 ", reply)
        self.assertTrue(reply.endswith(b"connection failed"))

    def test_response_hook_on_transport_failure(self):
        self.origin.close()
        self.send(f"GET http://127.0.0.1:{self.port}/ HTTP/1.1")
        reply = read_until(self.client, b"Bad Gateway")
        self.assertIn(b"502 ", reply)
        self.assertIn(b"X-Response-Hook: yes", reply)


if __name__ == "__main__":
    unittest.main(argv=sys.argv[:1], verbosity=2)
