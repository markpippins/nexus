"""Hermetic tests for the Mutagen audio handler.

Covers the tag tables and scoring helpers the Sonar refactor introduced
(python:S3776): tag reading, codec detection, bitrate/sample-rate scoring,
the metadata cleaning pass and the fingerprint. A real RIFF/WAVE fixture is
written with the stdlib `wave` module; tag lookups use a small fake object so
no encoder is needed.

Run from python/fs/fs-crawler:
    python3 -m pytest tests/test_audio_handler.py -q
"""

import math
import struct
import sys
import unittest
from unittest import mock
import wave
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP_DIR))

from handlers.audio import MutagenHandler  # noqa: E402


def _write_wav(path: Path, seconds: float = 0.5, rate: int = 44100, channels: int = 2) -> None:
    frames = int(rate * seconds)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(
            b"".join(struct.pack("<h", int(3000 * math.sin(i / 10))) for i in range(frames))
        )


class FakeAudio:
    """Minimal stand-in for a mutagen file: tags via __contains__/__getitem__."""

    def __init__(self, tags=None, info=None):
        self.tags = tags or {}
        self.info = info

    def __contains__(self, key):
        return key in self.tags

    def __getitem__(self, key):
        return self.tags[key]


class FakeInfo:
    def __init__(self, **kwargs):
        for key, value in kwargs.items():
            setattr(self, key, value)


class ExtractMetadataTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.handler = MutagenHandler()
        self.tmp = Path(__file__).resolve().parent / ".tmp-audio"
        self.tmp.mkdir(exist_ok=True)

    def tearDown(self):
        for leftover in self.tmp.glob("*"):
            leftover.unlink()
        self.tmp.rmdir()

    async def test_wave_file_reports_technical_fields(self):
        path = self.tmp / "tone.wav"
        _write_wav(path)

        metadata = await self.handler.extract_metadata(str(path))

        self.assertIsNotNone(metadata)
        self.assertEqual(metadata["sample_rate"], "44100")
        self.assertEqual(metadata["channels"], "2")
        self.assertEqual(metadata["bits_per_sample"], "16")
        # 0.5 s per channel is written as 22050 mono samples, i.e. 11025 stereo frames.
        self.assertEqual(metadata["duration"], "0.25")
        # 44100 Hz >= 320 kbps -> 100 bitrate points + 10 sample-rate points.
        self.assertEqual(metadata["quality_score"], "110")
        self.assertIn("audio_fingerprint", metadata)

    async def test_low_quality_wave_scores_lower(self):
        path = self.tmp / "lo.wav"
        _write_wav(path, rate=8000, channels=1)

        metadata = await self.handler.extract_metadata(str(path))

        self.assertEqual(metadata["sample_rate"], "8000")
        # No codec, bitrate >= 320 -> 100, 8000 Hz -> 5.
        self.assertEqual(metadata["quality_score"], "105")

    async def test_missing_file_returns_none(self):
        self.assertIsNone(await self.handler.extract_metadata(str(self.tmp / "absent.wav")))

    async def test_corrupt_file_returns_none_instead_of_raising(self):
        path = self.tmp / "broken.wav"
        path.write_bytes(b"not really audio")
        self.assertIsNone(await self.handler.extract_metadata(str(path)))

    async def test_non_audio_file_returns_none(self):
        path = self.tmp / "notes.txt"
        path.write_text("hello")
        self.assertIsNone(await self.handler.extract_metadata(str(path)))

    async def test_missing_mutagen_returns_none(self):
        with mock.patch.dict(sys.modules, {"mutagen": None}):
            self.assertIsNone(await self.handler.extract_metadata("song.mp3"))


