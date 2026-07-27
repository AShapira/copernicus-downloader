#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Alex Shapira
# SPDX-License-Identifier: GPL-2.0-or-later
"""CDSE Sentinel-2 L2A best-coverage downloader."""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import getpass
import json
import logging
import os
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

import requests
from shapely.geometry import box, shape
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union
from tqdm import tqdm


TOKEN_URL = "https://identity.dataspace.copernicus.eu/auth/realms/CDSE/protocol/openid-connect/token"
CATALOGUE_URL = "https://catalogue.dataspace.copernicus.eu/odata/v1/Products"
DOWNLOAD_URL_TEMPLATE = "https://download.dataspace.copernicus.eu/odata/v1/Products({product_id})/$value"
CLIENT_ID = "cdse-public"
DEFAULT_PAGE_SIZE = 100
MAX_SKIP = 10_000
CHUNK_SIZE = 1024 * 1024
STOP_SCHEDULING_WINDOW = dt.timedelta(minutes=10)


@dataclass(frozen=True)
class Product:
    id: str
    name: str
    online: bool
    content_length: int | None
    s3_path: str | None
    acquisition_start: dt.datetime
    acquisition_date: dt.date
    publication_date: dt.datetime | None
    footprint: BaseGeometry
    cloud_cover: float
    tile_id: str
    product_type: str
    product_group_id: str | None


@dataclass(frozen=True)
class Candidate:
    index: int
    candidate_id: str
    acquisition_date: dt.date
    coverage_ratio: float
    cloud_score: float
    candidate_type: str
    products: tuple[Product, ...]


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def parse_date(value: str) -> dt.date:
    try:
        return dt.date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD date, got {value!r}") from exc


def parse_datetime(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.datetime.now().astimezone().tzinfo)
    return parsed.astimezone(dt.timezone.utc)


