import socket
import select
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


class Proxy(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.proc = subprocess.Popen([sys.argv[1]], stdout=subprocess.PIPE, bufsize=0)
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
        self.send(f"HEAD http://127.0.0.1:{self.port} HTTP/1.1")
        with closing(self.origin.accept()[0]) as remote:
            remote.settimeout(2)
            read_until(remote, b"\r\n\r\n")
            remote.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 123\r\n\r\n")
            reply = read_until(self.client, b"never")
            self.assertIn(b"Content-Length: 123", reply)
            self.assertTrue(reply.endswith(b"\r\n\r\n"))

    def test_forward(self):
        self.send(f"POST http://127.0.0.1:{self.port}/abc?q=1 HTTP/1.1\r\n"
                  "Host: wrong\r\nProxy-Authorization: secret\r\nConnection: X-Omit\r\n"
                  "X-Omit: private\r\nContent-Length: 4", b"test")
        with closing(self.origin.accept()[0]) as remote:
            remote.settimeout(2)
            req = read_until(remote, b"\r\n\r\ntest")
            self.assertIn(b"POST /abc?q=1 HTTP/1.1", req)
            self.assertIn(f"Host: 127.0.0.1:{self.port}".encode(), req)
            self.assertIn(b"X-Request-Hook: yes", req)
            self.assertNotIn(b"secret", req)
            self.assertNotIn(b"private", req)
            remote.sendall(b"HTTP/1.1 201 Created\r\nContent-Length: 3\r\n\r\n\x00ok")
            reply = read_until(self.client, b"\x00ok")
            self.assertIn(b"201 ", reply)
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
        self.assertIn(b"502 ", self.client.recv(1024))


if __name__ == "__main__":
    unittest.main(argv=sys.argv[:1], verbosity=2)
