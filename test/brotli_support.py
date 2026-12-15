"""Whether this test run has the opt-in Brotli codec (`absmartly[brotli]`).

Plain `pip install absmartly` has no codec, so Brotli tests skip by default
when none is importable. CI pins the expectation with SDK_TEST_BROTLI: `1`
fails the run if no codec is installed, `0` fails it if one is.
"""

import os
import unittest
from importlib.util import find_spec

INSTALLED = any(find_spec(name) is not None
                for name in ('brotli', 'brotlicffi'))
EXPECTED = os.environ.get('SDK_TEST_BROTLI')

if EXPECTED == '1' and not INSTALLED:
    raise RuntimeError('SDK_TEST_BROTLI=1 but no Brotli codec is installed')
if EXPECTED == '0' and INSTALLED:
    raise RuntimeError('SDK_TEST_BROTLI=0 but a Brotli codec is installed')

requires_brotli = unittest.skipUnless(
    INSTALLED, 'needs the absmartly[brotli] extra')
without_brotli = unittest.skipIf(
    INSTALLED, 'checks the plain install, without the brotli extra')
