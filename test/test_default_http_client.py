import gzip
import importlib
import importlib.metadata
import json
import os
import platform
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
import warnings
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from unittest.mock import patch

import requests

from sdk.default_http_client import DefaultHTTPClient
from sdk.default_http_client_config import DefaultHTTPClientConfig
from test.accept_encoding import accepts

try:
    from packaging.version import Version
except ImportError:
    Version = None

# Pin the complete markers so neither the package nor the lock can change
# the codec selected on Intel macOS PyPy independently of the other.
_CODEC_REQUIREMENTS = {
    'brotli': ('1.2.1',
               'platform_python_implementation == "CPython" or '
               '(platform_python_implementation == "PyPy" and '
               'sys_platform == "darwin" and platform_machine == "x86_64")'),
    'brotlicffi': ('1.2.1.0',
                  'platform_python_implementation != "CPython" and '
                  '(platform_python_implementation != "PyPy" or '
                  'sys_platform != "darwin" or platform_machine != "x86_64")'),
}


def _required_codec():
    implementation = platform.python_implementation()
    if implementation == 'CPython' or (
            implementation == 'PyPy' and sys.platform == 'darwin'
            and platform.machine() == 'x86_64'):
        return 'brotli'
    return 'brotlicffi'


def _version_parts(version):
    return tuple(int(part) for part in version.split('.'))


def _lock_version_meets_floor(version, floor):
    parts, minimum = _version_parts(version), _version_parts(floor)
    width = max(len(parts), len(minimum))
    return (parts + (0,) * (width - len(parts))
            >= minimum + (0,) * (width - len(minimum)))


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
    br_bodies = ()
    other_requests = []
    bad_fetches = {}

    def do_GET(self):
        path = self.path.split('?', 1)[0]
        if path in ('/invalid-br/context', '/failed-br-refresh/context'):
            count = self.bad_fetches.get(path, 0)
            self.bad_fetches[path] = count + 1
            body = _CONTEXT.encode('utf-8')
            if path == '/failed-br-refresh/context' and count % 2 == 0:
                body = self.br_bodies[0]
            self.send_response(200)
            self.send_header('Content-Encoding', 'br')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == '/encoding-override':
            self._record_other_request()
            return
        _EncodingHandler.accept_encoding.append(
            self.headers.get('Accept-Encoding'))
        body = _CONTEXT.encode('utf-8')
        coding = _EncodingHandler.force
        if coding == 'br':
            index = len(_EncodingHandler.accept_encoding) - 1
            bodies = _EncodingHandler.br_bodies
            body = bodies[index] if bodies else _CONTEXT_BR
        elif coding == 'gzip':
            body = gzip.compress(body)
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        if coding is not None:
            self.send_header('Content-Encoding', coding)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _record_other_request(self):
        request_body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
        self.other_requests.append((self.command,
                                    self.headers.get('Accept-Encoding'),
                                    request_body))
        self.send_response(200)
        body = b'{}'
        if (self.command in ('PUT', 'POST')
                and accepts(self.headers.get('Accept-Encoding'), 'br')):
            self.send_header('Content-Encoding', 'br')
            body = _CONTEXT_BR
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_PUT = do_POST = _record_other_request

    def log_message(self, *args):
        pass


