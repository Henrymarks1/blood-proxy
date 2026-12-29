import gzip
import http.server
import os
import pathlib
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):
        self.connection.settimeout(2)
        data = bytearray()
        while True:
            size = int(self.rfile.readline(), 16)
            if not size:
                break
            data.extend(self.rfile.read(size))
            if self.rfile.read(2) != b"\r\n":
                return
        trailers = []
        while line := self.rfile.readline():
            if line == b"\r\n":
                break
            trailers.append(line)
        self.server.uploads.append((self.headers.get("Transfer-Encoding"), self.headers.get("Content-Length"),
                                    self.headers.get("Trailer"), bytes(data), trailers))
        self.send_response(204)
        self.end_headers()

    def do_GET(self):
        self.server.paths.append(self.path)
        self.server.encodings.append(self.headers.get("Accept-Encoding"))
        self.server.seen.set()
        if self.server.pause:
            self.server.release.wait(4)
        if self.server.stall:
            self.server.release.wait(5)
            self.close_connection = True
            return
        if self.server.trailers:
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Trailer", "Grpc-Status")
            self.end_headers()
            self.wfile.write(b"4\r\ndata\r\n0\r\nGrpc-Status: 0\r\nX-Late: done\r\n\r\n")
            return
        data = gzip.compress(b"decoded")
        self.send_response(200)
        self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class Origin(http.server.ThreadingHTTPServer):
    def get_request(self):
        self.connections += 1
        return super().get_request()


