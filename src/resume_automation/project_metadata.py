"""Compatibility import for the relocated Template 2 project_metadata module."""

import sys

from .template2.evidence import project_metadata

sys.modules[__name__] = project_metadata
