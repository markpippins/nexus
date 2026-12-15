"""Tests for the metadata processor helpers extracted in the S3776 refactor.

Covers base-field collection, category dispatch, the generic fill-in rule,
record model selection, searchable text, tags and path classification, plus
the public process_file path on a real temporary file.
"""

import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP_DIR))

from models.mongodb_models import (  # noqa: E402
    AudioMetadata,
    DocumentMetadata,
    FileMetadata,
    ImageMetadata,
    VideoMetadata,
)
from services.metadata_processor import MetadataProcessor  # noqa: E402


class FakeHandler:
    def __init__(self, result=None, error=None):
        self.result = result or {}
        self.error = error
        self.calls = []

    async def extract_metadata(self, file_path):
        self.calls.append(file_path)
        if self.error:
            raise self.error
        return dict(self.result)


class BaseMetadataTest(unittest.IsolatedAsyncioTestCase):
    async def test_collects_file_level_fields(self):
        processor = MetadataProcessor()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "song.MP3")
            path.write_bytes(b"0" * 2048)

            base = await processor._build_base_metadata(str(path))

        self.assertEqual(base["absolute_path"], str(path))
        self.assertEqual(base["filename"], "song.MP3")
        self.assertEqual(base["directory_path"], tmp)
        self.assertEqual(base["file_size"], 2048)
        self.assertEqual(base["file_extension"], "mp3")
        self.assertEqual(base["file_category"], "audio")
        self.assertEqual(base["metadata"], {})
        self.assertEqual(base["tags"], [])
        self.assertEqual(base["searchable_text"], "")
        self.assertIn(base["path_type"], {"album", "misc"})


class ExtractMetadataTest(unittest.IsolatedAsyncioTestCase):
    async def test_category_metadata_wins_over_generic(self):
        processor = MetadataProcessor()
        category = FakeHandler({"title": "Song", "artist": "A"})
        generic = FakeHandler({"title": "generic-title", "size_hint": 1})
        processor.handlers = {"audio": category, "generic": generic}

        result = await processor._extract_metadata("/x.mp3", "audio")

        self.assertEqual(result["title"], "Song")
        self.assertEqual(result["artist"], "A")
        self.assertEqual(result["size_hint"], 1)
        self.assertEqual(category.calls, ["/x.mp3"])
        self.assertEqual(generic.calls, ["/x.mp3"])

    async def test_category_handler_failure_falls_back_to_generic(self):
        processor = MetadataProcessor()
        processor.handlers = {
            "audio": FakeHandler(error=RuntimeError("mutagen exploded")),
            "generic": FakeHandler({"title": "fallback"}),
        }

        result = await processor._extract_metadata("/x.mp3", "audio")

        self.assertEqual(result, {"title": "fallback"})

    async def test_unknown_category_skips_the_category_handler(self):
        processor = MetadataProcessor()
        processor.handlers = {"generic": FakeHandler({"a": 1})}

        self.assertEqual(await processor._extract_metadata("/x.bin", "other"), {"a": 1})

    async def test_generic_handler_failure_is_tolerated(self):
        processor = MetadataProcessor()
        processor.handlers = {
            "audio": FakeHandler({"title": "Song"}),
            "generic": FakeHandler(error=RuntimeError("generic exploded")),
        }

        self.assertEqual(
            await processor._extract_metadata("/x.mp3", "audio"), {"title": "Song"}
        )


class RecordSelectionTest(unittest.TestCase):
    def test_each_category_gets_its_model(self):
        processor = MetadataProcessor()
        base = dict(
            absolute_path="/x",
            filename="x",
            directory_path="/",
            file_size=1,
            file_extension="mp3",
            mime_type="audio/mpeg",
            file_category="audio",
            file_modified=datetime(2024, 1, 1),
            file_created=None,
            content_hash="",
            path_type="misc",
            metadata={},
            tags=[],
            searchable_text="x",
        )
        expected = {
            "audio": AudioMetadata,
            "video": VideoMetadata,
            "image": ImageMetadata,
            "document": DocumentMetadata,
            "other": FileMetadata,
        }
        for category, model in expected.items():
            record = processor._create_metadata_record(category, dict(base))
            self.assertIsInstance(record, model)


