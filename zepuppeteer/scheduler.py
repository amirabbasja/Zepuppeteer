"""Compatibility import for the scheduler now named session_scheduler."""

import sys

from . import session_scheduler

sys.modules[__name__] = session_scheduler
