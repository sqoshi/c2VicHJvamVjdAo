import typer

from recon import __version__

app = typer.Typer(help="Reconcile loan positions between the Core Loan System and the General Ledger.")


@app.callback()
def main() -> None:
    pass


@app.command()
def version() -> None:
    """Print the tool version."""
    typer.echo(__version__)
