"""`.env.example` must document every variable the app reads.

It is the only place a newcomer, or a deploy, learns what configuration
exists. A setting that gets added to `Settings` or read by
`load_model_config` and never written down here is invisible until something
fails in production, so this drift is worth a failing test rather than a
convention.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.config import Settings

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ENV_EXAMPLE = _REPO_ROOT / ".env.example"
_CONFIG_SOURCE = _REPO_ROOT / "app" / "config.py"


def _documented_vars() -> set[str]:
    """Names on the left of an `=`, whether or not the line is commented out.

    Optional settings are shown commented with their default, so a commented
    line still counts as documented.
    """
    return set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]*)=", _ENV_EXAMPLE.read_text(), re.MULTILINE))


def _settings_vars() -> set[str]:
    # pydantic-settings maps each field to its uppercased name.
    return {name.upper() for name in Settings.model_fields}


def _model_config_vars() -> set[str]:
    # load_model_config() reads env directly rather than through Settings, so
    # its variables have to be scraped from the source.
    return set(re.findall(r'env\.get\("([A-Z_]+)"\)', _CONFIG_SOURCE.read_text()))


def test_env_example_exists():
    assert _ENV_EXAMPLE.is_file()


@pytest.mark.parametrize(
    ("label", "collect"),
    [
        ("Settings field", _settings_vars),
        ("load_model_config lookup", _model_config_vars),
    ],
)
def test_every_read_variable_is_documented(label, collect):
    missing = sorted(collect() - _documented_vars())
    assert not missing, f"undocumented {label}(s) in .env.example: {missing}"


def test_no_documented_variable_is_dead():
    # The reverse drift: a variable left in .env.example after the code that
    # read it was deleted sends people chasing a setting that does nothing.
    known = _settings_vars() | _model_config_vars()
    orphans = sorted(_documented_vars() - known)
    assert not orphans, f".env.example documents variables nothing reads: {orphans}"


def test_no_real_secret_is_committed():
    # .env.example is checked in. Key-shaped values here would be a leak.
    for line in _ENV_EXAMPLE.read_text().splitlines():
        if line.lstrip().startswith("#") or "=" not in line:
            continue
        _, _, value = line.partition("=")
        assert not value.strip().startswith("sk-"), f"real-looking API key in .env.example: {line}"
