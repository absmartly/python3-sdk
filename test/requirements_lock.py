"""Reads the pins in requirements.txt for the unit tests and the CI checks.

Run as ``python -m test.requirements_lock select|check-installed ...`` from CI;
the unit tests import the same functions.
"""

import argparse
import importlib.metadata
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

CODECS = ('brotli', 'brotlicffi')


def read_pins(path):
    """{canonical name: Requirement} for each requirement line in the lock."""
    pins = {}
    for raw in Path(path).read_text(encoding='utf-8').splitlines():
        line = raw.split('#', 1)[0].strip()
        if not line:
            continue
        requirement = Requirement(line)
        name = canonicalize_name(requirement.name)
        if name in pins:
            raise ValueError(f'Duplicate pin: {raw}')
        pins[name] = requirement
    return pins


def exact_version(requirement):
    specifiers = list(requirement.specifier)
    if len(specifiers) != 1 or specifiers[0].operator != '==':
        raise ValueError(f'Expected an exact pin: {requirement}')
    return specifiers[0].version


def selected_codec(path, environment):
    """The one codec pin whose marker matches the marker environment."""
    pins = read_pins(path)
    selected = [pins[name] for name in CODECS
                if name in pins and pins[name].marker.evaluate(environment)]
    if len(selected) != 1:
        raise ValueError(f'Expected one codec for {environment}: {selected}')
    return selected[0]


def _select(args):
    environment = {
        'platform_python_implementation': args.implementation,
        'implementation_name': args.implementation.lower(),
        'sys_platform': args.sys_platform,
        'platform_machine': args.machine,
        'python_version': args.python_version,
        'python_full_version': args.python_version + '.0',
    }
    codec = selected_codec(args.lock, environment)
    if args.expect and codec.name != args.expect:
        raise SystemExit(f'{args.lock} selects {codec.name}, not {args.expect}')
    print(f'{codec.name}=={exact_version(codec)}')


def _check_installed(args):
    pins = read_pins(args.lock)
    for name in args.names:
        expected = exact_version(pins[canonicalize_name(name)])
        installed = importlib.metadata.version(name)
        if installed != expected:
            raise SystemExit(f'{name} {installed} is installed, the lock pins '
                             f'{expected}')


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -m test.requirements_lock')
    commands = parser.add_subparsers(required=True)
    select = commands.add_parser('select')
    select.add_argument('lock')
    select.add_argument('--implementation', required=True)
    select.add_argument('--sys-platform', required=True)
    select.add_argument('--machine', required=True)
    select.add_argument('--python-version', required=True)
    select.add_argument('--expect')
    select.set_defaults(run=_select)
    installed = commands.add_parser('check-installed')
    installed.add_argument('lock')
    installed.add_argument('names', nargs='+')
    installed.set_defaults(run=_check_installed)
    args = parser.parse_args(argv)
    args.run(args)


if __name__ == '__main__':
    main()