class Transport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.cert = str(pathlib.Path(tmp.name) / "cert.pem")
        cls.key = str(pathlib.Path(tmp.name) / "key.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt",
                        "ec_paramgen_curve:P-256", "-nodes", "-subj", "/CN=localhost",
                        "-addext", "subjectAltName=DNS:localhost", "-days", "1",
                        "-keyout", cls.key, "-out", cls.cert], check=True, stderr=subprocess.PIPE)

    def setUp(self):
        self.server = Origin(("127.0.0.1", 0), Handler)
        self.server.connections = 0
        self.server.paths = []
        self.server.uploads = []
        self.server.seen = threading.Event()
        self.server.encodings = []
        self.server.stall = False
        self.server.pause = False
        self.server.trailers = False
        self.server.release = threading.Event()
        self.addCleanup(self.server.server_close)
        self.port = self.server.server_port

    def start(self, tls=False):
        if tls:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(self.cert, self.key)
            self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.release.set)

    def fetch(self, scheme="http", host="127.0.0.1", ca="", mode="direct", timeout=4000,
              expected=0, env=None, port=None):
        clean = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
        result = subprocess.run([sys.argv[1], scheme, host, str(port or self.port), ca, mode, str(timeout)],
                                env={**clean, **(env or {})}, timeout=6, capture_output=True)
        self.assertEqual(result.returncode, expected, result.stderr)
        return result.stdout

    def test_reuse_and_decompress(self):
        self.start()
        self.assertEqual(self.fetch(), b"200::decoded\n" * 2)
        self.assertEqual(self.server.connections, 1)
        self.assertEqual(self.server.paths, ["/probe", "/probe"])
        self.assertIn("gzip", self.server.encodings[0])

    def test_tls_verification(self):
        self.start(tls=True)
        self.fetch("https", "localhost", expected=1)
        self.fetch("https", "127.0.0.1", ca=self.cert, expected=1)
        self.assertEqual(self.server.paths, [])
        self.assertEqual(self.fetch("https", "localhost", ca=self.cert), b"200::decoded\n" * 2)
        self.fetch("https", "localhost", ca=self.cert, mode="h2-trailers", expected=1)

    def test_chunked_trailers(self):
        self.server.trailers = True
        self.start()
        self.assertEqual(self.fetch(), b"200::data\ngrpc-status: 0\nx-late: done\n" * 2)

    def test_request_trailers(self):
        self.start()
        self.assertEqual(self.fetch(mode="upload"), b"204::\n" * 2)
        self.assertEqual(self.server.uploads, [
            ("chunked", None, "X-Sum, X-End", data, [b"X-Sum: done\r\n", b"X-End: two\r\n"])
            for data in (b"", b"payload")
        ])

    def test_invalid_request_trailer_rejected_before_dial(self):
        self.start()
        self.fetch(mode="invalid-trailer", expected=1)
        self.assertEqual(self.server.connections, 0)

    def proxy_client(self, path="/first"):
        proc = subprocess.Popen([sys.argv[1], "http", "127.0.0.1", str(self.port), "", "serve", "8000"],
                                stdout=subprocess.PIPE)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.terminate)
        client = socket.create_connection(("127.0.0.1", int(proc.stdout.readline())), timeout=4)
        self.addCleanup(client.close)
        client.sendall(f"GET http://127.0.0.1:{self.port}{path} HTTP/1.1\r\n\r\n".encode())
        self.assertTrue(self.server.seen.wait(2))
        return proc, client

    def test_disconnect_cancels_buffered_transfer(self):
        self.server.stall = True
        self.start()
        proc, client = self.proxy_client()
        client.close()
        self.assertEqual(proc.wait(timeout=4), 0)
        self.assertEqual(proc.stdout.read(), b"error 42\n")

    def test_half_close_opt_out_preserves_curl_reply(self):
        self.server.pause = True
        self.start()
        proc, client = self.proxy_client("/half-close")
        client.shutdown(socket.SHUT_WR)
        self.server.release.set()
        reply = bytearray()
        while part := client.recv(4096):
            reply.extend(part)
        self.assertTrue(reply.endswith(b"\r\n\r\ndecoded"))
        self.assertEqual(proc.wait(timeout=2), 0)

    def test_disconnect_monitor_leaves_next_request_intact(self):
        self.server.pause = True
        self.start()
        proc, client = self.proxy_client()
        client.sendall(f"GET http://127.0.0.1:{self.port}/next HTTP/1.1\r\n\r\n".encode())
        self.server.release.set()
        reply = bytearray()
        while part := client.recv(4096):
            reply.extend(part)
        self.assertEqual(reply.count(b"HTTP/1.1 200 "), 2)
        self.assertEqual(proc.wait(timeout=2), 0)
        self.assertEqual(self.server.paths, ["/first", "/next"])

    def test_http2(self):
        binary = str(pathlib.Path(self.key).with_name("h2_origin"))
        fixture = pathlib.Path(__file__).with_name("h2_origin.go")
        subprocess.run(["go", "build", "-o", binary, str(fixture)], check=True)
        with subprocess.Popen([binary, self.cert, self.key], stdout=subprocess.PIPE) as origin:
            try:
                port = int(origin.stdout.readline())
                normal = self.fetch("https", "localhost", ca=self.cert, port=port)
                self.assertEqual(normal.count(b"200::HTTP/2.0\n"), 2)
                result = self.fetch("https", "localhost", ca=self.cert, port=port, mode="h2-trailers")
                self.assertEqual(result.count(b"200::HTTP/2.0\n"), 2)
                self.assertEqual(result.count(b"grpc-status: 0\n"), 2)
                self.assertEqual(result.count(b"x-late: done\n"), 2)
            finally:
                origin.terminate()

    def test_environment_opt_in(self):
        self.start()
        parent = {"http_proxy": f"http://127.0.0.1:{self.port}"}
        self.fetch(mode="env", host="origin.invalid", port=8123, env=parent)
        self.assertEqual(self.server.paths, ["http://origin.invalid:8123/probe"] * 2)
        poison = {"http_proxy": "http://127.0.0.1:1"}
        self.fetch(env=poison)
        self.fetch(mode="env", env={**poison, "no_proxy": "127.0.0.1"})
        self.assertEqual(self.server.paths[2:], ["/probe"] * 4)

    def test_deadline(self):
        self.server.stall = True
        self.start()
        self.fetch(timeout=150, expected=3)
        self.assertEqual(self.server.paths, ["/probe"])

    def test_cancel(self):
        self.server.stall = True
        self.start()
        self.fetch(mode="cancel", expected=4)
        self.assertEqual(self.server.paths, ["/probe"])


if __name__ == "__main__":
    unittest.main(argv=sys.argv[:1], verbosity=2)
