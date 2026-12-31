"""Tests for the TTS service: Edge TTS synthesis and the audio cache."""

import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest


class TestTTSCacheSize:
    """Tests for cache size calculation and limit enforcement."""

    @pytest.fixture
    def temp_cache_dir(self, tmp_path: Path) -> Path:
        """Create a temporary cache directory."""
        cache_dir = tmp_path / "audio_cache"
        cache_dir.mkdir()
        return cache_dir

    @pytest.fixture
    def tts_service(self, temp_cache_dir: Path):
        """Create a TTSService with mocked settings."""
        with patch("src.services.tts.settings") as mock_settings:
            mock_settings.tts_voice = "zh-CN-XiaoxiaoNeural"
            mock_settings.tts_rate = "+0%"
            mock_settings.tts_volume = "+0%"
            mock_settings.tts_timeout = 15.0
            mock_settings.audio_cache_dir = temp_cache_dir
            mock_settings.audio_cache_max_size_mb = 1  # 1 MB limit
            mock_settings.ensure_audio_cache_dir = lambda: None

            from src.services.tts import TTSService

            service = TTSService()
            return service

    def _create_cache_file(
        self, cache_dir: Path, name: str, size_kb: int, age_seconds: int = 0
    ) -> Path:
        """Create a dummy cache file with specified size and age."""
        file_path = cache_dir / name
        # Create file with specified size (1 KB = 1024 bytes)
        file_path.write_bytes(b"0" * (size_kb * 1024))
        # Set modification time
        if age_seconds > 0:
            mtime = time.time() - age_seconds
            import os

            os.utime(file_path, (mtime, mtime))
        return file_path

    def test_get_cache_size_empty(self, tts_service, temp_cache_dir: Path):
        """Test cache size is 0 for empty directory."""
        assert tts_service._get_cache_size() == 0

    def test_get_cache_size_with_files(self, tts_service, temp_cache_dir: Path):
        """Test cache size calculation with multiple files."""
        self._create_cache_file(temp_cache_dir, "file1.mp3", 100)
        self._create_cache_file(temp_cache_dir, "file2.mp3", 200)

        # 100 KB + 200 KB = 300 KB = 307200 bytes
        assert tts_service._get_cache_size() == 300 * 1024

    def test_get_cache_size_ignores_non_audio(self, tts_service, temp_cache_dir: Path):
        """Test that files other than audio are ignored."""
        self._create_cache_file(temp_cache_dir, "file1.mp3", 100)
        self._create_cache_file(temp_cache_dir, "file2.txt", 200)
        self._create_cache_file(temp_cache_dir, "file3.part", 200)

        # Only count audio files
        assert tts_service._get_cache_size() == 100 * 1024

    def test_cache_includes_wav_left_by_piper(self, tts_service, temp_cache_dir: Path):
        """Test that WAV files from the Piper versions are counted and evicted."""
        self._create_cache_file(temp_cache_dir, "old.wav", 800, age_seconds=10)
        self._create_cache_file(temp_cache_dir, "new.mp3", 500)

        assert tts_service._get_cache_size() == 1300 * 1024
        assert tts_service._enforce_cache_limit() == 1
        assert not (temp_cache_dir / "old.wav").exists()
        assert (temp_cache_dir / "new.mp3").exists()

    def test_enforce_cache_limit_within_limit(self, tts_service, temp_cache_dir: Path):
        """Test no eviction when within limit."""
        # 1 MB limit, create 500 KB of files
        self._create_cache_file(temp_cache_dir, "file1.mp3", 500)

        deleted = tts_service._enforce_cache_limit()

        assert deleted == 0
        assert (temp_cache_dir / "file1.mp3").exists()

    def test_enforce_cache_limit_deletes_oldest(self, tts_service, temp_cache_dir: Path):
        """Test LRU eviction deletes oldest files first."""
        # 1 MB limit = 1024 KB, create 1500 KB of files
        # oldest file (created 10 seconds ago)
        self._create_cache_file(temp_cache_dir, "oldest.mp3", 500, age_seconds=10)
        # middle file (created 5 seconds ago)
        self._create_cache_file(temp_cache_dir, "middle.mp3", 500, age_seconds=5)
        # newest file (created just now)
        self._create_cache_file(temp_cache_dir, "newest.mp3", 500, age_seconds=0)

        deleted = tts_service._enforce_cache_limit()

        # Should delete oldest file to get under 1 MB
        assert deleted == 1
        assert not (temp_cache_dir / "oldest.mp3").exists()
        assert (temp_cache_dir / "middle.mp3").exists()
        assert (temp_cache_dir / "newest.mp3").exists()

    def test_enforce_cache_limit_deletes_multiple(self, tts_service, temp_cache_dir: Path):
        """Test eviction deletes multiple files if needed."""
        # 1 MB limit = 1024 KB, create 2000 KB of files
        self._create_cache_file(temp_cache_dir, "a.mp3", 500, age_seconds=30)
        self._create_cache_file(temp_cache_dir, "b.mp3", 500, age_seconds=20)
        self._create_cache_file(temp_cache_dir, "c.mp3", 500, age_seconds=10)
        self._create_cache_file(temp_cache_dir, "d.mp3", 500, age_seconds=0)

        deleted = tts_service._enforce_cache_limit()

        # Should delete 2 oldest files (a and b) to get under 1 MB
        assert deleted == 2
        assert not (temp_cache_dir / "a.mp3").exists()
        assert not (temp_cache_dir / "b.mp3").exists()
        assert (temp_cache_dir / "c.mp3").exists()
        assert (temp_cache_dir / "d.mp3").exists()


