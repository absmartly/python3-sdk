import gzip
import importlib
import importlib.metadata
import json
import os
import platform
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

from packaging.markers import Marker
from packaging.requirements import Requirement
from packaging.version import Version

from test import requirements_lock
from test.brotli_support import requires_brotli, without_brotli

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


def _experiment_payload(iteration, split):
    """One experiment whose served variant shows which payload was applied.

    Variant 2 (iteration 2) is neither the control fallback nor the variant
    of iteration 1, and only it defines the `refreshed` variable.
    """
    return {'experiments': [{
        'id': 1, 'name': 'compressed', 'iteration': iteration,
        'unitType': 'user_id', 'split': split, 'seedHi': 0, 'seedLo': 0,
        'trafficSeedHi': 0, 'trafficSeedLo': 0, 'trafficSplit': [0, 1],
        'fullOnVariant': 0, 'applications': [{'name': 'website'}],
        'variants': [{'name': 'A', 'config': None},
                     {'name': 'B', 'config': None},
                     {'name': 'C', 'config': '{"refreshed": true}'}],
    }]}


class _EncodingHandler(BaseHTTPRequestHandler):
    """Loopback collector. GETs of /v1/context serve `force` coding; every
    other path is a probe whose responses come from `routes`, keyed by
    path, and whose requests are recorded under that path."""
    accept_encoding = []
    force = None
    # path -> list of (content_encoding or None, body) served in order; the
    # last entry repeats.
    routes = {}
    requests = {}

    def _route(self):
        path = self.path.split('?', 1)[0]
        length = int(self.headers.get('Content-Length') or 0)
        body = self.rfile.read(length) if length else b''
        seen = self.requests.setdefault(path, [])
        seen.append((self.command, self.headers.get('Accept-Encoding'), body))
        responses = self.routes[path]
        coding, payload = responses[min(len(seen), len(responses)) - 1]
        if callable(payload):
            coding, payload = payload(self)
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        if coding is not None:
            self.send_header('Content-Encoding', coding)
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path.split('?', 1)[0] != '/v1/context':
            self._route()
            return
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

    do_PUT = do_POST = _route

    def log_message(self, *args):
        pass


