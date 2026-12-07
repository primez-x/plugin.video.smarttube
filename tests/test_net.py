"""Failure modes and keep-alive behavior of the stdlib HTTP pool."""
import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
import threading
import unittest
import urllib.error

sys.path.insert(0, str(Path(__file__).parents[1] / 'resources/lib'))
import net  # noqa: E402


class NetPoolTests(unittest.TestCase):
    def setUp(self):
        net.close_all()
        self.addCleanup(net.close_all)
        self.client_ports = []
        self.request_headers = []
        self.drop_next_keepalive = False
        test_case = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def _send(self, status, body=b'', headers=None):
                test_case.client_ports.append(self.client_address[1])
                test_case.request_headers.append(dict(self.headers.items()))
                self.send_response(status)
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def do_GET(self):
                if test_case.drop_next_keepalive:
                    test_case.drop_next_keepalive = False
                    self.close_connection = True
                    return
                if self.path == '/gzip':
                    payload = gzip.compress(b'hello compressed world')
                    self._send(200, payload, {'Content-Encoding': 'gzip'})
                elif self.path == '/plain':
                    self._send(200, b'plain ok')
                elif self.path == '/redirect':
                    self._send(302, b'', {'Location': '/plain'})
                elif self.path == '/loop':
                    self._send(302, b'', {'Location': '/loop'})
                elif self.path == '/missing':
                    self._send(404, b'not found')
                else:
                    self._send(503, b'unavailable')

            def do_POST(self):
                length = int(self.headers.get('Content-Length') or '0')
                body = self.rfile.read(length) if length else b''
                if test_case.drop_next_keepalive:
                    test_case.drop_next_keepalive = False
                    self.close_connection = True
                    return
                self._send(200, body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def url(self, path):
        return 'http://127.0.0.1:%d%s' % (self.port, path)

    def test_keepalive_reuses_socket_and_decompresses_gzip(self):
        first = net.request('GET', self.url('/gzip'), timeout=5)
        second = net.request('POST', self.url('/echo'), data=b'ping', timeout=5)
        self.assertEqual(b'hello compressed world', first)
        self.assertEqual(b'ping', second)
        self.assertEqual(self.client_ports[0], self.client_ports[1])
        self.assertIn('gzip', self.request_headers[0].get('Accept-Encoding', ''))

    def test_stale_pooled_socket_retries_once(self):
        self.assertEqual(b'plain ok', net.request('GET', self.url('/plain'), timeout=5))
        self.drop_next_keepalive = True
        self.assertEqual(b'plain ok', net.request('GET', self.url('/plain'), timeout=5))
        self.assertEqual(2, len(self.client_ports))
        self.assertNotEqual(self.client_ports[0], self.client_ports[1])

    def test_a_written_post_is_not_sent_twice_unless_idempotent(self):
        self.assertEqual(b'ping', net.request('POST', self.url('/echo'), data=b'ping', timeout=5))
        self.drop_next_keepalive = True
        with self.assertRaises(urllib.error.URLError):
            net.request('POST', self.url('/echo'), data=b'state', timeout=5)
        self.assertEqual(1, len(self.client_ports), 'the server saw the POST once')

        self.assertEqual(b'ping', net.request('POST', self.url('/echo'), data=b'ping', timeout=5))
        self.drop_next_keepalive = True
        self.assertEqual(b'read', net.request(
            'POST', self.url('/echo'), data=b'read', timeout=5, idempotent=True))
        self.assertEqual(3, len(self.client_ports))

    def test_innertube_reads_are_marked_idempotent(self):
        from unittest.mock import patch
        import innertube

        with patch.object(net, 'request', return_value=b'{}') as request:
            innertube._default_opener('https://example.test/youtubei/v1/browse', b'{}', {}, 5)
        self.assertTrue(request.call_args.kwargs.get('idempotent'))

    def test_bounded_get_redirects_and_http_errors(self):
        self.assertEqual(b'plain ok', net.request('GET', self.url('/redirect'), timeout=5))
        with self.assertRaises(urllib.error.HTTPError) as missing:
            net.request('GET', self.url('/missing'), timeout=5)
        self.assertEqual(404, missing.exception.code)
        with self.assertRaises(urllib.error.HTTPError) as loop:
            net.request('GET', self.url('/loop'), timeout=5)
        self.assertEqual(302, loop.exception.code)


    def test_a_connection_idle_for_minutes_is_reused(self):
        # 0995d75 dropped idle sockets after 60 s, so most clicks paid a new TLS handshake.
        from unittest.mock import patch
        import time
        self.assertEqual(b'plain ok', net.request('GET', self.url('/plain'), timeout=5))
        later = time.monotonic() + 240
        with patch.object(net.time, 'monotonic', return_value=later):
            self.assertEqual(b'plain ok', net.request('GET', self.url('/plain'), timeout=5))
        self.assertEqual(self.client_ports[0], self.client_ports[1])
        # A server that closed the idle socket meanwhile costs one transparent retry.
        self.drop_next_keepalive = True
        with patch.object(net.time, 'monotonic', return_value=later + 240):
            self.assertEqual(b'plain ok', net.request('GET', self.url('/plain'), timeout=5))

    def test_the_pool_keeps_a_socket_for_every_dearrow_worker(self):
        import extras
        self.assertGreaterEqual(net._POOL_SIZE, extras.DEARROW_WORKERS)


if __name__ == '__main__':
    unittest.main()