class TagsAndTextTest(unittest.TestCase):
    def _base(self, category="audio", extension="mp3"):
        return {
            "filename": "My Song.mp3",
            "file_category": category,
            "file_extension": extension,
        }

    def test_tags_include_category_and_extension(self):
        processor = MetadataProcessor()
        tags = processor._generate_tags(self._base(), {})
        self.assertIn("audio", tags)
        self.assertIn("mp3", tags)

    def test_genre_and_year_tags(self):
        processor = MetadataProcessor()
        tags = processor._generate_tags(
            self._base(), {"genre": "Jazz", "date": "1999-05-01"}
        )
        self.assertIn("genre:jazz", tags)
        self.assertIn("year:1999", tags)

    def test_malformed_year_adds_no_tag(self):
        processor = MetadataProcessor()
        tags = processor._generate_tags(self._base(), {"date": "not-a-year"})
        self.assertFalse([tag for tag in tags if tag.startswith("year:")])

    def test_searchable_text_is_lowercase_filename_and_fields(self):
        processor = MetadataProcessor()
        text = processor._generate_searchable_text(
            self._base(), {"title": "Hello", "artist": "World"}
        )
        self.assertEqual(text, "my song hello world")

    def test_empty_metadata_fields_are_skipped(self):
        processor = MetadataProcessor()
        text = processor._generate_searchable_text(self._base(), {"title": ""})
        self.assertEqual(text, "my song")


class PathTypeTest(unittest.TestCase):
    def test_album_indicator(self):
        processor = MetadataProcessor()
        self.assertEqual(processor._classify_path_type("/media/Studio/x.mp3"), "album")

    def test_compilation_indicator(self):
        processor = MetadataProcessor()
        self.assertEqual(
            processor._classify_path_type("/media/Greatest Hits/x.mp3"), "compilation"
        )

    def test_single_indicator(self):
        processor = MetadataProcessor()
        self.assertEqual(processor._classify_path_type("/media/single/x.mp3"), "single")

    def test_soundtrack_indicator(self):
        processor = MetadataProcessor()
        self.assertEqual(processor._classify_path_type("/media/OST/x.mp3"), "soundtrack")

    def test_deep_tree_defaults_to_album(self):
        processor = MetadataProcessor()
        self.assertEqual(
            processor._classify_path_type("/media/music/Artist/Album/x.mp3"), "album"
        )

    def test_deep_tree_in_misc_directory_is_misc(self):
        processor = MetadataProcessor()
        self.assertEqual(
            processor._classify_path_type("/media/music/Artist/temp/x.mp3"), "misc"
        )

    def test_shallow_unknown_tree_is_misc(self):
        processor = MetadataProcessor()
        self.assertEqual(processor._classify_path_type("/x.mp3"), "misc")

    def test_priorities(self):
        processor = MetadataProcessor()
        self.assertGreater(
            processor.get_path_type_priority("album"),
            processor.get_path_type_priority("misc"),
        )
        self.assertEqual(processor.get_path_type_priority("unknown"), 50)


class ProcessFileTest(unittest.IsolatedAsyncioTestCase):
    async def test_text_file_produces_a_document_record(self):
        processor = MetadataProcessor()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "notes.txt")
            path.write_text("hello")

            record = await processor.process_file(str(path))

        self.assertIsInstance(record, DocumentMetadata)
        self.assertEqual(record.file_extension, "txt")
        self.assertIn("document", record.tags)
        self.assertIn("notes", record.searchable_text)

    async def test_category_handler_failure_still_yields_a_record(self):
        processor = MetadataProcessor()
        processor.handlers["image"] = FakeHandler(error=RuntimeError("PIL exploded"))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "picture.png")
            path.write_bytes(b"\x89PNG\r\n\x1a\n")

            record = await processor.process_file(str(path))

        self.assertIsInstance(record, ImageMetadata)

    async def test_missing_file_returns_none(self):
        processor = MetadataProcessor()
        self.assertIsNone(await processor.process_file("/definitely/not/here.mp3"))


if __name__ == "__main__":
    unittest.main()