def parse_cdse_datetime(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    normalized = value.replace("Z", "+00:00")
    parsed = dt.datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def bbox_polygon(coords: list[float]) -> BaseGeometry:
    min_lon, min_lat, max_lon, max_lat = coords
    if min_lon >= max_lon or min_lat >= max_lat:
        raise ValueError("--bbox must be min_lon min_lat max_lon max_lat")
    return box(min_lon, min_lat, max_lon, max_lat)


def bbox_wkt(coords: list[float]) -> str:
    min_lon, min_lat, max_lon, max_lat = coords
    return (
        f"POLYGON(({min_lon} {min_lat},{max_lon} {min_lat},"
        f"{max_lon} {max_lat},{min_lon} {max_lat},{min_lon} {min_lat}))"
    )


def windows_user_env(name: str) -> str | None:
    if os.name != "nt":
        return None
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, _ = winreg.QueryValueEx(key, name)
            return str(value)
    except OSError:
        return None


class CredentialError(ValueError):
    """Raised when a credential source is invalid or ambiguous."""


def credential_env(name: str) -> str | None:
    if name in os.environ:
        return os.environ[name]
    return windows_user_env(name)


def read_secret_file(name: str, filename: str) -> str:
    if not filename:
        raise CredentialError(f"{name}_FILE must name a credential file")
    try:
        value = Path(filename).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise CredentialError(f"cannot read credential file configured by {name}_FILE: {exc}") from exc
    value = value.removesuffix("\n").removesuffix("\r")
    if not value:
        raise CredentialError(f"credential file configured by {name}_FILE is empty")
    return value


def get_secret(name: str, cli_value: str | None, prompt: bool = False) -> str | None:
    env_value = credential_env(name)
    file_value = credential_env(f"{name}_FILE")
    configured_sources = [
        source
        for source, value in (("command line", cli_value), (name, env_value), (f"{name}_FILE", file_value))
        if value is not None
    ]
    if len(configured_sources) > 1:
        raise CredentialError(f"{name} has conflicting sources: {', '.join(configured_sources)}")

    if cli_value is not None:
        value = cli_value
    elif env_value is not None:
        value = env_value
    elif file_value is not None:
        return read_secret_file(name, file_value)
    elif prompt:
        value = getpass.getpass(f"{name}: ")
    else:
        return None

    if not value:
        raise CredentialError(f"{name} must not be empty")
    return value


class CdseAuth:
    def __init__(self, username: str, password: str, session: requests.Session | None = None) -> None:
        self.username = username
        self.password = password
        self.session = session or requests.Session()
        self.access_token: str | None = None
        self.refresh_token: str | None = None
        self.expires_at = 0.0
        self.refresh_expires_at = 0.0
        self._lock = threading.RLock()

    def login(self) -> None:
        with self._lock:
            self._request_token(
                {
                    "client_id": CLIENT_ID,
                    "username": self.username,
                    "password": self.password,
                    "grant_type": "password",
                }
            )

    def token(self) -> str:
        with self._lock:
            if not self.access_token:
                self.login()
            elif time.time() >= self.expires_at - 60:
                self.refresh()
            assert self.access_token is not None
            return self.access_token

    def refresh(self) -> None:
        with self._lock:
            if not self.refresh_token or time.time() >= self.refresh_expires_at - 60:
                self.login()
                return
            self._request_token(
                {
                    "client_id": CLIENT_ID,
                    "refresh_token": self.refresh_token,
                    "grant_type": "refresh_token",
                }
            )

    def _request_token(self, body: dict[str, str]) -> None:
        response = self.session.post(TOKEN_URL, data=body, timeout=30)
        if response.status_code != 200:
            raise RuntimeError(f"CDSE authentication failed: HTTP {response.status_code} {response.text[:300]}")
        payload = response.json()
        now = time.time()
        self.access_token = payload["access_token"]
        self.refresh_token = payload.get("refresh_token", self.refresh_token)
        self.expires_at = now + int(payload.get("expires_in", 0))
        self.refresh_expires_at = now + int(payload.get("refresh_expires_in", 0))


class StateStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self._lock = threading.RLock()
        self.conn.execute("PRAGMA journal_mode=WAL")
        self._init_schema()

    def close(self) -> None:
        self.conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS candidates (
                    candidate_id TEXT PRIMARY KEY,
                    acquisition_date TEXT NOT NULL,
                    coverage_ratio REAL NOT NULL,
                    cloud_score REAL NOT NULL,
                    candidate_type TEXT NOT NULL,
                    selected INTEGER NOT NULL,
                    product_count INTEGER NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS downloads (
                    product_id TEXT PRIMARY KEY,
                    candidate_id TEXT NOT NULL,
                    product_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    downloaded_bytes INTEGER NOT NULL DEFAULT 0,
                    expected_bytes INTEGER,
                    local_path TEXT NOT NULL,
                    resume_supported INTEGER,
                    error_text TEXT,
                    last_update TEXT NOT NULL
                );
                """
            )
            self.conn.commit()

    def save_candidates(self, candidates: Iterable[Candidate], selected: set[str]) -> None:
        now = utc_now().isoformat()
        with self._lock:
            with self.conn:
                for candidate in candidates:
                    self.conn.execute(
                        """
                        INSERT INTO candidates (
                            candidate_id, acquisition_date, coverage_ratio, cloud_score,
                            candidate_type, selected, product_count, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(candidate_id) DO UPDATE SET
                            coverage_ratio=excluded.coverage_ratio,
                            cloud_score=excluded.cloud_score,
                            candidate_type=excluded.candidate_type,
                            selected=excluded.selected,
                            product_count=excluded.product_count
                        """,
                        (
                            candidate.candidate_id,
                            candidate.acquisition_date.isoformat(),
                            candidate.coverage_ratio,
                            candidate.cloud_score,
                            candidate.candidate_type,
                            1 if candidate.candidate_id in selected else 0,
                            len(candidate.products),
                            now,
                        ),
                    )

    def ensure_download(self, candidate_id: str, product: Product, local_path: Path) -> None:
        now = utc_now().isoformat()
        with self._lock:
            with self.conn:
                self.conn.execute(
                    """
                    INSERT INTO downloads (
                        product_id, candidate_id, product_name, status, downloaded_bytes,
                        expected_bytes, local_path, last_update
                    ) VALUES (?, ?, ?, 'PENDING', 0, ?, ?, ?)
                    ON CONFLICT(product_id) DO UPDATE SET
                        candidate_id=excluded.candidate_id,
                        product_name=excluded.product_name,
                        expected_bytes=excluded.expected_bytes,
                        local_path=excluded.local_path,
                        last_update=excluded.last_update
                    """,
                    (
                        product.id,
                        candidate_id,
                        product.name,
                        product.content_length,
                        str(local_path),
                        now,
                    ),
                )

    def update_download(
        self,
        product_id: str,
        status: str,
        downloaded_bytes: int,
        resume_supported: bool | None = None,
        error_text: str | None = None,
    ) -> None:
        with self._lock:
            with self.conn:
                self.conn.execute(
                    """
                    UPDATE downloads
                    SET status=?, downloaded_bytes=?, resume_supported=COALESCE(?, resume_supported),
                        error_text=?, last_update=?
                    WHERE product_id=?
                    """,
                    (
                        status,
                        downloaded_bytes,
                        None if resume_supported is None else int(resume_supported),
                        error_text,
                        utc_now().isoformat(),
                        product_id,
                    ),
                )


def build_filter(bbox_coords: list[float], start: dt.datetime, end: dt.datetime) -> str:
    return (
        "Collection/Name eq 'SENTINEL-2' "
        "and Attributes/OData.CSC.StringAttribute/any("
        "att:att/Name eq 'productType' and att/OData.CSC.StringAttribute/Value eq 'S2MSI2A') "
        f"and OData.CSC.Intersects(area=geography'SRID=4326;{bbox_wkt(bbox_coords)}') "
        f"and ContentDate/Start ge {odata_time(start)} "
        f"and ContentDate/Start lt {odata_time(end)}"
    )


def odata_time(value: dt.datetime) -> str:
    value = value.astimezone(dt.timezone.utc)
    return value.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def partition_dates(start: dt.date, end: dt.date) -> list[tuple[dt.datetime, dt.datetime]]:
    if start > end:
        raise ValueError("--start-date must be on or before --end-date")
    intervals: list[tuple[dt.datetime, dt.datetime]] = []
    cursor = dt.datetime.combine(start, dt.time.min, tzinfo=dt.timezone.utc)
    end_exclusive = dt.datetime.combine(end + dt.timedelta(days=1), dt.time.min, tzinfo=dt.timezone.utc)
    while cursor < end_exclusive:
        year_end = dt.datetime(cursor.year + 1, 1, 1, tzinfo=dt.timezone.utc)
        next_cursor = min(year_end, end_exclusive)
        intervals.append((cursor, next_cursor))
        cursor = next_cursor
    return intervals


def extract_attr(attrs: list[dict[str, Any]], name: str) -> Any:
    for attr in attrs:
        if attr.get("Name") == name:
            return attr.get("Value")
    return None


def product_from_payload(payload: dict[str, Any]) -> Product | None:
    attrs = payload.get("Attributes") or []
    product_type = str(extract_attr(attrs, "productType") or "")
    if product_type != "S2MSI2A":
        return None
    footprint_payload = payload.get("GeoFootprint")
    if not footprint_payload:
        return None
    acquisition_start = parse_cdse_datetime((payload.get("ContentDate") or {}).get("Start"))
    if acquisition_start is None:
        return None
    cloud_cover = extract_attr(attrs, "cloudCover")
    tile_id = extract_attr(attrs, "tileId")
    if cloud_cover is None or not tile_id:
        return None
    return Product(
        id=str(payload["Id"]),
        name=str(payload["Name"]),
        online=bool(payload.get("Online", True)),
        content_length=payload.get("ContentLength"),
        s3_path=payload.get("S3Path"),
        acquisition_start=acquisition_start,
        acquisition_date=acquisition_start.date(),
        publication_date=parse_cdse_datetime(payload.get("PublicationDate")),
        footprint=shape(footprint_payload),
        cloud_cover=float(cloud_cover),
        tile_id=str(tile_id),
        product_type=product_type,
        product_group_id=extract_attr(attrs, "productGroupId"),
    )


def search_products(
    session: requests.Session,
    bbox_coords: list[float],
    start_date: dt.date,
    end_date: dt.date,
    page_size: int,
) -> list[Product]:
    products: list[Product] = []
    for start, end in partition_dates(start_date, end_date):
        logging.info("Searching %s to %s", start.date(), (end - dt.timedelta(days=1)).date())
        skip = 0
        while skip <= MAX_SKIP:
            params = {
                "$filter": build_filter(bbox_coords, start, end),
                "$expand": "Attributes",
                "$orderby": "ContentDate/Start desc",
                "$top": str(page_size),
                "$skip": str(skip),
            }
            response = session.get(CATALOGUE_URL, params=params, timeout=60)
            if response.status_code != 200:
                raise RuntimeError(f"OData search failed: HTTP {response.status_code} {response.text[:500]}")
            payload = response.json()
            values = payload.get("value", [])
            for item in values:
                product = product_from_payload(item)
                if product is not None:
                    products.append(product)
            if not payload.get("@odata.nextLink") or len(values) < page_size:
                break
            skip += page_size
        if skip > MAX_SKIP:
            logging.warning("Stopped paging at CDSE $skip limit for interval starting %s", start.date())
    logging.info("Discovered %d Sentinel-2 L2A products", len(products))
    return products


def deduplicate_products(products: Iterable[Product]) -> list[Product]:
    best: dict[tuple[dt.date, str], Product] = {}
    for product in products:
        key = (product.acquisition_date, product.tile_id)
        current = best.get(key)
        if current is None or product_sort_key(product) < product_sort_key(current):
            best[key] = product
    return list(best.values())


def product_sort_key(product: Product) -> tuple[float, float]:
    pub = product.publication_date.timestamp() if product.publication_date else 0.0
    return (product.cloud_cover, -pub)


def build_candidates(products: Iterable[Product], aoi: BaseGeometry, min_coverage: float) -> list[Candidate]:
    grouped: dict[dt.date, list[Product]] = {}
    for product in products:
        grouped.setdefault(product.acquisition_date, []).append(product)

    candidates: list[Candidate] = []
    for acquisition_date, date_products in grouped.items():
        union = unary_union([p.footprint for p in date_products])
        coverage = union.intersection(aoi).area / aoi.area
        candidate_type = "FULL" if coverage >= min_coverage else "PARTIAL"
        cloud_score = max(p.cloud_cover for p in date_products)
        candidates.append(
            Candidate(
                index=0,
                candidate_id="",
                acquisition_date=acquisition_date,
                coverage_ratio=float(min(coverage, 1.0)),
                cloud_score=float(cloud_score),
                candidate_type=candidate_type,
                products=tuple(sorted(date_products, key=lambda p: p.tile_id)),
            )
        )

    ranked = sorted(
        candidates,
        key=lambda c: (
            0 if c.candidate_type == "FULL" else 1,
            c.cloud_score,
            -c.coverage_ratio,
            -c.acquisition_date.toordinal(),
        ),
    )
    return [
        Candidate(
            index=index,
            candidate_id=f"candidate_{index:03d}",
            acquisition_date=candidate.acquisition_date,
            coverage_ratio=candidate.coverage_ratio,
            cloud_score=candidate.cloud_score,
            candidate_type=candidate.candidate_type,
            products=candidate.products,
        )
        for index, candidate in enumerate(ranked, start=1)
    ]


def select_candidates(candidates: list[Candidate], count: int, allow_partial: bool) -> list[Candidate]:
    full = [c for c in candidates if c.candidate_type == "FULL"]
    if full:
        return full[:count]
    if allow_partial:
        logging.warning("No FULL candidates found; selecting PARTIAL candidates because partial coverage is allowed")
        return [c for c in candidates if c.candidate_type == "PARTIAL"][:count]
    return []


def candidate_dir(output_dir: Path, candidate: Candidate) -> Path:
    if len(candidate.products) == 1:
        return output_dir
    return output_dir / candidate.candidate_id


def product_filename(product: Product) -> str:
    base = product.name.removesuffix(".SAFE")
    return f"{base}.zip"


def should_stop_scheduling(stop_at: dt.datetime | None) -> bool:
    if stop_at is None:
        return False
    return stop_at - utc_now() <= STOP_SCHEDULING_WINDOW


def download_product(auth: CdseAuth, store: StateStore, product: Product, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp_path = destination.with_suffix(destination.suffix + ".part")
    existing = temp_path.stat().st_size if temp_path.exists() else 0
    headers = {"Authorization": f"Bearer {auth.token()}"}
    if existing > 0:
        headers["Range"] = f"bytes={existing}-"

    store.update_download(product.id, "RUNNING", existing)
    url = DOWNLOAD_URL_TEMPLATE.format(product_id=product.id)
    with requests.get(url, headers=headers, stream=True, timeout=120) as response:
        if response.status_code == 401:
            auth.refresh()
            headers["Authorization"] = f"Bearer {auth.token()}"
            response.close()
            with requests.get(url, headers=headers, stream=True, timeout=120) as retry:
                _write_response(store, product, temp_path, destination, retry, existing)
            return
        _write_response(store, product, temp_path, destination, response, existing)


def _write_response(
    store: StateStore,
    product: Product,
    temp_path: Path,
    destination: Path,
    response: requests.Response,
    existing: int,
) -> None:
    resume_supported: bool | None = None
    mode = "wb"
    start_bytes = 0
    if existing > 0 and response.status_code == 206:
        mode = "ab"
        start_bytes = existing
        resume_supported = True
    elif existing > 0:
        temp_path.unlink(missing_ok=True)
        resume_supported = False

    if response.status_code not in (200, 206):
        store.update_download(product.id, "FAILED", start_bytes, resume_supported, response.text[:500])
        raise RuntimeError(f"Download failed for {product.name}: HTTP {response.status_code}")

    total = product.content_length
    downloaded = start_bytes
    with temp_path.open(mode + "") as handle:
        progress = tqdm(
            total=total,
            initial=downloaded if total else 0,
            unit="B",
            unit_scale=True,
            desc=product.tile_id,
            leave=False,
        )
        try:
            for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
                if not chunk:
                    continue
                handle.write(chunk)
                downloaded += len(chunk)
                progress.update(len(chunk))
                store.update_download(product.id, "RUNNING", downloaded, resume_supported)
        finally:
            progress.close()

    if total is not None and downloaded < total:
        store.update_download(product.id, "FAILED", downloaded, resume_supported, "download ended before expected size")
        raise RuntimeError(f"Download ended before expected size for {product.name}")

    temp_path.replace(destination)
    store.update_download(product.id, "COMPLETE", destination.stat().st_size, resume_supported)


def configure_logging(output_dir: Path, level: str) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    logging.basicConfig(
        level=numeric_level,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(output_dir / "copernicus_downloader.log", encoding="utf-8"),
        ],
    )


def write_summary(output_dir: Path, selected: list[Candidate]) -> None:
    summary = [
        {
            "candidate_id": candidate.candidate_id,
            "acquisition_date": candidate.acquisition_date.isoformat(),
            "candidate_type": candidate.candidate_type,
            "coverage_ratio": candidate.coverage_ratio,
            "cloud_score": candidate.cloud_score,
            "products": [
                {
                    "id": product.id,
                    "name": product.name,
                    "tile_id": product.tile_id,
                    "cloud_cover": product.cloud_cover,
                    "content_length": product.content_length,
                }
                for product in candidate.products
            ],
        }
        for candidate in selected
    ]
    (output_dir / "selected_candidates.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")


def make_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Find and download best Sentinel-2 L2A CDSE products for a bbox.")
    parser.add_argument("--username", help="CDSE username. Prefer CDSE_USERNAME_FILE for containers.")
    parser.add_argument("--password", help="CDSE password. Prefer CDSE_PASSWORD_FILE for containers.")
    parser.add_argument("--prompt-password", action="store_true", help="Prompt for password when not provided.")
    parser.add_argument("--bbox", nargs=4, type=float, required=True, metavar=("MIN_LON", "MIN_LAT", "MAX_LON", "MAX_LAT"))
    parser.add_argument("--start-date", type=parse_date, help="Search start date, YYYY-MM-DD. Default: now minus 3 years.")
    parser.add_argument("--end-date", type=parse_date, help="Search end date, YYYY-MM-DD. Default: today.")
    parser.add_argument("--count", type=int, default=1, help="Number of ranked candidates to select.")
    parser.add_argument("--output-dir", type=Path, default=Path("downloads"), help="Output directory.")
    parser.add_argument("--state-db", type=Path, help="SQLite state DB. Default: <output-dir>/state.db.")
    parser.add_argument("--min-coverage", type=float, default=0.99, help="Coverage ratio required for FULL candidates.")
    parser.add_argument("--allow-partial-coverage", dest="allow_partial_coverage", action="store_true", default=True)
    parser.add_argument("--no-allow-partial-coverage", dest="allow_partial_coverage", action="store_false")
    parser.add_argument("--stop-at", help="UTC or local ISO timestamp. Stop scheduling new downloads inside 10 minutes.")
    parser.add_argument("--concurrency", type=int, default=4, help="Concurrent downloads.")
    parser.add_argument("--page-size", type=int, default=DEFAULT_PAGE_SIZE, help="OData page size.")
    parser.add_argument("--dry-run", action="store_true", help="Search, rank, and persist state without downloading.")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    return parser


def validate_args(args: argparse.Namespace) -> None:
    if args.count < 1:
        raise ValueError("--count must be >= 1")
    if not 0 < args.min_coverage <= 1:
        raise ValueError("--min-coverage must be in (0, 1]")
    if args.concurrency < 1 or args.concurrency > 4:
        raise ValueError("--concurrency must be between 1 and 4 for CDSE general-user limits")
    if args.page_size < 1 or args.page_size > 1000:
        raise ValueError("--page-size must be between 1 and 1000")
    bbox_polygon(args.bbox)


def main(argv: list[str] | None = None) -> int:
    parser = make_arg_parser()
    args = parser.parse_args(argv)
    try:
        validate_args(args)
    except ValueError as exc:
        parser.error(str(exc))

    today = utc_now().date()
    try:
        default_start = today.replace(year=today.year - 3)
    except ValueError:
        default_start = today - dt.timedelta(days=365 * 3)
    start_date = args.start_date or default_start
    end_date = args.end_date or today
    stop_at = parse_datetime(args.stop_at)
    output_dir = args.output_dir
    state_db = args.state_db or output_dir / "state.db"
    configure_logging(output_dir, args.log_level)

    try:
        username = get_secret("CDSE_USERNAME", args.username)
        password = get_secret("CDSE_PASSWORD", args.password, prompt=args.prompt_password)
    except CredentialError as exc:
        logging.error("Invalid CDSE credential configuration: %s", exc)
        return 2
    if not username or not password:
        logging.error(
            "CDSE credentials missing. Use CDSE_USERNAME_FILE/CDSE_PASSWORD_FILE, "
            "CDSE_USERNAME/CDSE_PASSWORD, or command-line credentials."
        )
        return 2

    store = StateStore(state_db)
    try:
        auth = CdseAuth(username, password)
        auth.login()
        logging.info("CDSE authentication succeeded")
        catalogue_session = requests.Session()
        products = search_products(catalogue_session, args.bbox, start_date, end_date, args.page_size)
        deduped = deduplicate_products(products)
        logging.info("Deduplicated to %d date/tile products", len(deduped))
        candidates = build_candidates(deduped, bbox_polygon(args.bbox), args.min_coverage)
        selected = select_candidates(candidates, args.count, args.allow_partial_coverage)
        if not selected:
            logging.error("No candidate matched the requested coverage policy")
            store.save_candidates(candidates, set())
            return 1

        selected_ids = {candidate.candidate_id for candidate in selected}
        store.save_candidates(candidates, selected_ids)
        write_summary(output_dir, selected)
        for candidate in selected:
            logging.info(
                "Selected %s %s coverage=%.4f cloud=%.4f products=%d",
                candidate.candidate_id,
                candidate.candidate_type,
                candidate.coverage_ratio,
                candidate.cloud_score,
                len(candidate.products),
            )

        for candidate in selected:
            base_dir = candidate_dir(output_dir, candidate)
            for product in candidate.products:
                store.ensure_download(candidate.candidate_id, product, base_dir / product_filename(product))

        if args.dry_run:
            logging.info("Dry run complete; no downloads started")
            return 0

        futures: list[concurrent.futures.Future[None]] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.concurrency) as executor:
            for candidate in selected:
                base_dir = candidate_dir(output_dir, candidate)
                for product in candidate.products:
                    if should_stop_scheduling(stop_at):
                        logging.warning("Stop-at window reached; no new downloads will be scheduled")
                        break
                    futures.append(executor.submit(download_product, auth, store, product, base_dir / product_filename(product)))
            for future in concurrent.futures.as_completed(futures):
                future.result()
        logging.info("Completed %d downloads", len(futures))
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