class TagReadingTest(unittest.TestCase):
    def setUp(self):
        self.handler = MutagenHandler()

    def test_list_value_takes_first_entry(self):
        audio = FakeAudio({"TIT2": ["Song Title"]})
        self.assertEqual(self.handler._get_tag_value(audio, ["TIT2", "TITLE"]), "Song Title")

    def test_scalar_value_returned(self):
        audio = FakeAudio({"TITLE": "Song"})
        self.assertEqual(self.handler._get_tag_value(audio, ["TIT2", "TITLE"]), "Song")

    def test_missing_tags_return_none(self):
        self.assertIsNone(self.handler._get_tag_value(FakeAudio({}), ["TIT2"]))

    def test_common_tags_block(self):
        audio = FakeAudio(
            {
                "TIT2": ["Song"],
                "TPE1": ["Artist"],
                "TALB": ["Album"],
                "TPE2": ["Album Artist"],
                "TDRC": ["2019-05-01"],
                "TCON": ["Rock"],
                "TRCK": ["3/12"],
                "TPOS": ["1/2"],
            }
        )
        tags = self.handler._read_common_tags(audio)
        self.assertEqual(tags["title"], "Song")
        self.assertEqual(tags["artist"], "Artist")
        self.assertEqual(tags["album"], "Album")
        self.assertEqual(tags["albumartist"], "Album Artist")
        self.assertEqual(tags["year"], 2019)
        self.assertEqual(tags["genre"], "Rock")
        self.assertEqual(tags["track_number"], 3)
        self.assertEqual(tags["total_tracks"], 12)
        self.assertEqual(tags["disc_number"], 1)
        self.assertEqual(tags["total_discs"], 2)

    def test_empty_tag_block_is_all_none(self):
        tags = self.handler._read_common_tags(FakeAudio({}))
        self.assertTrue(all(value is None for value in tags.values()))

    def test_year_from_date(self):
        self.assertEqual(self.handler._get_year_from_date(FakeAudio({"DATE": ["1999"]})), 1999)
        self.assertIsNone(self.handler._get_year_from_date(FakeAudio({"DATE": ["no digits"]})))

    def test_track_number_variants(self):
        self.assertEqual(self.handler._get_track_number(FakeAudio({"TRCK": ["7/12"]})), 7)
        self.assertEqual(self.handler._get_track_number(FakeAudio({"TRCK": ["7"]})), 7)
        self.assertIsNone(self.handler._get_track_number(FakeAudio({"TRCK": ["not-a-number"]})))

    def test_total_tracks_variants(self):
        self.assertEqual(self.handler._get_total_tracks(FakeAudio({"TRCK": ["7/12"]})), 12)
        self.assertIsNone(self.handler._get_total_tracks(FakeAudio({"TRCK": ["7"]})))
        self.assertIsNone(self.handler._get_total_tracks(FakeAudio({"TRCK": ["7/x"]})))

    def test_disc_number_variants(self):
        self.assertEqual(self.handler._get_disc_number(FakeAudio({"TPOS": ["2/3"]})), 2)
        self.assertEqual(self.handler._get_disc_number(FakeAudio({"TPOS": ["2"]})), 2)
        self.assertIsNone(self.handler._get_disc_number(FakeAudio({"TPOS": ["x"]})))

    def test_total_discs_variants(self):
        self.assertEqual(self.handler._get_total_discs(FakeAudio({"TPOS": ["2/3"]})), 3)
        self.assertIsNone(self.handler._get_total_discs(FakeAudio({"TPOS": ["2"]})))
        self.assertIsNone(self.handler._get_total_discs(FakeAudio({"TPOS": ["2/x"]})))


class TechnicalInfoTest(unittest.TestCase):
    def setUp(self):
        self.handler = MutagenHandler()
        self.metadata = {}

    def test_no_info_block_leaves_metadata_untouched(self):
        self.handler._add_technical_info(self.metadata, FakeAudio({}), "x.mp3")
        self.assertEqual(self.metadata, {})

    def test_info_populates_fields(self):
        info = FakeInfo(length=12.5, bitrate=320000, sample_rate=44100, channels=2, bits_per_sample=16)
        self.handler._add_technical_info(self.metadata, FakeAudio({}, info=info), "x.ogg")

        self.assertEqual(self.metadata["duration"], 12.5)
        self.assertEqual(self.metadata["bitrate"], 320000)
        self.assertEqual(self.metadata["sample_rate"], 44100)
        self.assertEqual(self.metadata["codec"], "OGG")
        # OGG 550 + 320 kbps 100 + 44100 Hz 10
        self.assertEqual(self.metadata["quality_score"], 660)
        self.assertIn("audio_fingerprint", self.metadata)

    def test_info_without_duration_skips_fingerprint(self):
        info = FakeInfo(bitrate=128000, sample_rate=44100, channels=2)
        self.handler._add_technical_info(self.metadata, FakeAudio({}, info=info), "x.mp3")
        self.assertNotIn("audio_fingerprint", self.metadata)
        # MP3 500 + bitrate 100 + 44100 Hz 10
        self.assertEqual(self.metadata["quality_score"], 610)

    def test_codec_from_info_attribute(self):
        info = FakeInfo(codec="FLAC")
        self.assertEqual(self.handler._detect_codec(info, "whatever.bin"), "FLAC")

    def test_codec_from_extension(self):
        for name, codec in (
            ("a.mp3", "MP3"),
            ("a.flac", "FLAC"),
            ("a.ogg", "OGG"),
            ("a.m4a", "AAC"),
        ):
            self.assertEqual(self.handler._detect_codec(FakeInfo(), name), codec)

    def test_codec_unknown(self):
        self.assertIsNone(self.handler._detect_codec(FakeInfo(), "a.wav"))


