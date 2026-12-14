"""Hermetic tests for the EXIF image handler.

Covers the tag tables the Sonar refactor introduced (python:S3776) and the
GPS/datetime/flash helpers, with no database and no network. Fixture images
are written with Pillow into a temporary directory.

Run from python/fs/fs-crawler:
    python3 -m pytest tests/test_image_handler.py -q
"""

import sys
import unittest
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP_DIR))

from PIL import Image  # noqa: E402

from handlers.image import (  # noqa: E402
    ExifHandler,
    _FLOAT_EXIF_TAGS,
    _INT_EXIF_TAGS,
    _TEXT_EXIF_TAGS,
)


def _write_jpeg(path: Path, with_exif: bool = True) -> None:
    image = Image.new("RGB", (32, 24), "red")
    if with_exif:
        exif = Image.Exif()
        # Only single-value tags here: Pillow round-trips rational tuples
        # (FNumber, ExposureTime) as tuples, and those are covered directly
        # through _apply_exif_tag below.
        exif[271] = "TestMake"                 # Make
        exif[272] = "TestModel"                # Model
        exif[306] = "2024:01:02 03:04:05"      # DateTime
        exif[36867] = "2024:02:03 04:05:06"    # DateTimeOriginal
        exif[34855] = 100                      # ISOSpeedRatings
        exif[274] = 1                          # Orientation
        exif[296] = 2                          # ResolutionUnit
        exif[40961] = 1                        # ColorSpace
        image.save(path, "JPEG", exif=exif)
    else:
        image.save(path, "PNG")
    image.close()


class ExifFileExtractionTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.handler = ExifHandler()
        self.tmp = Path(__file__).resolve().parent / ".tmp-images"
        self.tmp.mkdir(exist_ok=True)

    def tearDown(self):
        for leftover in self.tmp.glob("*"):
            leftover.unlink()
        self.tmp.rmdir()

    async def test_jpeg_with_exif_reports_basic_and_tag_fields(self):
        path = self.tmp / "photo.jpg"
        _write_jpeg(path, with_exif=True)

        metadata = await self.handler.extract_metadata(str(path))

        self.assertIsNotNone(metadata)
        self.assertEqual(metadata["width"], 32)
        self.assertEqual(metadata["height"], 24)
        self.assertEqual(metadata["format"], "JPEG")
        self.assertEqual(metadata["camera_make"], "TestMake")
        self.assertEqual(metadata["camera_model"], "TestModel")
        self.assertEqual(metadata["creation_date"].isoformat(), "2024-01-02T03:04:05")
        self.assertEqual(metadata["date_taken"].isoformat(), "2024-02-03T04:05:06")
        self.assertEqual(metadata["iso"], 100)
        self.assertEqual(metadata["orientation"], 1)
        self.assertEqual(metadata["resolution_unit"], 2)
        self.assertEqual(metadata["color_space"], 1)

    async def test_png_without_exif_reports_basic_fields_only(self):
        path = self.tmp / "plain.png"
        _write_jpeg(path, with_exif=False)

        metadata = await self.handler.extract_metadata(str(path))

        self.assertIsNotNone(metadata)
        self.assertEqual(metadata["format"], "PNG")
        self.assertEqual(metadata["width"], 32)
        self.assertNotIn("camera_make", metadata)

    async def test_missing_file_returns_none(self):
        self.assertIsNone(await self.handler.extract_metadata(str(self.tmp / "absent.jpg")))


