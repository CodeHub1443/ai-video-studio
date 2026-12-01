"""Shared pytest configuration for the domain tests: a reproducible hypothesis profile.

hypothesis keeps small caches (constants, unicode data) in a storage directory even when the example
database is off. The directory is moved to a temporary location that is removed at exit, so a test run leaves
nothing in the working tree.
"""

from __future__ import annotations

import atexit
import tempfile

from hypothesis import HealthCheck, settings
from hypothesis.configuration import set_hypothesis_home_dir

_storage = tempfile.TemporaryDirectory(prefix="studio-hypothesis-")
atexit.register(_storage.cleanup)
set_hypothesis_home_dir(_storage.name)

# too_slow only (T-24): it times input generation against the wall clock, so a loaded machine fails at random.
settings.register_profile(
    "domain",
    database=None,
    derandomize=True,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
settings.load_profile("domain")
