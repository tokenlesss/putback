"""Starts the putback in this folder, and no other one that may be installed."""

import sys

if sys.version_info < (3, 9):  # noqa: UP036
    sys.exit(99)

import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from putback import _plugin

sys.exit(_plugin.run(sys.argv[1:]))
