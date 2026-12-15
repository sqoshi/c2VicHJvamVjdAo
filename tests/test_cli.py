from typer.testing import CliRunner

from recon import __version__
from recon.cli import app


def test_version_prints_package_version() -> None:
    result = CliRunner().invoke(app, ["version"])

    assert result.exit_code == 0
    assert result.output.strip() == __version__