class DefaultHTTPClientContentEncodingTest(unittest.TestCase):
    """The context GET advertises gzip and br and decodes either, as the
    cross-SDK contextFetchCompression and contextFetchBrotli probes measure;
    a response without Content-Encoding is read as before."""

    def setUp(self):
        _EncodingHandler.accept_encoding = []
        _EncodingHandler.force = None
        _EncodingHandler.routes = {}
        _EncodingHandler.requests = {}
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

    @requires_brotli
    def test_brotli_codec_is_installed_with_the_extra(self):
        importlib.import_module(_required_codec())

    @requires_brotli
    def test_brotli_codec_meets_the_declared_floor(self):
        # urllib3 may independently prefer a separately installed codec.
        name = _required_codec()
        version = importlib.metadata.version(name)
        floor, _ = _CODEC_REQUIREMENTS[name]
        self.assertGreaterEqual(Version(version), Version(floor))

    def _installed_requirements(self):
        # Read from the installed distribution, not an egg-info left in the
        # source tree.
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        dists = [d for d in importlib.metadata.distributions()
                 if (d.metadata['Name'] or '').lower() == 'absmartly'
                 and os.path.abspath(str(d.locate_file(''))) != repo]
        if not dists:
            self.skipTest('ABSmartly is not installed outside the source')
        return [Requirement(r) for r in dists[0].requires or []]

    def test_plain_install_has_the_released_dependencies(self):
        # `pip install absmartly` keeps 0.5.0's dependencies: no codec.
        plain = [r for r in self._installed_requirements()
                 if r.marker is None or 'extra ==' not in str(r.marker)]
        self.assertEqual(['jsons>=1.6.3', 'requests>=2.28.1',
                          'urllib3>=1.26.12'],
                         sorted(str(r) for r in plain))

    def test_brotli_extra_requires_a_patched_codec(self):
        # `absmartly[brotli]` adds a patched codec (CVE-2026-111497):
        # brotli on CPython and on PyPy for Intel macOS (the only codec with
        # a PyPy wheel there), brotlicffi elsewhere, as in urllib3's
        # `brotli` extra. The markers are complementary, so exactly one
        # applies.
        extra = [r for r in self._installed_requirements()
                 if r.marker is not None and 'extra == "brotli"' in str(r.marker)]
        self.assertEqual(sorted(_CODEC_REQUIREMENTS),
                         sorted(r.name for r in extra))
        for requirement in extra:
            floor, marker = _CODEC_REQUIREMENTS[requirement.name]
            with self.subTest(codec=requirement.name):
                self.assertEqual(f'>={floor}', str(requirement.specifier))
                self.assertEqual(
                    Marker(f'({marker}) and extra == "brotli"'),
                    requirement.marker)

    def test_requirements_lock_has_no_codec(self):
        path = os.path.join(os.path.dirname(__file__), '..',
                            'requirements.txt')
        pins = requirements_lock.read_pins(path)
        self.assertFalse(set(_CODEC_REQUIREMENTS) & set(pins))

    def test_brotli_lock_pins_patched_codecs(self):
        path = os.path.join(os.path.dirname(__file__), '..',
                            'requirements-brotli.txt')
        pins = requirements_lock.read_pins(path)
        self.assertEqual(set(_CODEC_REQUIREMENTS), set(pins))
        for name, (floor, marker) in _CODEC_REQUIREMENTS.items():
            with self.subTest(codec=name):
                pin = pins[name]
                self.assertGreaterEqual(
                    Version(requirements_lock.exact_version(pin)),
                    Version(floor))
                self.assertEqual(Marker(marker), pin.marker)

    @without_brotli
    def test_plain_install_does_not_advertise_br(self):
        self.fetch()
        header = _EncodingHandler.accept_encoding[0]
        self.assertTrue(accepts(header, 'gzip'), header)
        self.assertFalse(accepts(header, 'br'), header)

    @requires_brotli
    @unittest.skipUnless(os.environ.get('SDK_TEST_BOTH_BROTLI_CODECS') == '1',
                         'requires the isolated dual-codec test environment')
    def test_sdk_preserves_decoder_and_negotiation_with_both_codecs(self):
        self._compare_codec_selection(self.url.removesuffix('/v1/context'))

    @requires_brotli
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

        compress = response.brotli.compress

        def br(payload):
            return 'br', compress(json.dumps(payload).encode('utf-8'))

        def negotiated(payload):
            # br only when the request offers it, else identity.
            def respond(handler):
                if accepts(handler.headers.get('Accept-Encoding'), 'br'):
                    return br(payload)
                return None, json.dumps(payload).encode('utf-8')
            return [(None, respond)]

        first, refreshed = _experiment_payload(1, [0, 1, 0]), \
            _experiment_payload(2, [0, 0, 1])
        acknowledgement = {'experiments': [{'name': 'ack'}]}
        mislabeled = (('br', json.dumps(first).encode('utf-8')),)
        modes = ('requests', 'sdk-first', 'requests-first')
        for mode in modes:
            prefix = f'/{mode}'
            _EncodingHandler.routes.update({
                f'{prefix}/context': [br(first), br(refreshed)],
                f'{prefix}/write/context': negotiated(acknowledgement),
                f'{prefix}/encoding-override': negotiated(acknowledgement),
                f'{prefix}/invalid-br/context': list(mislabeled),
                f'{prefix}/failed-br-refresh/context': [br(first)]
                + list(mislabeled),
            })
        probe = """
import importlib.util
import json
import os
import sys
import warnings
from unittest.mock import patch

mode, url, refreshed, *expected = sys.argv[1:]
refreshed = json.loads(refreshed)
base = f'{url}/{mode}'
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
https = url.startswith('https:')
payload = b'{"probe": "post"}'


def check_assignment(context, iteration, variant):
    # A served variant that is neither control nor the other payload's
    # variant, with its variable, proves the experiment resolved.
    assert context.get_data().experiments[0].iteration == iteration
    assert context.get_experiments() == ['compressed']
    assert context.peek_treatment('compressed') == variant
    assert context.peek_variable_value('refreshed', False) is (variant == 2)


with patch.object(selected, 'Decompressor',
                  wraps=selected.Decompressor) as decoder:
    if mode != 'requests':
        sdk = ABsmartly.create(endpoint=base, api_key='test',
                              application='website', environment='dev')
        config = ContextConfig()
        config.units = {'user_id': '123456789'}
        context = sdk.create_context(config)
        context.wait_until_ready_async().result(timeout=5)
        assert decoder.called, 'create did not use the Requests decoder'
        check_assignment(context, 1, 1)
        decoder.reset_mock()
        context.refresh_async().result(timeout=5)
        assert decoder.called, 'refresh did not use the Requests decoder'
        check_assignment(context, 2, 2)
        context.close()
        if https:
            from sdk.context_event_logger import EventType
            from test.test_local_server_integration import RecordingLogger

            def client_at(path, logger=None):
                return ABsmartly.create(endpoint=base + path, api_key='test',
                                        application='website',
                                        environment='dev',
                                        event_logger=logger)

            writer = client_at('/write')
            from sdk.default_context_data_deserializer import \\
                DefaultContextDataDeserializer
            data = json.dumps(refreshed).encode('utf-8')
            data = DefaultContextDataDeserializer().deserialize(
                data, 0, len(data))
            context = writer.create_context_with(config, data)
            context.track('tls-wire-probe', {'value': 42})
            context.publish_async().result(timeout=5)
            context.close()
            http_client = writer.client.http_client
            response = http_client.post(base + '/write/context', {}, {},
                                        payload)
            response.raise_for_status()
            assert response.json() == {'experiments': [{'name': 'ack'}]}
            http_client.get(base + '/encoding-override', {},
                            {'Accept-Encoding': 'identity'}).raise_for_status()
            for method in (http_client.put, http_client.post):
                response = method(base + '/write/context', {},
                                  {'Accept-Encoding': 'identity'}, payload)
                response.raise_for_status()
                assert 'Content-Encoding' not in response.headers

            failed = client_at('/invalid-br').create_context(config)
            failed.wait_until_ready_async().result(timeout=5)
            assert failed.is_failed()
            assert isinstance(failed.ready_error,
                              requests.exceptions.ContentDecodingError)
            failed.close()

            logger = RecordingLogger()
            retained = client_at('/failed-br-refresh', logger)\
                .create_context(config)
            retained.wait_until_ready_async().result(timeout=5)
            assert logger.ready_logged.wait(timeout=5)
            before = retained.get_data()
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
            check_assignment(retained, 1, 1)
            retained.close()
    else:
        response = requests.get(base + '/context', timeout=5)
        response.raise_for_status()
        assert response.json()['experiments'][0]['iteration'] == 1
        assert decoder.called, 'Requests did not use its selected decoder'
        if https:
            for method in ('PUT', 'POST'):
                response = requests.request(method, base + '/write/context',
                                            data=payload, timeout=5)
                response.raise_for_status()
                assert response.json() == {'experiments': [{'name': 'ack'}]}
            requests.get(base + '/encoding-override', timeout=5,
                         headers={'Accept-Encoding': 'identity'}).raise_for_status()
            for method in ('PUT', 'POST'):
                response = requests.request(method, base + '/write/context',
                                            timeout=5, data=payload,
                                            headers={'Accept-Encoding': 'identity'})
                response.raise_for_status()
                assert 'Content-Encoding' not in response.headers
assert urllib3.response.brotli is selected
if expected:
    assert sorted(codecs & sys.modules.keys()) == expected[1:]
print(selected.__name__, *sorted(codecs & sys.modules.keys()))
"""
        command = [sys.executable, '-c', probe]
        baseline_selection = subprocess.check_output(
            command + ['requests', url, json.dumps(refreshed)], text=True,
            timeout=15).split()
        for mode in modes[1:]:
            with self.subTest(import_order=mode):
                run = subprocess.run(
                    command + [mode, url, json.dumps(refreshed)]
                    + baseline_selection,
                    capture_output=True, text=True, timeout=15)
                self.assertEqual(0, run.returncode, run.stderr)
        seen = _EncodingHandler.requests
        baseline = seen['/requests/context'][0][1]
        self.assertTrue(accepts(baseline, 'br'), baseline)
        for mode in modes[1:]:
            self.assertEqual([baseline] * 2, [encoding for _, encoding, _
                                              in seen[f'/{mode}/context']])
        if not url.startswith('https:'):
            return
        overrides = [('PUT', 'identity'), ('POST', 'identity')]
        for mode in modes:
            writes = seen[f'/{mode}/write/context']
            sdk = mode != 'requests'
            negotiated = [('PUT', baseline), ('POST', baseline)]
            self.assertEqual(negotiated + overrides,
                             [(method, encoding)
                              for method, encoding, _ in writes])
            publish, *probes = writes if sdk else (None, *writes[1:])
            bodies = [body for _, _, body in (probes if sdk else writes)]
            self.assertEqual([b'{"probe": "post"}'] * len(bodies), bodies)
            self.assertEqual([('GET', 'identity')],
                             [(method, encoding) for method, encoding, _
                              in seen[f'/{mode}/encoding-override']])
            if sdk:
                goal, = json.loads(publish[2])['goals']
                self.assertEqual('tls-wire-probe', goal['name'])
                self.assertEqual({'value': 42}, goal['properties'])

    @requires_brotli
    def test_get_advertises_gzip_and_br(self):
        self.fetch()
        header = _EncodingHandler.accept_encoding[0]
        self.assertTrue(accepts(header, 'gzip'), header)
        self.assertTrue(accepts(header, 'br'), header)

    @requires_brotli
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
