"""Command line interface for dm-oracle."""

from . import setup, mistakes, ci, browse  # noqa: F401, I001  Each import adds its commands, in the order of `--help`.
from .common import app

__all__ = ["app"]
