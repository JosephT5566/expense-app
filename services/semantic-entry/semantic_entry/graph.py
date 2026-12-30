"""Compatibility alias sharing entry globals, including the record_result hook."""

import sys

from .flows import entry
from .flows.entry import *  # noqa: F403

sys.modules[__name__] = entry
