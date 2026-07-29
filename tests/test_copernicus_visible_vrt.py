# SPDX-FileCopyrightText: 2026 Alex Shapira
# SPDX-License-Identifier: GPL-2.0-or-later

import tempfile
import unittest
import zipfile
from pathlib import Path

from osgeo import gdal, osr

import copernicus_visible_vrt as cv


def spatial_ref(epsg):
    reference = osr.SpatialReference()
    reference.ImportFromEPSG(epsg)
    reference.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return reference


def projected_origin(epsg, longitude, latitude):
    source = spatial_ref(4326)
    target = spatial_ref(epsg)
    transform = osr.CoordinateTransformation(source, target)
    x, y, _ = transform.TransformPoint(longitude, latitude)
    return (x, 10.0, 0.0, y, 0.0, -10.0)


def jp2_bytes(tmp, epsg, geotransform, values, data_type):
    memory = gdal.GetDriverByName("MEM").Create("", 16, 16, len(values), data_type)
    memory.SetSpatialRef(spatial_ref(epsg))
    memory.SetGeoTransform(geotransform)
    for index, value in enumerate(values, start=1):
        memory.GetRasterBand(index).Fill(value)
        if len(values) == 3:
            memory.GetRasterBand(index).SetColorInterpretation(
                (gdal.GCI_RedBand, gdal.GCI_GreenBand, gdal.GCI_BlueBand)[index - 1]
            )
    path = Path(tmp) / f"fixture-{epsg}-{len(values)}-{values[0]}.jp2"
    output = gdal.GetDriverByName("JP2OpenJPEG").CreateCopy(
        str(path),
        memory,
        options=["REVERSIBLE=YES", "QUALITY=100"],
    )
    if output is None:
        raise RuntimeError("JP2OpenJPEG cannot create the test fixture")
    output = None
    memory = None
    return path.read_bytes()


def write_product(
    root,
    *,
    product_index,
    tile,
    acquired,
    epsg,
    longitude,
    latitude,
    cloud,
    water,
    value,
    omit_kind=None,
):
    safe_name = (
        f"S2A_MSIL2A_{acquired}_N0512_R000_T{tile}_"
        f"{acquired[:-2]}{product_index:02d}.SAFE"
    )
    granule = f"L2A_T{tile}_A{product_index:06d}_{acquired}"
    geotransform = projected_origin(epsg, longitude, latitude)
    tci = jp2_bytes(root, epsg, geotransform, (value, value + 1, value + 2), gdal.GDT_Byte)
    raw = {
        "B04": jp2_bytes(root, epsg, geotransform, (value * 10,), gdal.GDT_UInt16),
        "B03": jp2_bytes(root, epsg, geotransform, (value * 10 + 1,), gdal.GDT_UInt16),
        "B02": jp2_bytes(root, epsg, geotransform, (value * 10 + 2,), gdal.GDT_UInt16),
    }
    archive_path = Path(root) / f"{safe_name.removesuffix('.SAFE')}.zip"
    base = f"{safe_name}/GRANULE/{granule}"
    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr(
            f"{safe_name}/MTD_MSIL2A.xml",
            f"<Product><Cloud_Coverage_Assessment>{cloud}</Cloud_Coverage_Assessment></Product>",
        )
        archive.writestr(
            f"{base}/MTD_TL.xml",
            (
                "<Tile><CLOUDY_PIXEL_PERCENTAGE>"
                f"{cloud}</CLOUDY_PIXEL_PERCENTAGE><WATER_PERCENTAGE>{water}</WATER_PERCENTAGE>"
                "<NODATA_PIXEL_PERCENTAGE>0</NODATA_PIXEL_PERCENTAGE></Tile>"
            ),
        )
        if omit_kind != "TCI":
            archive.writestr(
                f"{base}/IMG_DATA/R10m/T{tile}_{acquired}_TCI_10m.jp2",
                tci,
            )
        for kind, source in raw.items():
            if omit_kind == kind:
                continue
            archive.writestr(
                f"{base}/IMG_DATA/R10m/T{tile}_{acquired}_{kind}_10m.jp2",
                source,
            )
    return archive_path