class TestTTSCacheLimitZero:
    """Tests for unlimited cache (max_size = 0)."""

    @pytest.fixture
    def tts_service_unlimited(self, tmp_path: Path):
        """Create a TTSService with unlimited cache."""
        cache_dir = tmp_path / "audio_cache"
        cache_dir.mkdir()

        with patch("src.services.tts.settings") as mock_settings:
            mock_settings.tts_voice = "zh-CN-XiaoxiaoNeural"
            mock_settings.tts_rate = "+0%"
            mock_settings.tts_volume = "+0%"
            mock_settings.tts_timeout = 15.0
            mock_settings.audio_cache_dir = cache_dir
            mock_settings.audio_cache_max_size_mb = 0  # Unlimited
            mock_settings.ensure_audio_cache_dir = lambda: None

            from src.services.tts import TTSService

            service = TTSService()
            service._cache_dir_for_test = cache_dir
            return service

    def test_cache_limit_zero_means_unlimited(self, tts_service_unlimited, tmp_path: Path):
        """Test that 0 means no eviction happens."""
        cache_dir = tts_service_unlimited._cache_dir_for_test

        # Create large files (10 MB each)
        for i in range(5):
            file_path = cache_dir / f"large{i}.mp3"
            file_path.write_bytes(b"0" * (10 * 1024 * 1024))

        deleted = tts_service_unlimited._enforce_cache_limit()

        # No files should be deleted
        assert deleted == 0
        assert len(list(cache_dir.glob("*.mp3"))) == 5


class TestGenerateSpeech:
    """Tests for speech synthesis through Edge TTS."""

    @pytest.fixture
    def tts_service(self, tmp_path: Path):
        """Create a TTSService that caches in a temporary directory."""
        with patch("src.services.tts.settings") as mock_settings:
            mock_settings.tts_voice = "zh-CN-XiaoxiaoNeural"
            mock_settings.tts_rate = "+10%"
            mock_settings.tts_volume = "+0%"
            mock_settings.tts_timeout = 15.0
            mock_settings.audio_cache_dir = tmp_path
            mock_settings.audio_cache_max_size_mb = 1
            mock_settings.ensure_audio_cache_dir = lambda: None

            from src.services.tts import TTSService

            return TTSService()

    @staticmethod
    def _communicate(save):
        """Patch edge_tts.Communicate so that its save() runs the given coroutine function."""
        communicate = patch("src.services.tts.edge_tts.Communicate")
        mock_class = communicate.start()
        mock_class.return_value.save = AsyncMock(side_effect=save)
        return communicate, mock_class

    async def test_generates_mp3_with_configured_voice(self, tts_service, tmp_path: Path):
        """Test that the audio is saved as MP3 with the configured voice settings."""

        async def save(path: str) -> None:
            Path(path).write_bytes(b"audio")

        patcher, mock_class = self._communicate(save)
        try:
            audio_file = await tts_service.generate_speech("构建失败：仓库 user/repo")
        finally:
            patcher.stop()

        mock_class.assert_called_once_with(
            "构建失败：仓库 user/repo", "zh-CN-XiaoxiaoNeural", rate="+10%", volume="+0%"
        )
        assert audio_file.parent == tmp_path
        assert audio_file.suffix == ".mp3"
        assert audio_file.read_bytes() == b"audio"
        assert list(tmp_path.glob("*.part")) == []

    async def test_uses_cached_audio(self, tts_service):
        """Test that the same text is synthesized only once."""

        async def save(path: str) -> None:
            Path(path).write_bytes(b"audio")

        patcher, mock_class = self._communicate(save)
        try:
            first = await tts_service.generate_speech("你好")
            second = await tts_service.generate_speech("你好")
            await tts_service.generate_speech("你好", use_cache=False)
        finally:
            patcher.stop()

        assert first == second
        assert mock_class.call_count == 2

    async def test_voice_settings_are_part_of_cache_key(self, tts_service):
        """Test that changing the voice does not reuse audio of the previous voice."""
        before = tts_service._get_cache_filename("你好")
        tts_service.voice = "zh-CN-YunxiNeural"

        assert tts_service._get_cache_filename("你好") != before

    async def test_failed_download_leaves_nothing_behind(self, tts_service, tmp_path: Path):
        """Test that a download that fails midway is neither cached nor left on disk."""

        async def save(path: str) -> None:
            Path(path).write_bytes(b"half")
            raise ConnectionError("connection lost")

        patcher, _ = self._communicate(save)
        try:
            with pytest.raises(ConnectionError):
                await tts_service.generate_speech("你好")
        finally:
            patcher.stop()

        assert list(tmp_path.iterdir()) == []

    async def test_empty_audio_is_an_error(self, tts_service, tmp_path: Path):
        """Test that an empty audio file is reported instead of cached."""

        async def save(path: str) -> None:
            Path(path).write_bytes(b"")

        patcher, _ = self._communicate(save)
        try:
            with pytest.raises(RuntimeError):
                await tts_service.generate_speech("你好")
        finally:
            patcher.stop()

        assert list(tmp_path.iterdir()) == []

    async def test_times_out(self, tts_service, tmp_path: Path):
        """Test that synthesis slower than the timeout fails instead of blocking the queue."""
        import asyncio

        async def save(path: str) -> None:
            await asyncio.sleep(10)

        tts_service.timeout = 0.01
        patcher, _ = self._communicate(save)
        try:
            with pytest.raises(TimeoutError):
                await tts_service.generate_speech("你好")
        finally:
            patcher.stop()

        assert list(tmp_path.iterdir()) == []
