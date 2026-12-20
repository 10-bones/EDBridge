"""Allow invoking ED-Bridge CLI via ``python -m edbridge``."""

from __future__ import annotations

from edbridge.interfaces.cli.main import cli

if __name__ == "__main__":
    cli()
