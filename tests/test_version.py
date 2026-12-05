"""The package version has one source: vibedom.__version__."""

import tomllib
from pathlib import Path

from click.testing import CliRunner

import vibedom
from vibedom.cli import main

PYPROJECT = Path(__file__).resolve().parent.parent / 'pyproject.toml'


def test_pyproject_reads_version_from_package():
    project = tomllib.loads(PYPROJECT.read_text())
    assert 'version' not in project['project']
    assert 'version' in project['project']['dynamic']
    assert project['tool']['setuptools']['dynamic']['version'] == {'attr': 'vibedom.__version__'}


def test_cli_version_matches_package():
    """--version reports __version__, not possibly stale install metadata."""
    result = CliRunner().invoke(main, ['--version'])
    assert result.exit_code == 0
    assert result.output.strip().endswith(vibedom.__version__)
