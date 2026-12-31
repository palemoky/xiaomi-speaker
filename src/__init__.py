"""Xiaomi speaker notification service."""

import os
from importlib.metadata import PackageNotFoundError, version

# The version comes from the git tag. An installed package has it in its metadata
# (see [tool.hatch.version] in pyproject.toml). The Docker image copies the source
# without installing it, so the release build passes the tag in APP_VERSION.
try:
    __version__ = version("xiaomi-speaker")
except PackageNotFoundError:
    __version__ = os.environ.get("APP_VERSION") or "unknown"
