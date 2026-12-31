"""Tests for the static file server that hands audio to the speaker."""

import urllib.error
import urllib.request
from http.server import HTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch

import pytest

from src.static_server import AudioFileHandler


@pytest.fixture
def served_dir(tmp_path: Path):
    """Serve a temporary directory and yield (base URL, directory)."""
    with patch("src.static_server.settings") as mock_settings:
        mock_settings.audio_cache_dir = tmp_path
        server = HTTPServer(("127.0.0.1", 0), AudioFileHandler)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", tmp_path
        finally:
            server.shutdown()
            server.server_close()


def _status(url: str) -> int:
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            return response.status
    except urllib.error.HTTPError as e:
        return e.code


class TestAudioFileHandler:
    """Tests for what the static server is willing to serve."""

    @pytest.mark.parametrize("name", ["speech.mp3", "speech.wav"])
    def test_serves_audio(self, served_dir, name: str):
        """Test that cached audio is served."""
        base_url, directory = served_dir
        (directory / name).write_bytes(b"audio")

        with urllib.request.urlopen(f"{base_url}/{name}", timeout=5) as response:
            assert response.read() == b"audio"

    @pytest.mark.parametrize("name", [".mi.token", ".mi.token.credentials", "speech.part"])
    def test_refuses_other_files(self, served_dir, name: str):
        """Test that files other than audio are not served, even if they exist."""
        base_url, directory = served_dir
        (directory / name).write_text("secret")

        assert _status(f"{base_url}/{name}") == 404

    def test_refuses_directory_listing(self, served_dir):
        """Test that the cache directory and its subdirectories cannot be listed."""
        base_url, directory = served_dir
        (directory / "speech.mp3").write_bytes(b"audio")
        (directory / "sub.mp3").mkdir()

        assert _status(f"{base_url}/") == 404
        assert _status(f"{base_url}/sub.mp3/") == 404

    def test_missing_audio_is_not_found(self, served_dir):
        """Test that a missing audio file answers 404."""
        base_url, _ = served_dir

        assert _status(f"{base_url}/missing.mp3") == 404
