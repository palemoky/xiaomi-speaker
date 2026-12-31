"""Tests for the version the service reports."""

import importlib
import importlib.metadata
from importlib.metadata import PackageNotFoundError
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import src
from src.server import app


@pytest.fixture
def reload_src():
    """Re-import ``src`` on demand, and restore it afterwards."""
    yield lambda: importlib.reload(src)
    importlib.reload(src)


class TestVersion:
    """The version comes from the git tag, never from a hardcoded string."""

    def test_installed_package_reports_its_metadata_version(self):
        assert src.__version__ == importlib.metadata.version("xiaomi-speaker")
        assert src.__version__[0].isdigit()

    def test_api_reports_the_package_version(self):
        client = TestClient(app)

        assert client.get("/").json()["version"] == src.__version__
        assert app.version == src.__version__

    def test_uninstalled_source_uses_app_version(self, reload_src, monkeypatch):
        """The Docker image runs the source without installing it."""
        monkeypatch.setenv("APP_VERSION", "1.2.3")

        with patch("importlib.metadata.version", side_effect=PackageNotFoundError):
            assert reload_src().__version__ == "1.2.3"

    @pytest.mark.parametrize("value", [None, ""])
    def test_uninstalled_source_without_app_version_is_unknown(
        self, reload_src, monkeypatch, value
    ):
        if value is None:
            monkeypatch.delenv("APP_VERSION", raising=False)
        else:
            monkeypatch.setenv("APP_VERSION", value)

        with patch("importlib.metadata.version", side_effect=PackageNotFoundError):
            assert reload_src().__version__ == "unknown"
