"""Declared dependencies: the plain install, the brotli extra and the locks.

These checks read requirement metadata with `packaging`
(requirements-test.txt). Without it they skip, so the rest of the suite runs
with only the SDK installed; CI sets SDK_TEST_BROTLI, which makes a missing
`packaging` an error instead.
"""

import importlib
import importlib.metadata
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from importlib.util import find_spec
from io import StringIO

try:
    from packaging.markers import Marker
    from packaging.requirements import Requirement
    from packaging.version import Version
except ImportError:
    if os.environ.get('SDK_TEST_BROTLI') is not None:
        raise
    raise unittest.SkipTest('needs packaging (requirements-test.txt)')

from test import requirements_lock
from test.brotli_support import requires_brotli

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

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


def _required_codec(environment=None):
    """The codec whose `_CODEC_REQUIREMENTS` marker matches `environment`
    (this interpreter by default)."""
    selected = [name for name, (_, marker) in _CODEC_REQUIREMENTS.items()
                if Marker(marker).evaluate(environment)]
    assert len(selected) == 1, selected
    return selected[0]


# The codec the extra selects here; urllib3 also decodes with the other
# codec installed on its own, where these floor checks do not apply.
requires_extra_codec = unittest.skipUnless(
    find_spec(_required_codec()) is not None,
    'needs the codec that absmartly[brotli] selects on this interpreter')


class DeclaredDependenciesTest(unittest.TestCase):

    @requires_brotli
    @requires_extra_codec
    def test_brotli_codec_is_installed_with_the_extra(self):
        importlib.import_module(_required_codec())

    @requires_brotli
    @requires_extra_codec
    def test_brotli_codec_meets_the_declared_floor(self):
        # urllib3 may independently prefer a separately installed codec.
        name = _required_codec()
        version = importlib.metadata.version(name)
        floor, _ = _CODEC_REQUIREMENTS[name]
        self.assertGreaterEqual(Version(version), Version(floor))

    def test_codec_selected_for_each_target(self):
        for implementation, sys_platform, machine, codec in (
                ('CPython', 'linux', 'x86_64', 'brotli'),
                ('CPython', 'darwin', 'arm64', 'brotli'),
                ('PyPy', 'darwin', 'x86_64', 'brotli'),
                ('PyPy', 'darwin', 'arm64', 'brotlicffi'),
                ('PyPy', 'linux', 'x86_64', 'brotlicffi'),
                ('GraalVM', 'linux', 'x86_64', 'brotlicffi')):
            with self.subTest(implementation=implementation,
                              sys_platform=sys_platform, machine=machine):
                self.assertEqual(codec, _required_codec({
                    'platform_python_implementation': implementation,
                    'sys_platform': sys_platform,
                    'platform_machine': machine}))

    def _installed_requirements(self):
        # Read from the installed distribution, not an egg-info left in the
        # source tree.
        dists = [d for d in importlib.metadata.distributions()
                 if (d.metadata['Name'] or '').lower() == 'absmartly'
                 and os.path.abspath(str(d.locate_file(''))) != _ROOT]
        if not dists:
            self.skipTest('ABSmartly is not installed outside the source')
        return [Requirement(r) for r in dists[0].requires or []]

    def test_plain_install_has_the_released_dependencies(self):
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
        path = os.path.join(_ROOT, 'requirements.txt')
        pins = requirements_lock.read_pins(path)
        self.assertFalse(set(_CODEC_REQUIREMENTS) & set(pins))

    def test_brotli_lock_pins_patched_codecs(self):
        path = os.path.join(_ROOT, 'requirements-brotli.txt')
        pins = requirements_lock.read_pins(path)
        self.assertEqual(set(_CODEC_REQUIREMENTS), set(pins))
        for name, (floor, marker) in _CODEC_REQUIREMENTS.items():
            with self.subTest(codec=name):
                pin = pins[name]
                self.assertGreaterEqual(
                    Version(requirements_lock.exact_version(pin)),
                    Version(floor))
                self.assertEqual(Marker(marker), pin.marker)


def _lock(test, text):
    fd, path = tempfile.mkstemp(suffix='.txt')
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        f.write(text)
    test.addCleanup(os.remove, path)
    return path


class RequirementsLockTest(unittest.TestCase):

    def test_duplicate_pin_is_rejected(self):
        path = _lock(self, 'brotli==1.2.1\nBrotli==1.2.1  # again\n')
        with self.assertRaises(ValueError):
            requirements_lock.read_pins(path)

    def test_range_is_not_an_exact_pin(self):
        for spec in ('brotli>=1.2.1', 'brotli~=1.2.1', 'brotli==1.2.1,<2',
                     'brotli'):
            with self.subTest(spec=spec):
                with self.assertRaises(ValueError):
                    requirements_lock.exact_version(Requirement(spec))

    def test_exact_pin_version(self):
        self.assertEqual('1.2.1', requirements_lock.exact_version(
            Requirement('brotli==1.2.1 ; python_version >= "3"')))

    def test_overlapping_codec_markers_are_rejected(self):
        path = _lock(self, 'brotli==1.2.1 ; python_version >= "3"\n'
                           'brotlicffi==1.2.1.0 ; python_version >= "3"\n')
        with self.assertRaises(ValueError):
            requirements_lock.selected_codec(path, {'python_version': '3.11'})

    def test_check_installed_rejects_another_version(self):
        installed = importlib.metadata.version('packaging')
        requirements_lock.main(['check-installed',
                                _lock(self, f'packaging=={installed}\n'),
                                'packaging'])
        path = _lock(self, f'packaging=={installed}.post999\n')
        with self.assertRaises(SystemExit):
            requirements_lock.main(['check-installed', path, 'packaging'])

    def test_select_checks_the_expected_codec(self):
        lock = os.path.join(_ROOT, 'requirements-brotli.txt')
        target = ['select', lock, '--implementation', 'PyPy',
                  '--sys-platform', 'linux', '--machine', 'x86_64',
                  '--python-version', '3.11']
        with redirect_stdout(StringIO()) as out:
            requirements_lock.main(target + ['--expect', 'brotlicffi'])
        self.assertEqual('brotlicffi==1.2.1.0', out.getvalue().strip())
        with self.assertRaises(SystemExit):
            requirements_lock.main(target + ['--expect', 'brotli'])

    def test_select_follows_the_machine(self):
        lock = os.path.join(_ROOT, 'requirements-brotli.txt')
        for machine, codec in (('x86_64', 'brotli==1.2.1'),
                               ('arm64', 'brotlicffi==1.2.1.0')):
            with self.subTest(machine=machine):
                with redirect_stdout(StringIO()) as out:
                    requirements_lock.main([
                        'select', lock, '--implementation', 'PyPy',
                        '--sys-platform', 'darwin', '--machine', machine,
                        '--python-version', '3.11'])
                self.assertEqual(codec, out.getvalue().strip())

    def test_no_matching_codec_is_rejected(self):
        path = _lock(self, 'brotli==1.2.1 ; python_version < "3"\n')
        with self.assertRaises(ValueError):
            requirements_lock.selected_codec(path, {'python_version': '3.11'})


if __name__ == '__main__':
    unittest.main()
