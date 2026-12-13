import gzip
import importlib.metadata
import json
import os
import re
import threading
import unittest
import warnings
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import requests

from sdk.default_http_client import DefaultHTTPClient
from sdk.default_http_client_config import DefaultHTTPClientConfig
from test.accept_encoding import accepts

try:
    import brotlicffi as brotli
except ImportError:
    try:
        import brotli
    except ImportError:  # the gap these tests pin: no Brotli codec
        brotli = None


class _Handler(BaseHTTPRequestHandler):
    calls = []
    status = 503

    def _reply(self):
        length = int(self.headers.get('Content-Length') or 0)
        if length:
            self.rfile.read(length)
        _Handler.calls.append(self.command)
        self.send_response(_Handler.status)
        self.send_header('Content-Length', '0')
        self.end_headers()

    do_GET = do_PUT = do_POST = _reply

    def log_message(self, *args):
        pass


class DefaultHTTPClientRetryTest(unittest.TestCase):
    def setUp(self):
        _Handler.calls = []
        _Handler.status = 503
        self.server = HTTPServer(('127.0.0.1', 0), _Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f'http://127.0.0.1:{self.server.server_port}/v1/context'

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def make_client(self, **overrides):
        config = DefaultHTTPClientConfig()
        config.max_retries = 2
        config.retry_interval = 0
        for key, value in overrides.items():
            setattr(config, key, value)
        return DefaultHTTPClient(config)

    def test_publish_put_is_not_retried_on_status(self):
        # PUT is outside the allowed methods, so it is sent once and the
        # 503 response is returned; the caller sees an HTTPError only when
        # it calls raise_for_status(), exactly as in v0.2.4.
        response = self.make_client().put(self.url, {}, {}, bytearray(b'{}'))
        self.assertEqual(['PUT'], _Handler.calls)
        with self.assertRaises(requests.HTTPError):
            response.raise_for_status()

    def test_get_retried_on_503_then_raises_retry_error(self):
        # retries=2 means 1 initial + 2 retries = 3 attempts; once they are
        # exhausted urllib3 raises, which requests surfaces as a RetryError,
        # preserving the v0.2.4 exhausted-GET exception type.
        with self.assertRaises(requests.exceptions.RetryError):
            self.make_client().get(self.url, {}, {})
        self.assertEqual(['GET'] * 3, _Handler.calls)

    def test_get_not_retried_on_500(self):
        _Handler.status = 500
        self.make_client().get(self.url, {}, {})
        self.assertEqual(['GET'], _Handler.calls)

    def test_wider_policy_is_opt_in(self):
        # 500 is outside the default (502, 503) list, so this only retries
        # when both the status list and the allowed methods are widened.
        _Handler.status = 500
        client = self.make_client(
            retry_status_forcelist=frozenset(range(500, 600)),
            retry_allowed_methods=frozenset(['GET', 'POST', 'PUT']))
        with self.assertRaises(requests.exceptions.RetryError):
            client.put(self.url, {}, {}, bytearray(b'{}'))
        self.assertEqual(['PUT'] * 3, _Handler.calls)

    def test_legacy_duck_typed_config_keeps_v024_policy(self):
        # A v0.2.4-style config carries only the released fields.
        config = SimpleNamespace(connection_timeout=3,
                                 connection_request_timeout=1,
                                 retry_interval=0, max_retries=2)
        client = DefaultHTTPClient(config)
        with self.assertRaises(requests.exceptions.RetryError):
            client.get(self.url, {}, {})
        self.assertEqual(['GET'] * 3, _Handler.calls)
        _Handler.calls = []
        client.put(self.url, {}, {}, bytearray(b'{}'))
        self.assertEqual(['PUT'], _Handler.calls)

    def test_legacy_subclass_without_super_init(self):
        class LegacyConfig(DefaultHTTPClientConfig):
            def __init__(self):
                self.connection_timeout = 3
                self.connection_request_timeout = 1
                self.retry_interval = 0
                self.max_retries = 2

        with self.assertRaises(requests.exceptions.RetryError):
            DefaultHTTPClient(LegacyConfig()).get(self.url, {}, {})
        self.assertEqual(['GET'] * 3, _Handler.calls)


_CONTEXT = json.dumps(
    {'experiments': [{'id': i, 'name': 'exp_br_%d' % i, 'unitType': 'user_id'}
                     for i in range(1, 6)]}, separators=(',', ':'))
# _CONTEXT as brotli.compress (Brotli 1.2.0) encoded it, fixed here so the
# server side needs no codec.
_CONTEXT_BR = bytes.fromhex(
    '1b0001201c07768cb38924d8ee1e21e8d5e3c98f27fd190d5e32ab2e1bb57558'
    'bafa16991bd8e2dc773f97278e20e4821bb033c96a0fed137b68b0c57201bc3a'
    '5746fcfdce50e4871a4f41178e210253245652dd01')


class _EncodingHandler(BaseHTTPRequestHandler):
    accept_encoding = []
    force = None

    def do_GET(self):
        _EncodingHandler.accept_encoding.append(
            self.headers.get('Accept-Encoding'))
        body = _CONTEXT.encode('utf-8')
        coding = _EncodingHandler.force
        if coding == 'br':
            body = _CONTEXT_BR
        elif coding == 'gzip':
            body = gzip.compress(body)
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        if coding is not None:
            self.send_header('Content-Encoding', coding)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class DefaultHTTPClientContentEncodingTest(unittest.TestCase):
    """The context GET advertises gzip and br and decodes either, as the
    cross-SDK contextFetchCompression and contextFetchBrotli probes measure;
    a response without Content-Encoding is read as before."""

    def setUp(self):
        _EncodingHandler.accept_encoding = []
        _EncodingHandler.force = None
        self.server = HTTPServer(('127.0.0.1', 0), _EncodingHandler)
        threading.Thread(target=self.server.serve_forever,
                         daemon=True).start()
        self.url = f'http://127.0.0.1:{self.server.server_port}/v1/context'
        self.client = DefaultHTTPClient(DefaultHTTPClientConfig())

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def fetch(self):
        response = self.client.get(self.url, {}, {'X-API-Key': 'k'})
        self.assertEqual(200, response.status_code)
        return response

    def test_brotli_codec_is_installed_with_the_sdk(self):
        self.assertIsNotNone(brotli, 'neither brotli nor brotlicffi is '
                                     'importable')

    def test_brotli_codec_meets_the_declared_floor(self):
        # Codecs before 1.2.0 decode without an output limit (urllib3 2.6+
        # warns "Brotli >= 1.2.0 is required to prevent decompression
        # bombs"); before 1.2.1 (brotlicffi 1.2.1.0) the decoder has an
        # out-of-bounds write on a crafted stream (CVE-2026-111497).
        self.assertIsNotNone(brotli)
        version = tuple(int(part) for part in
                        brotli.__version__.split('.')[:3])
        self.assertGreaterEqual(version, (1, 2, 1), brotli.__version__)

    def test_package_requires_a_brotli_codec_for_every_interpreter(self):
        # A default install (no extras) must pull in the codec: brotli on
        # CPython, brotlicffi elsewhere (as urllib3's `brotli` extra), each
        # at the release fixing CVE-2026-111497; the markers are
        # complementary, so exactly one applies. Only [project].dependencies
        # counts: the same strings under optional-dependencies do not. Read
        # as text so it also runs on Python < 3.11 (no tomllib).
        path = os.path.join(os.path.dirname(__file__), '..',
                            'pyproject.toml')
        with open(path, encoding='utf-8') as f:
            source = f.read()
        project = re.search(r'^\[project\]$(.*?)(?=^\[)', source,
                            re.M | re.S).group(1)
        dependencies = re.search(r'^dependencies\s*=\s*\[(.*?)^\]',
                                 project, re.M | re.S).group(1)
        codecs = re.findall(r"^\s*'(brotli[^']*)'", dependencies, re.M)
        self.assertEqual(
            ['brotli >= 1.2.1; '
             'platform_python_implementation == "CPython"',
             'brotlicffi >= 1.2.1.0; '
             'platform_python_implementation != "CPython"'], codecs)

    def test_installed_package_requires_the_codec_without_extras(self):
        # The metadata pip resolves from: the codec requirements carry only
        # the interpreter marker, never `extra == ...`. Read from the
        # installed distribution, not an egg-info left in the source tree.
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        dists = [d for d in importlib.metadata.distributions()
                 if (d.metadata['Name'] or '').lower() == 'absmartly'
                 and not os.path.abspath(str(d.locate_file(''))
                                         ).startswith(repo)]
        if not dists:
            self.skipTest('ABSmartly is not installed outside the source')
        requires = dists[0].requires or []
        codecs = sorted(r for r in requires if r.startswith('brotli'))
        self.assertEqual(
            ['brotli>=1.2.1; '
             'platform_python_implementation == "CPython"',
             'brotlicffi>=1.2.1.0; '
             'platform_python_implementation != "CPython"'], codecs)

    def test_get_advertises_gzip_and_br(self):
        self.fetch()
        header = _EncodingHandler.accept_encoding[0]
        self.assertTrue(accepts(header, 'gzip'), header)
        self.assertTrue(accepts(header, 'br'), header)

    def test_get_decodes_a_br_response(self):
        _EncodingHandler.force = 'br'
        with warnings.catch_warnings():
            warnings.simplefilter('error')
            response = self.fetch()
            self.assertEqual('br', response.headers['Content-Encoding'])
            self.assertEqual(_CONTEXT.encode('utf-8'), response.content)

    def test_get_decodes_a_gzip_response(self):
        _EncodingHandler.force = 'gzip'
        self.assertEqual(_CONTEXT.encode('utf-8'), self.fetch().content)

    def test_get_reads_a_response_without_content_encoding(self):
        response = self.fetch()
        self.assertNotIn('Content-Encoding', response.headers)
        self.assertEqual(_CONTEXT.encode('utf-8'), response.content)

    def test_caller_accept_encoding_is_kept(self):
        self.client.get(self.url, {}, {'Accept-Encoding': 'identity'})
        self.assertEqual(['identity'], _EncodingHandler.accept_encoding)


if __name__ == '__main__':
    unittest.main()
