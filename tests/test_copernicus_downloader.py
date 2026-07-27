# SPDX-FileCopyrightText: 2026 Alex Shapira
# SPDX-License-Identifier: GPL-2.0-or-later

import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from shapely.geometry import mapping, box

import copernicus_downloader as cd


def payload(product_id, tile_id, cloud, publication, footprint=None, content_start="2026-06-02T08:16:41.024000Z"):
    return {
        "Id": product_id,
        "Name": f"S2A_MSIL2A_20260602T081641_N0512_R078_T{tile_id}_20260602T112611.SAFE",
        "Online": True,
        "ContentLength": 3,
        "S3Path": "/eodata/example",
        "ContentDate": {"Start": content_start},
        "PublicationDate": publication,
        "GeoFootprint": mapping(footprint or box(0, 0, 1, 1)),
        "Attributes": [
            {"Name": "cloudCover", "Value": cloud},
            {"Name": "tileId", "Value": tile_id},
            {"Name": "productType", "Value": "S2MSI2A"},
            {"Name": "productGroupId", "Value": "group-1"},
        ],
    }


class DownloaderTests(unittest.TestCase):
    def test_get_secret_reads_file_and_removes_one_trailing_newline(self):
        with tempfile.TemporaryDirectory() as tmp:
            secret_path = Path(tmp) / "password"
            secret_path.write_text("  secret value  \n", encoding="utf-8")
            with mock.patch.dict(cd.os.environ, {"CDSE_PASSWORD_FILE": str(secret_path)}, clear=True):
                self.assertEqual(cd.get_secret("CDSE_PASSWORD", None), "  secret value  ")

    def test_get_secret_rejects_conflicting_sources(self):
        with mock.patch.dict(
            cd.os.environ,
            {"CDSE_PASSWORD": "environment-secret", "CDSE_PASSWORD_FILE": "/run/secrets/password"},
            clear=True,
        ):
            with self.assertRaisesRegex(cd.CredentialError, "conflicting sources") as raised:
                cd.get_secret("CDSE_PASSWORD", None)
        self.assertNotIn("environment-secret", str(raised.exception))

    def test_get_secret_rejects_empty_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            secret_path = Path(tmp) / "password"
            secret_path.write_text("", encoding="utf-8")
            with mock.patch.dict(cd.os.environ, {"CDSE_PASSWORD_FILE": str(secret_path)}, clear=True):
                with self.assertRaisesRegex(cd.CredentialError, "is empty"):
                    cd.get_secret("CDSE_PASSWORD", None)

    def test_get_secret_rejects_missing_file_without_exposing_a_value(self):
        with mock.patch.dict(cd.os.environ, {"CDSE_PASSWORD_FILE": "/missing/password"}, clear=True):
            with self.assertRaisesRegex(cd.CredentialError, "cannot read credential file") as raised:
                cd.get_secret("CDSE_PASSWORD", None)
        self.assertNotIn("secret value", str(raised.exception))

    def test_get_secret_rejects_unreadable_file(self):
        with mock.patch.dict(cd.os.environ, {"CDSE_PASSWORD_FILE": "/run/secrets/password"}, clear=True):
            with mock.patch.object(Path, "read_text", side_effect=PermissionError("permission denied")):
                with self.assertRaisesRegex(cd.CredentialError, "permission denied"):
                    cd.get_secret("CDSE_PASSWORD", None)

    def test_get_secret_preserves_legacy_environment_input(self):
        with mock.patch.dict(cd.os.environ, {"CDSE_USERNAME": "user@example.com"}, clear=True):
            self.assertEqual(cd.get_secret("CDSE_USERNAME", None), "user@example.com")

    def test_get_secret_prompts_only_as_fallback(self):
        with mock.patch.dict(cd.os.environ, {}, clear=True):
            with mock.patch.object(cd.getpass, "getpass", return_value="prompted-secret") as getpass_mock:
                self.assertEqual(cd.get_secret("CDSE_PASSWORD", None, prompt=True), "prompted-secret")
        getpass_mock.assert_called_once_with("CDSE_PASSWORD: ")

    def test_partition_dates_splits_by_year(self):
        intervals = cd.partition_dates(dt.date(2025, 12, 30), dt.date(2026, 1, 2))
        self.assertEqual(len(intervals), 2)
        self.assertEqual(intervals[0][0], dt.datetime(2025, 12, 30, tzinfo=dt.timezone.utc))
        self.assertEqual(intervals[0][1], dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc))
        self.assertEqual(intervals[1][1], dt.datetime(2026, 1, 3, tzinfo=dt.timezone.utc))

    def test_product_from_payload_extracts_live_metadata_shape(self):
        product = cd.product_from_payload(payload("p1", "36SYA", 7.5, "2026-06-02T12:28:46.568527Z"))
        self.assertIsNotNone(product)
        self.assertEqual(product.id, "p1")
        self.assertEqual(product.tile_id, "36SYA")
        self.assertEqual(product.product_type, "S2MSI2A")
        self.assertEqual(product.cloud_cover, 7.5)

    def test_deduplicate_prefers_lowest_cloud_then_latest_publication(self):
        older = cd.product_from_payload(payload("older", "36SYA", 5.0, "2026-06-02T10:00:00Z"))
        newer = cd.product_from_payload(payload("newer", "36SYA", 5.0, "2026-06-02T11:00:00Z"))
        cloudier = cd.product_from_payload(payload("cloudier", "36SYA", 6.0, "2026-06-02T12:00:00Z"))
        products = cd.deduplicate_products([older, newer, cloudier])
        self.assertEqual([p.id for p in products], ["newer"])

    def test_candidate_ranking_prefers_full_then_cloud_coverage_date(self):
        aoi = box(0, 0, 1, 1)
        partial = cd.product_from_payload(payload("partial", "A", 1.0, "2026-06-02T10:00:00Z", box(0, 0, 0.5, 1), "2026-06-02T08:16:41.024000Z"))
        full_cloudy = cd.product_from_payload(payload("full-cloudy", "B", 20.0, "2026-06-03T10:00:00Z", aoi, "2026-06-03T08:16:41.024000Z"))
        full_clear = cd.product_from_payload(payload("full-clear", "C", 2.0, "2026-06-04T10:00:00Z", aoi, "2026-06-04T08:16:41.024000Z"))
        candidates = cd.build_candidates([partial, full_cloudy, full_clear], aoi, 0.99)
        self.assertEqual(candidates[0].products[0].id, "full-clear")
        self.assertEqual(candidates[0].candidate_type, "FULL")
        self.assertEqual(candidates[-1].candidate_type, "PARTIAL")

    def test_auth_refresh_uses_returned_expiry_values(self):
        session = mock.Mock()
        session.post.return_value.status_code = 200
        session.post.return_value.json.return_value = {
            "access_token": "access",
            "refresh_token": "refresh",
            "expires_in": 1800,
            "refresh_expires_in": 3600,
        }
        auth = cd.CdseAuth("user", "pass", session=session)
        auth.login()
        self.assertEqual(auth.access_token, "access")
        self.assertGreater(auth.expires_at, cd.time.time() + 1700)

    def test_state_store_records_candidates_and_downloads(self):
        product = cd.product_from_payload(payload("p1", "36SYA", 1.0, "2026-06-02T10:00:00Z"))
        candidate = cd.Candidate(1, "candidate_001", product.acquisition_date, 1.0, 1.0, "FULL", (product,))
        with tempfile.TemporaryDirectory() as tmp:
            store = cd.StateStore(Path(tmp) / "state.db")
            try:
                store.save_candidates([candidate], {"candidate_001"})
                store.ensure_download(candidate.candidate_id, product, Path(tmp) / "p1.zip")
                store.update_download(product.id, "COMPLETE", 123, True)
                row = store.conn.execute("SELECT status, downloaded_bytes, resume_supported FROM downloads").fetchone()
                self.assertEqual(row, ("COMPLETE", 123, 1))
            finally:
                store.close()

    def test_range_response_restarts_when_server_returns_200(self):
        product = cd.product_from_payload(payload("p1", "36SYA", 1.0, "2026-06-02T10:00:00Z"))
        with tempfile.TemporaryDirectory() as tmp:
            store = cd.StateStore(Path(tmp) / "state.db")
            destination = Path(tmp) / "p1.zip"
            part = destination.with_suffix(".zip.part")
            part.write_bytes(b"old")
            store.ensure_download("candidate_001", product, destination)
            response = mock.Mock()
            response.status_code = 200
            response.iter_content.return_value = [b"new"]
            response.text = ""
            cd._write_response(store, product, part, destination, response, existing=3)
            self.assertEqual(destination.read_bytes(), b"new")
            row = store.conn.execute("SELECT resume_supported FROM downloads WHERE product_id='p1'").fetchone()
            self.assertEqual(row[0], 0)
            store.close()


if __name__ == "__main__":
    unittest.main()
