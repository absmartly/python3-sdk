import os
import subprocess
import sys
import unittest

from test import brotli_support

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Import test.brotli_support in a child process that sees the given codecs.
_PROBE = '''
import importlib.util, sys
real = importlib.util.find_spec
visible = set(sys.argv[1:])
def find_spec(name, *args):
    if name in ('brotli', 'brotlicffi'):
        return real('json') if name in visible else None
    return real(name, *args)
importlib.util.find_spec = find_spec
from test import brotli_support
print(brotli_support.INSTALLED)
'''


def _import_with(expected, *codecs):
    env = dict(os.environ)
    env.pop('SDK_TEST_BROTLI', None)
    if expected is not None:
        env['SDK_TEST_BROTLI'] = expected
    return subprocess.run([sys.executable, '-c', _PROBE, *codecs],
                          cwd=_ROOT, env=env, capture_output=True, text=True,
                          timeout=60)


class BrotliSupportTest(unittest.TestCase):

    def test_expected_codec_missing_is_an_error(self):
        run = _import_with('1')
        self.assertNotEqual(0, run.returncode)
        self.assertIn('SDK_TEST_BROTLI=1 but no Brotli codec', run.stderr)

    def test_unexpected_codec_is_an_error(self):
        for codec in ('brotli', 'brotlicffi'):
            with self.subTest(codec=codec):
                run = _import_with('0', codec)
                self.assertNotEqual(0, run.returncode)
                self.assertIn('SDK_TEST_BROTLI=0 but a Brotli codec',
                              run.stderr)

    def test_either_codec_counts_as_installed(self):
        for codecs, installed in ((('brotli',), 'True'),
                                  (('brotlicffi',), 'True'),
                                  ((), 'False')):
            with self.subTest(codecs=codecs):
                run = _import_with(None, *codecs)
                self.assertEqual(0, run.returncode, run.stderr)
                self.assertEqual(installed, run.stdout.strip())

    def test_brotli_tests_run_when_a_codec_is_expected(self):
        # CI's extra lanes set SDK_TEST_BROTLI=1; none of their Brotli tests
        # may skip.
        expected = os.environ.get('SDK_TEST_BROTLI')
        if expected is None:
            self.skipTest('SDK_TEST_BROTLI is not set')
        skips = getattr(brotli_support.requires_brotli(lambda: None),
                        '__unittest_skip__', False)
        self.assertEqual(expected != '1', skips)
        skips = getattr(brotli_support.without_brotli(lambda: None),
                        '__unittest_skip__', False)
        self.assertEqual(expected == '1', skips)


if __name__ == '__main__':
    unittest.main()