def processor_args(input_dir, output_dir=None, **overrides):
    values = {
        "input_dir": Path(input_dir),
        "output_dir": Path(output_dir) if output_dir else None,
        "mixed_crs": "require-target",
        "target_crs": None,
        "dry_run": False,
        "log_level": "INFO",
    }
    values.update(overrides)
    return type("Args", (), values)()


class VisibleVrtTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        gdal.UseExceptions()
        if gdal.GetDriverByName("JP2OpenJPEG") is None:
            raise unittest.SkipTest("JP2OpenJPEG is unavailable")

    def test_extracts_both_visible_forms_and_lowest_cloud_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            transform_location = (103.8, 1.35)
            write_product(
                root,
                product_index=1,
                tile="48NUG",
                acquired="20260101T030000",
                epsg=32648,
                longitude=transform_location[0],
                latitude=transform_location[1],
                cloud=70,
                water=82.5,
                value=40,
            )
            write_product(
                root,
                product_index=2,
                tile="48NUG",
                acquired="20260102T030000",
                epsg=32648,
                longitude=transform_location[0],
                latitude=transform_location[1],
                cloud=5,
                water=84.25,
                value=180,
            )

            payload = cv.run(processor_args(root))
            output = root / "visible"
            self.assertEqual(payload["summary"]["granule_count"], 2)
            self.assertEqual(payload["granules_in_vrt_priority_order"][-1]["cloud_cover"], 5)
            self.assertEqual(payload["granules_in_vrt_priority_order"][-1]["water_percentage"], 84.25)
            self.assertEqual(len(list((output / "images").rglob("*.jp2"))), 8)

            tci = gdal.Open(str(output / "vrt/tci_all_dates.vrt"))
            self.assertEqual(tci.RasterCount, 3)
            self.assertEqual(int(tci.GetRasterBand(1).ReadAsArray(0, 0, 1, 1)[0, 0]), 180)
            tci = None

            rgb = gdal.Open(str(output / "vrt/raw_rgb_all_dates.vrt"))
            self.assertEqual(rgb.RasterCount, 3)
            self.assertEqual(
                [rgb.GetRasterBand(index).GetColorInterpretation() for index in range(1, 4)],
                [gdal.GCI_RedBand, gdal.GCI_GreenBand, gdal.GCI_BlueBand],
            )
            self.assertEqual(int(rgb.GetRasterBand(1).ReadAsArray(0, 0, 1, 1)[0, 0]), 1800)
            rgb = None

            vrt_text = (output / "vrt/tci_all_dates.vrt").read_text(encoding="utf-8")
            self.assertIn('relativeToVRT="1"', vrt_text)
            self.assertNotIn(str(root), vrt_text)

            extracted = next((output / "images").rglob("*TCI_10m.jp2"))
            original_mtime = extracted.stat().st_mtime_ns
            rerun = cv.run(processor_args(root))
            self.assertEqual(extracted.stat().st_mtime_ns, original_mtime)
            statuses = [
                image["status"]
                for granule in rerun["granules_in_vrt_priority_order"]
                for image in granule["images"].values()
            ]
            self.assertEqual(set(statuses), {"reused"})

            moved = root / "relocated-visible"
            output.rename(moved)
            relocated = gdal.Open(str(moved / "vrt/raw_rgb_all_dates.vrt"))
            self.assertIsNotNone(relocated)
            self.assertEqual(relocated.RasterCount, 3)
            relocated = None

    def test_dry_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_product(
                root,
                product_index=1,
                tile="48NUG",
                acquired="20260101T030000",
                epsg=32648,
                longitude=103.8,
                latitude=1.35,
                cloud=10,
                water=90,
                value=1,
            )
            payload = cv.run(processor_args(root, dry_run=True))
            self.assertGreater(payload["summary"]["bytes_to_extract"], 0)
            self.assertFalse((root / "visible").exists())

    def test_four_crs_equatorial_fixture_exercises_all_policies(self):
        cases = (
            ("47NAA", 32647, 101.9, 0.1),
            ("48NAA", 32648, 102.1, 0.1),
            ("47MAA", 32747, 101.9, -0.1),
            ("48MAA", 32748, 102.1, -0.1),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for index, (tile, epsg, longitude, latitude) in enumerate(cases, start=1):
                write_product(
                    root,
                    product_index=index,
                    tile=tile,
                    acquired=f"2026010{index}T030000",
                    epsg=epsg,
                    longitude=longitude,
                    latitude=latitude,
                    cloud=index,
                    water=95 - index,
                    value=index,
                )

            with self.assertRaisesRegex(cv.ProcessorError, "mixed native CRSs"):
                cv.run(processor_args(root))
            self.assertFalse((root / "visible").exists())

            separate = root / "separate"
            separate_payload = cv.run(
                processor_args(root, separate, mixed_crs="separate")
            )
            self.assertEqual(len(separate_payload["summary"]["native_crs"]), 4)
            self.assertEqual(len(list((separate / "vrt").glob("tci_all_dates_*.vrt"))), 4)

            web = root / "web"
            cv.run(processor_args(root, web, mixed_crs="web-mercator"))
            web_tci = gdal.Open(str(web / "vrt/tci_all_dates.vrt"))
            self.assertEqual(web_tci.GetSpatialRef().GetAuthorityCode(None), "3857")
            web_tci = None
            web_vrt = (web / "vrt/tci_all_dates.vrt").read_text(encoding="utf-8")
            self.assertEqual(web_vrt.count("<SourceFilename"), 12)
            self.assertEqual(
                len(list((web / "vrt/.warped/tci_all_dates").glob("*.vrt"))),
                4,
            )

            explicit = root / "explicit"
            cv.run(processor_args(root, explicit, target_crs="EPSG:3857"))
            self.assertTrue((explicit / "vrt/raw_rgb_all_dates.vrt").is_file())

    def test_rejects_unsafe_zip_member(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with zipfile.ZipFile(root / "unsafe.zip", "w") as archive:
                archive.writestr("../escape", "bad")
            with self.assertRaisesRegex(cv.ProcessorError, "unsafe ZIP member"):
                cv.discover_products(root)

    def test_rejects_missing_band_before_creating_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_product(
                root,
                product_index=1,
                tile="48NUG",
                acquired="20260101T030000",
                epsg=32648,
                longitude=103.8,
                latitude=1.35,
                cloud=10,
                water=90,
                value=20,
                omit_kind="B02",
            )
            with self.assertRaisesRegex(cv.ProcessorError, "missing: B02"):
                cv.run(processor_args(root))
            self.assertFalse((root / "visible").exists())

    def test_rejects_invalid_water_metadata_and_corrupt_zip(self):
        with tempfile.TemporaryDirectory() as tmp:
            invalid_metadata = Path(tmp) / "metadata"
            invalid_metadata.mkdir()
            write_product(
                invalid_metadata,
                product_index=1,
                tile="48NUG",
                acquired="20260101T030000",
                epsg=32648,
                longitude=103.8,
                latitude=1.35,
                cloud=10,
                water="not-a-number",
                value=20,
            )
            with self.assertRaisesRegex(cv.ProcessorError, "WATER_PERCENTAGE is not a number"):
                cv.discover_products(invalid_metadata)

            corrupt = Path(tmp) / "corrupt"
            corrupt.mkdir()
            (corrupt / "product.zip").write_bytes(b"not a ZIP")
            with self.assertRaisesRegex(cv.ProcessorError, "cannot open ZIP"):
                cv.discover_products(corrupt)

    def test_rejects_output_symlink_escape(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_product(
                root,
                product_index=1,
                tile="48NUG",
                acquired="20260101T030000",
                epsg=32648,
                longitude=103.8,
                latitude=1.35,
                cloud=10,
                water=90,
                value=20,
            )
            outside = root / "outside"
            outside.mkdir()
            output = root / "visible"
            output.mkdir()
            (output / "images").symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(cv.ProcessorError, "output path escapes"):
                cv.run(processor_args(root))

    def test_rejects_conflicting_existing_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_product(
                root,
                product_index=1,
                tile="48NUG",
                acquired="20260101T030000",
                epsg=32648,
                longitude=103.8,
                latitude=1.35,
                cloud=10,
                water=90,
                value=20,
            )
            cv.run(processor_args(root))
            extracted = next((root / "visible/images").rglob("*TCI_10m.jp2"))
            extracted.write_bytes(b"conflict")
            with self.assertRaisesRegex(cv.ProcessorError, "conflicts with ZIP content"):
                cv.run(processor_args(root))


if __name__ == "__main__":
    unittest.main()
