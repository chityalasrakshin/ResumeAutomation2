"""Compatibility import for the relocated Template 2 skill_lists module."""

import sys

from .template2.evidence import skill_lists

sys.modules[__name__] = skill_lists
