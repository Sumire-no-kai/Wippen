"""Use fixed offline catalog data when exercising real CLI wiring."""

from unittest.mock import patch

from wippen import cli


def cli_main(*args, **kwargs):
    with patch("wippen.cli.configure_model_catalog", return_value=None):
        return cli.main(*args, **kwargs)