class ScoringTest(unittest.TestCase):
    def setUp(self):
        self.handler = MutagenHandler()

    def test_lossless_bitrate_is_capped(self):
        self.assertEqual(self.handler._bitrate_score("FLAC", 1200000), 50)
        self.assertEqual(self.handler._bitrate_score("FLAC", 1000), 10)

    def test_lossy_bitrate_tiers(self):
        # BITRATE_SCORES holds kbps thresholds but mutagen reports bps, so every
        # real file lands on the first tier. That unit mismatch is pre-existing
        # and deliberately not changed by the refactor; these assertions pin the
        # behaviour as it is today.
        for bitrate in (320000, 256000, 192000, 128000, 64000):
            self.assertEqual(self.handler._bitrate_score("MP3", bitrate), 100)
        self.assertEqual(self.handler._bitrate_score("MP3", 300), 80)
        self.assertEqual(self.handler._bitrate_score("MP3", 100), 20)
        self.assertEqual(self.handler._bitrate_score("MP3", None), 0)

    def test_sample_rate_tiers(self):
        self.assertEqual(self.handler._sample_rate_score(96000), 30)
        self.assertEqual(self.handler._sample_rate_score(48000), 20)
        self.assertEqual(self.handler._sample_rate_score(44100), 10)
        self.assertEqual(self.handler._sample_rate_score(8000), 5)
        self.assertEqual(self.handler._sample_rate_score(None), 0)

    def test_quality_score_combines_parts(self):
        self.assertEqual(self.handler._calculate_quality_score("FLAC", 900000, 96000), 1000 + 50 + 30)
        self.assertEqual(self.handler._calculate_quality_score(None, None, None), 0)
        self.assertEqual(self.handler._calculate_quality_score("UNKNOWN", 128000, 44100), 200 + 100 + 10)


class CleaningTest(unittest.TestCase):
    def setUp(self):
        self.handler = MutagenHandler()

    def test_cleans_lists_dicts_and_empty_strings(self):
        cleaned = self.handler._clean_metadata(
            {
                "list_value": ["first", "second"],
                "scalar": 42,
                "empty_string": "",
                "none_value": None,
                "dict_value": {"a": 1},
                "empty_list": [],
            }
        )
        self.assertEqual(cleaned["list_value"], "first")
        self.assertEqual(cleaned["scalar"], "42")
        self.assertIsNone(cleaned["empty_string"])
        self.assertNotIn("none_value", cleaned)
        self.assertEqual(cleaned["dict_value"], {"a": 1})
        self.assertEqual(cleaned["empty_list"], [])


class FingerprintTest(unittest.TestCase):
    def setUp(self):
        self.handler = MutagenHandler()

    def test_normalize_removes_case_punctuation_and_stopwords(self):
        self.assertEqual(
            self.handler._normalize_for_comparison("The  Song, Part II!"),
            "song part ii",
        )

    def test_fingerprint_is_stable_and_ignores_case(self):
        one = self.handler._generate_audio_fingerprint(
            212.4, 320000, 44100, "The Song", "Artist", "Album"
        )
        two = self.handler._generate_audio_fingerprint(
            212.4, 320000, 44100, "the song", "artist", "album"
        )
        self.assertEqual(one, two)
        self.assertEqual(len(one), 32)

    def test_fingerprint_handles_missing_text(self):
        value = self.handler._generate_audio_fingerprint(10, 128000, 44100, "", "", "")
        self.assertEqual(len(value), 32)


class CanHandleTest(unittest.TestCase):
    def test_extensions(self):
        handler = MutagenHandler()
        for name in ("a.mp3", "a.FLAC", "a.ogg", "a.m4a", "a.wav", "a.opus"):
            self.assertTrue(handler.can_handle(name), name)
        self.assertFalse(handler.can_handle("a.jpg"))


if __name__ == "__main__":
    unittest.main()