class ApplyExifTagTest(unittest.TestCase):
    def setUp(self):
        self.handler = ExifHandler()
        self.metadata = {}

    def apply(self, tag, value):
        self.handler._apply_exif_tag(self.metadata, tag, value)
        return self.metadata

    def test_every_text_table_entry_maps(self):
        for tag, key in _TEXT_EXIF_TAGS.items():
            self.metadata = {}
            self.assertEqual(self.apply(tag, "  value  "), {key: "value"})

    def test_every_int_table_entry_maps(self):
        for tag, key in _INT_EXIF_TAGS.items():
            self.metadata = {}
            self.assertEqual(self.apply(tag, "7"), {key: 7})

    def test_every_float_table_entry_maps(self):
        for tag, key in _FLOAT_EXIF_TAGS.items():
            self.metadata = {}
            self.assertEqual(self.apply(tag, "72.5"), {key: 72.5})

    def test_datetime_tags_parse(self):
        self.assertEqual(
            self.apply("DateTime", "2024:05:06 07:08:09"),
            {"creation_date": __import__("datetime").datetime(2024, 5, 6, 7, 8, 9)},
        )
        self.metadata = {}
        self.assertEqual(
            self.apply("DateTimeOriginal", "2024:05:06 07:08:09"),
            {"date_taken": __import__("datetime").datetime(2024, 5, 6, 7, 8, 9)},
        )

    def test_camera_settings_format(self):
        self.assertEqual(self.apply("FNumber", 2.8), {"aperture": "f/2.8"})

        self.metadata = {}
        self.assertEqual(self.apply("FocalLength", 50.0), {"focal_length": "50.0mm"})

        self.metadata = {}
        self.assertEqual(self.apply("ExposureTime", 0.004), {"shutter_speed": "0.004s"})

        self.metadata = {}
        self.assertEqual(self.apply("Flash", 1), {"flash": "Flash Fired"})

    def test_gps_info_tag_delegates(self):
        gps = {1: "N", 2: (51.0, 30.0, 0.0), 3: "W", 4: (0.0, 7.0, 0.0)}
        result = self.apply("GPSInfo", gps)
        self.assertAlmostEqual(result["gps_latitude"], 51.5, places=6)
        self.assertAlmostEqual(result["gps_longitude"], -0.1166666, places=5)

    def test_unknown_tag_is_ignored(self):
        self.assertEqual(self.apply("SomeVendorTag", "x"), {})


class HelperTest(unittest.TestCase):
    def setUp(self):
        self.handler = ExifHandler()

    def test_format_exposure_time(self):
        self.assertEqual(self.handler._format_exposure_time((1, 1)), "1s")
        self.assertEqual(self.handler._format_exposure_time((1, 250)), "1/250s")
        self.assertEqual(self.handler._format_exposure_time(0.5), "0.5s")
        self.assertEqual(self.handler._format_exposure_time(("bad",)), "('bad',)")

    def test_decode_flash_value(self):
        self.assertEqual(self.handler._decode_flash_value(0), "No Flash")
        self.assertEqual(self.handler._decode_flash_value(16), "Flash did not fire, Compulsory Flash Mode")
        self.assertEqual(self.handler._decode_flash_value(2), "Unknown (2)")

    def test_parse_exif_datetime(self):
        parsed = self.handler._parse_exif_datetime("2024:01:02 03:04:05")
        self.assertEqual(parsed.year, 2024)
        self.assertIsNone(self.handler._parse_exif_datetime("not-a-date"))
        self.assertIsNone(self.handler._parse_exif_datetime(None))

    def test_convert_gps_coordinate(self):
        self.assertAlmostEqual(
            self.handler._convert_gps_coordinate((51, 30, 0), "N"), 51.5, places=6
        )
        self.assertAlmostEqual(
            self.handler._convert_gps_coordinate((51, 30, 0), "S"), -51.5, places=6
        )
        self.assertAlmostEqual(
            self.handler._convert_gps_coordinate((0, 7, 0), "W"), -0.1166666, places=5
        )
        self.assertIsNone(self.handler._convert_gps_coordinate(("bad",), "N"))


class GpsTest(unittest.TestCase):
    def setUp(self):
        self.handler = ExifHandler()

    def test_full_gps_block(self):
        gps = {
            1: "N",
            2: (51.0, 30.0, 0.0),
            3: "E",
            4: (0.0, 7.0, 0.0),
            5: 0,
            6: 100.0,
            7: (12, 30, 15),
            29: "2024:01:02",
        }
        result = self.handler._process_gps_data(gps)
        self.assertAlmostEqual(result["gps_latitude"], 51.5, places=6)
        self.assertAlmostEqual(result["gps_longitude"], 0.1166666, places=5)
        self.assertEqual(result["gps_altitude"], 100.0)
        self.assertEqual(result["gps_timestamp"], "(12, 30, 15)")
        self.assertEqual(result["gps_datestamp"], "2024:01:02")

    def test_below_sea_level_altitude_is_negative(self):
        result = self.handler._process_gps_data({5: 1, 6: 20.0})
        self.assertEqual(result["gps_altitude"], -20.0)

    def test_malformed_gps_block_returns_no_keys(self):
        self.assertEqual(self.handler._process_gps_data({6: "not-a-number", 5: 0}), {})


class CanHandleTest(unittest.TestCase):
    def test_extensions(self):
        handler = ExifHandler()
        for name in ("a.jpg", "a.JPEG", "a.tiff", "a.png", "a.webp", "a.bmp"):
            self.assertTrue(handler.can_handle(name), name)
        self.assertFalse(handler.can_handle("a.mp3"))


if __name__ == "__main__":
    unittest.main()
