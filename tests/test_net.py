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

    def idle(self):
        return sum(pool.qsize() for pool in net._POOLS.values())

    def test_warm_connects_once_and_the_next_request_uses_the_connection(self):
        self.assertTrue(net.warm(self.url('/')))
        self.assertFalse(net.warm(self.url('/')), 'a fresh connection is already there')
        self.assertEqual(1, self.idle())
        warmed = net._POOLS[('http', '127.0.0.1', self.port)].queue[0][0].sock.getsockname()[1]
        net.request('GET', self.url('/plain'), timeout=5)
        self.assertEqual([warmed], self.client_ports)

    def test_warm_replaces_a_connection_that_expires_soon(self):
        from unittest.mock import patch
        import time
        self.assertTrue(net.warm(self.url('/')))
        with patch.object(net.time, 'monotonic', return_value=time.monotonic() + net._IDLE_TIMEOUT - 10):
            self.assertTrue(net.warm(self.url('/')))

    def test_warm_never_raises(self):
        import socket
        with socket.socket() as unused:
            unused.bind(('127.0.0.1', 0))  # bound but not listening: refused
            self.assertFalse(net.warm('http://127.0.0.1:%d/' % unused.getsockname()[1]))
        self.assertFalse(net.warm('ftp://example.test/'))
        self.assertEqual(0, self.idle())

    def test_connections_send_small_packets_at_once(self):
        import socket
        net.warm(self.url('/'))
        sock = net._POOLS[('http', '127.0.0.1', self.port)].queue[0][0].sock
        self.assertTrue(sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY))

    def test_a_stream_returns_to_the_pool_only_after_the_full_body(self):
        for size, reusable, idle in ((None, True, 1), (2, True, 0), (None, False, 0)):
            with self.subTest(size=size, reusable=reusable):
                net.close_all()
                status, _, _, response, release = net.open_stream(self.url('/plain'), timeout=5)
                self.assertEqual(200, status)
                response.read1(size or 100)
                release(reusable)
                self.assertEqual(idle, self.idle())
        net.close_all()
        _, _, _, response, release = net.open_stream(self.url('/plain'), timeout=5)
        response.read1(100)
        release(True)
        self.assertEqual(b'plain ok', net.request('GET', self.url('/plain'), timeout=5))
        self.assertEqual(self.client_ports[-2], self.client_ports[-1])

    def test_a_stream_keeps_the_encoding_of_the_caller_and_retries_a_stale_socket(self):
        net.request('GET', self.url('/plain'), timeout=5)
        self.drop_next_keepalive = True
        status, _, _, response, release = net.open_stream(
            self.url('/plain'), headers={'Accept-Encoding': 'identity'}, timeout=5)
        self.assertEqual((200, b'plain ok'), (status, response.read()))
        release(True)
        self.assertEqual('identity', self.request_headers[-1]['Accept-Encoding'])

    def test_another_thread_can_abort_a_stalled_request_in_every_phase(self):
        # A closed file descriptor does not wake a thread that waits for the server.
        import socket
        import time
        silent = socket.socket()
        self.addCleanup(silent.close)
        silent.bind(('127.0.0.1', 0))
        silent.listen(5)
        silent_port = silent.getsockname()[1]
        for name, url in (('response', 'http://127.0.0.1:%d/' % silent_port),
                          ('TLS handshake', 'https://127.0.0.1:%d/' % silent_port),
                          ('TCP connect', 'http://10.255.255.1:81/')):
            with self.subTest(phase=name):
                conns, errors = [], []

                def run():
                    try:
                        net.open_stream(url, timeout=20, on_connection=conns.append)
                    except OSError as exc:
                        errors.append(exc)
                thread = threading.Thread(target=run, daemon=True)
                thread.start()
                time.sleep(0.2)
                conns[0].abort()
                thread.join(2)
                self.assertFalse(thread.is_alive())
                self.assertEqual(1, len(errors))

    def test_an_abort_before_the_connect_stops_the_request(self):
        with self.assertRaises(OSError):
            net.open_stream(self.url('/plain'), timeout=5, on_connection=lambda conn: conn.abort())
        self.assertEqual([], self.client_ports)

    def test_the_pool_keeps_a_socket_for_every_dearrow_worker(self):
        import extras
        self.assertGreaterEqual(net._POOL_SIZE, extras.DEARROW_WORKERS)

    def test_on_release_runs_before_pooling_and_aborted_sockets_are_not_pooled(self):
        events = []

        def attach(conn):
            events.append(('attach', self.idle()))

        def detach(conn):
            events.append(('release', self.idle()))

        self.assertEqual(b'plain ok', net.request(
            'GET', self.url('/plain'), timeout=5, on_connection=attach, on_release=detach))
        self.assertEqual([('attach', 0), ('release', 0)], events)
        self.assertEqual(1, self.idle())
        # An aborted connection never returns to the pool even if a response finished.
        net.close_all()
        aborted = []

        def abort_on_release(conn):
            conn.aborted = True
            aborted.append(conn)

        self.assertEqual(b'plain ok', net.request(
            'GET', self.url('/plain'), timeout=5, on_release=abort_on_release))
        self.assertEqual(1, len(aborted))
        self.assertEqual(0, self.idle())


if __name__ == '__main__':
    unittest.main()
