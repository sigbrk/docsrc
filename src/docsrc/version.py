"""Installed build identification, with no registry, subprocess, or network access."""
from __future__ import annotations

import argparse
from dardatech_platform.version import version_text as installed_version


def version_text() -> str:
    return installed_version("docsrc")


class PrintVersion(argparse.Action):
    """Emit a single machine-readable line regardless of terminal width."""

    def __init__(self, option_strings, dest, **kwargs):
        super().__init__(option_strings, dest, nargs=0, **kwargs)

    def __call__(self, parser, namespace, values, option_string=None):
        print(version_text())
        parser.exit()