class DefaultHTTPClientContentEncodingTest(unittest.TestCase):
    """The context GET advertises gzip and br and decodes either, as the
    cross-SDK contextFetchCompression and contextFetchBrotli probes measure;
    a response without Content-Encoding is read as before."""

    def setUp(self):
        _EncodingHandler.accept_encoding = []
        _EncodingHandler.force = None
        _EncodingHandler.br_bodies = ()
        _EncodingHandler.other_requests = []
        _EncodingHandler.bad_fetches = {}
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
        importlib.import_module(_required_codec())

    @unittest.skipIf(Version is None, "packaging test dependency not installed")
    def test_brotli_codec_meets_the_declared_floor(self):
        # urllib3 may independently prefer a separately installed codec.
        name = _required_codec()
        version = importlib.metadata.version(name)
        floor, _ = _CODEC_REQUIREMENTS[name]
        self.assertGreaterEqual(Version(version), Version(floor))

    def test_installed_package_requires_the_codec_without_extras(self):
        # A default install (no extras) must pull in a patched codec
        # (CVE-2026-111497): brotli on CPython and on PyPy for Intel macOS
        # (the only codec with a PyPy wheel there), brotlicffi elsewhere,
        # as in urllib3's `brotli` extra. The markers are complementary, so
        # exactly one applies, and neither is behind an extra. Read from the
        # installed distribution, not an egg-info left in the source tree.
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        dists = [d for d in importlib.metadata.distributions()
                 if (d.metadata['Name'] or '').lower() == 'absmartly'
                 and os.path.abspath(str(d.locate_file(''))) != repo]
        if not dists:
            self.skipTest('ABSmartly is not installed outside the source')
        requires = dists[0].requires or []
        codecs = sorted(r for r in requires if r.startswith('brotli'))
        self.assertEqual(
            sorted(f'{name}>={floor}; {marker}' for name, (floor, marker)
                   in _CODEC_REQUIREMENTS.items()), codecs)

    def test_requirements_lock_pins_patched_codecs(self):
        path = os.path.join(os.path.dirname(__file__), '..',
                            'requirements.txt')
        pins = {}
        with open(path, encoding='utf-8') as f:
            for line in f:
                match = re.match(r'^\s*(brotlicffi|brotli)(?![\w.-])',
                                 line, re.IGNORECASE)
                if not match:
                    continue
                name = match[1].lower()
                self.assertNotIn(name, pins, f'Duplicate codec pin: {line}')
                specifier, _, marker = line[match.end():].partition(';')
                pin = re.fullmatch(r'\s*==\s*([0-9.]+)\s*', specifier)
                self.assertIsNotNone(pin, f'Expected exact codec pin: {line}')
                pins[name] = pin[1], marker.strip()
        self.assertEqual(set(_CODEC_REQUIREMENTS), set(pins))
        for name, (floor, marker) in _CODEC_REQUIREMENTS.items():
            with self.subTest(codec=name):
                version, locked_marker = pins[name]
                self.assertTrue(_lock_version_meets_floor(version, floor),
                                f'{version} is below {floor}')
                self.assertEqual(marker, locked_marker)

    @unittest.skipUnless(os.environ.get('SDK_TEST_BOTH_BROTLI_CODECS') == '1',
                         'requires the isolated dual-codec test environment')
    def test_sdk_preserves_decoder_and_negotiation_with_both_codecs(self):
        self._compare_codec_selection(self.url.removesuffix('/v1/context'))

    @unittest.skipUnless(
        os.environ.get('SDK_TEST_BOTH_BROTLI_CODECS') == '1'
        or os.environ.get('SDK_TEST_DEFAULT_BROTLI_HTTPS') == '1',
        'requires an HTTPS test environment')
    def test_sdk_preserves_decoder_and_negotiation_over_https(self):
        openssl = shutil.which('openssl')
        self.assertIsNotNone(openssl, 'the HTTPS test environment needs openssl')
        with tempfile.TemporaryDirectory() as directory:
            cert = os.path.join(directory, 'cert.pem')
            key = os.path.join(directory, 'key.pem')
            subprocess.run(
                [openssl, 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
                 '-days', '1', '-subj', '/CN=localhost', '-addext',
                 'subjectAltName=IP:127.0.0.1', '-keyout', key, '-out', cert],
                check=True, capture_output=True, timeout=10)
            with HTTPServer(('127.0.0.1', 0), _EncodingHandler) as server:
                tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                tls.load_cert_chain(cert, key)
                server.socket = tls.wrap_socket(server.socket,
                                                server_side=True)
                thread = threading.Thread(target=server.serve_forever,
                                          daemon=True)
                thread.start()
                try:
                    url = f'https://127.0.0.1:{server.server_port}'
                    with patch.dict(os.environ):
                        os.environ.pop('REQUESTS_CA_BUNDLE', None)
                        os.environ.pop('CURL_CA_BUNDLE', None)
                        with self.assertRaises(requests.exceptions.SSLError):
                            self.client.get(url + '/context', {}, {})
                    with patch.dict(os.environ, {'REQUESTS_CA_BUNDLE': cert}):
                        self._compare_codec_selection(url)
                finally:
                    server.shutdown()
                    thread.join(timeout=10)

    def _compare_codec_selection(self, url):
        from urllib3 import response

        codec = response.brotli

        _EncodingHandler.force = 'br'
        _EncodingHandler.br_bodies = tuple(
            codec.compress(json.dumps({'experiments': [{
                'id': 1, 'name': 'compressed', 'iteration': iteration,
                'unitType': 'user_id', 'split': split, 'seedHi': 0,
                'seedLo': 0, 'trafficSeedHi': 0, 'trafficSeedLo': 0,
                'trafficSplit': [0, 1], 'fullOnVariant': 0,
                'applications': [{'name': 'website'}],
                'variants': [{'name': 'A'}, {'name': 'B'}],
            }]}).encode('utf-8'))
            for iteration, split in [(1, [0, 1])] + [(1, [0, 1]), (2, [1, 0])] * 2
        )
        probe = """
import importlib.util
import os
import sys
import warnings
from unittest.mock import patch

mode, url, *expected = sys.argv[1:]
codecs = {'brotli', 'brotlicffi'}
assert not {'requests', 'urllib3', 'brotli', 'brotlicffi'} & sys.modules.keys()
if os.environ.get('SDK_TEST_BOTH_BROTLI_CODECS') == '1':
    for name in codecs:
        assert importlib.util.find_spec(name) is not None, f'Missing {name}'
assert not {'requests', 'urllib3', 'brotli', 'brotlicffi'} & sys.modules.keys()
if mode == 'sdk-first':
    from sdk import ABsmartly, ContextConfig

import requests
import urllib3.response
from urllib3.exceptions import InsecureRequestWarning

warnings.simplefilter('error', InsecureRequestWarning)
selected = urllib3.response.brotli
if mode == 'requests-first':
    from sdk import ABsmartly, ContextConfig

assert urllib3.response.brotli is selected
assert selected.__name__ in ('brotli', 'brotlicffi')
if expected:
    assert selected.__name__ == expected[0]
    assert sorted(codecs & sys.modules.keys()) == expected[1:]
with patch.object(selected, 'Decompressor',
                  wraps=selected.Decompressor) as decoder:
    if mode != 'requests':
        sdk = ABsmartly.create(endpoint=url, api_key='test',
                              application='website', environment='dev')
        config = ContextConfig()
        config.units = {'user_id': '123456789'}
        context = sdk.create_context(config)
        context.wait_until_ready_async().result(timeout=5)
        assert decoder.called, 'create did not use the Requests decoder'
        assert context.get_data().experiments[0].iteration == 1
        assert context.peek_treatment('compressed') == 1
        decoder.reset_mock()
        context.refresh_async().result(timeout=5)
        assert decoder.called, 'refresh did not use the Requests decoder'
        assert context.get_data().experiments[0].iteration == 2
        assert context.peek_treatment('compressed') == 0
        if url.startswith('https:'):
            from sdk.json.publish_event import PublishEvent

            context.track('tls-wire-probe', {'value': 42})
            context.publish_async().result(timeout=5)
            published = sdk.client.publish(PublishEvent()).result(timeout=5)
            assert published.experiments[0].name == 'exp_br_1'
            http_client = sdk.client.http_client
            payload = bytearray(b'{"probe": "post"}')
            response = http_client.post(url + '/context', {}, {}, payload)
            response.raise_for_status()
            assert response.json()['experiments'][0]['name'] == 'exp_br_1'
            http_client.get(url + '/encoding-override', {},
                            {'Accept-Encoding': 'identity'}).raise_for_status()
            for method in (http_client.put, http_client.post):
                response = method(url + '/context', {},
                                  {'Accept-Encoding': 'identity'}, payload)
                response.raise_for_status()
                assert response.json() == {}
                assert 'Content-Encoding' not in response.headers

            from sdk.context_event_logger import EventType
            from test.test_local_server_integration import RecordingLogger

            def context_at(path, logger=None):
                client = ABsmartly.create(endpoint=url + path, api_key='test',
                                         application='website', environment='dev',
                                         event_logger=logger)
                result = client.create_context(config)
                result.wait_until_ready_async().result(timeout=5)
                return result

            failed = context_at('/invalid-br')
            assert failed.is_failed()
            assert isinstance(failed.ready_error,
                              requests.exceptions.ContentDecodingError)
            failed.close()

            logger = RecordingLogger()
            retained = context_at('/failed-br-refresh', logger)
            assert logger.ready_logged.wait(timeout=5)
            before = retained.get_data()
            assert before.experiments[0].iteration == 1
            try:
                retained.refresh_async().result(timeout=5)
            except requests.exceptions.ContentDecodingError as error:
                assert [event for event, _ in logger.events] == [
                    EventType.READY, EventType.ERROR]
                assert logger.events[-1][1] is error
            else:
                raise AssertionError('Mislabeled HTTPS refresh succeeded')
            assert not retained.is_failed()
            assert retained.get_data() is before
            assert retained.peek_treatment('compressed') == 1
            retained.close()
        context.close()
    else:
        response = requests.get(url + '/context', timeout=5)
        response.raise_for_status()
        assert response.json()['experiments'][0]['iteration'] == 1
        assert decoder.called, 'Requests did not use its selected decoder'
        if url.startswith('https:'):
            for method in ('PUT', 'POST'):
                response = requests.request(method, url + '/context',
                                            data=b'{"probe": "post"}', timeout=5)
                response.raise_for_status()
                assert response.json()['experiments'][0]['name'] == 'exp_br_1'
            requests.get(url + '/encoding-override', timeout=5,
                         headers={'Accept-Encoding': 'identity'}).raise_for_status()
            for method in ('PUT', 'POST'):
                response = requests.request(method, url + '/context', timeout=5,
                                            headers={'Accept-Encoding': 'identity'},
                                            data=b'{"probe": "post"}')
                response.raise_for_status()
                assert response.json() == {}
assert urllib3.response.brotli is selected
if expected:
    assert sorted(codecs & sys.modules.keys()) == expected[1:]
print(selected.__name__, *sorted(codecs & sys.modules.keys()))
"""
        command = [sys.executable, '-c', probe]
        baseline_selection = subprocess.check_output(command + ['requests', url],
                                        text=True, timeout=15).split()
        for mode in ('sdk-first', 'requests-first'):
            with self.subTest(import_order=mode):
                subprocess.run(command + [mode, url] + baseline_selection,
                               check=True, timeout=15)
        baseline, *sdk_headers = _EncodingHandler.accept_encoding
        self.assertTrue(accepts(baseline, 'br'), baseline)
        self.assertEqual([baseline] * 4, sdk_headers)
        if url.startswith('https:'):
            requests_methods = [('PUT', baseline), ('POST', baseline),
                                ('GET', 'identity'), ('PUT', 'identity'),
                                ('POST', 'identity')]
            sdk_methods = [('PUT', baseline)] + requests_methods
            self.assertEqual(requests_methods + sdk_methods * 2,
                             [(method, encoding) for method, encoding, _
                              in _EncodingHandler.other_requests])
            for index in (5, 11):
                goal, = json.loads(_EncodingHandler.other_requests[index][2])['goals']
                self.assertEqual('tls-wire-probe', goal['name'])
                self.assertEqual({'value': 42}, goal['properties'])
            for method, _, body in _EncodingHandler.other_requests:
                if method == 'POST':
                    self.assertEqual(b'{"probe": "post"}', body)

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
