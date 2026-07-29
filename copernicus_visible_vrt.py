#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Alex Shapira
# SPDX-License-Identifier: GPL-2.0-or-later
"""Inspect Sentinel-2 L2A ZIPs, extract visible imagery, and build VRTs."""

from __future__ import annotations

import argparse
import binascii
import contextlib
import datetime as dt
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Iterator

from osgeo import gdal, osr


LOGGER = logging.getLogger("copernicus_visible_vrt")
VISIBLE_KINDS = ("TCI", "B04", "B03", "B02")
RAW_KINDS = ("B04", "B03", "B02")
SPACE_MARGIN_BYTES = 64 * 1024 * 1024
MEMBER_RE = re.compile(
    r"^(?P<safe>[^/]+\.SAFE)/GRANULE/(?P<granule>[^/]+)/IMG_DATA/R10m/"
    r"(?P<basename>T(?P<tile>\d{2}[A-Z]{3})_(?P<acquired>\d{8}T\d{6})_"
    r"(?P<kind>TCI|B02|B03|B04)_10m\.jp2)$"
)


class ProcessorError(RuntimeError):
    """Raised when downloaded products cannot be processed safely."""


@dataclass(frozen=True)
class SelectedProduct:
    cloud_cover: float
    candidate_id: str
    acquisition_date: str


@dataclass(frozen=True)
class RasterInfo:
    projection_wkt: str
    crs_id: str
    size: tuple[int, int]
    geotransform: tuple[float, ...]
    band_count: int
    data_types: tuple[str, ...]


@dataclass(frozen=True)
class Granule:
    archive: Path
    safe_name: str
    granule_name: str
    tile_id: str
    acquired_at: dt.datetime
    cloud_cover: float
    cloud_source: str
    water_percentage: float | None
    cloudy_pixel_percentage: float | None
    nodata_pixel_percentage: float | None
    members: dict[str, zipfile.ZipInfo]
    raster_info: RasterInfo

    @property
    def product_stem(self) -> str:
        return self.safe_name.removesuffix(".SAFE")


@dataclass(frozen=True)
class ExtractedGranule:
    granule: Granule
    paths: dict[str, Path]
    statuses: dict[str, str]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Inspect downloaded Sentinel-2 L2A ZIPs, extract visible JP2 images, and build VRTs."
    )
    parser.add_argument("--input-dir", type=Path, required=True, help="One downloader job directory.")
    parser.add_argument(
        "--output-dir",
        type=Path,
        help="Output directory. Default: <input-dir>/visible.",
    )
    parser.add_argument(
        "--mixed-crs",
        choices=("require-target", "web-mercator", "separate"),
        default="require-target",
        help="Policy when native product CRSs differ.",
    )
    parser.add_argument("--target-crs", help="Explicit GDAL target CRS, for example EPSG:3857.")
    parser.add_argument("--dry-run", action="store_true", help="Inspect and report without writing outputs.")
    parser.add_argument("--log-level", default="INFO", choices=("DEBUG", "INFO", "WARNING", "ERROR"))
    return parser.parse_args(argv)


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_percentage(root: ET.Element, name: str) -> float | None:
    values = [element.text for element in root.iter() if local_name(element.tag) == name]
    if not values:
        return None
    try:
        value = float(values[0])
    except (TypeError, ValueError) as exc:
        raise ProcessorError(f"{name} is not a number: {values[0]!r}") from exc
    if not 0.0 <= value <= 100.0:
        raise ProcessorError(f"{name} is outside [0, 100]: {value}")
    return value


def parse_xml_member(archive: zipfile.ZipFile, member: str) -> ET.Element:
    try:
        return ET.fromstring(archive.read(member))
    except KeyError as exc:
        raise ProcessorError(f"missing metadata member {member!r} in {archive.filename}") from exc
    except (ET.ParseError, OSError, RuntimeError, zipfile.BadZipFile) as exc:
        raise ProcessorError(f"cannot parse {member!r} in {archive.filename}: {exc}") from exc


def load_selected_products(input_dir: Path) -> dict[str, SelectedProduct]:
    summary_path = input_dir / "selected_candidates.json"
    if not summary_path.is_file():
        return {}
    try:
        payload = json.loads(summary_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ProcessorError(f"cannot read {summary_path}: {exc}") from exc
    if not isinstance(payload, list):
        raise ProcessorError(f"{summary_path} must contain a JSON array")

    selected: dict[str, SelectedProduct] = {}
    for candidate in payload:
        if not isinstance(candidate, dict) or not isinstance(candidate.get("products"), list):
            raise ProcessorError(f"{summary_path} has an invalid candidate entry")
        candidate_id = str(candidate.get("candidate_id", ""))
        acquisition_date = str(candidate.get("acquisition_date", ""))
        for product in candidate["products"]:
            if not isinstance(product, dict):
                raise ProcessorError(f"{summary_path} has an invalid product entry")
            name = product.get("name")
            cloud = product.get("cloud_cover")
            if not isinstance(name, str):
                raise ProcessorError(f"{summary_path} product is missing a name")
            try:
                cloud_value = float(cloud)
            except (TypeError, ValueError) as exc:
                raise ProcessorError(f"{summary_path} has invalid cloud_cover for {name}") from exc
            if not 0.0 <= cloud_value <= 100.0:
                raise ProcessorError(f"{summary_path} cloud_cover is outside [0, 100] for {name}")
            selected[name] = SelectedProduct(cloud_value, candidate_id, acquisition_date)
    return selected


def validate_member_name(name: str, archive_path: Path) -> None:
    member_path = PurePosixPath(name)
    if member_path.is_absolute() or ".." in member_path.parts or "\\" in name:
        raise ProcessorError(f"unsafe ZIP member {name!r} in {archive_path}")


def vsi_path(archive_path: Path, member: str) -> str:
    return f"/vsizip/{archive_path.resolve().as_posix()}/{member}"


def crs_identifier(spatial_ref: osr.SpatialReference, projection_wkt: str) -> str:
    authority_ref = spatial_ref.Clone()
    with contextlib.suppress(RuntimeError):
        authority_ref.AutoIdentifyEPSG()
    authority = authority_ref.GetAuthorityName(None)
    code = authority_ref.GetAuthorityCode(None)
    if authority and code:
        return f"{authority.upper()}:{code}"
    digest = hashlib.sha256(projection_wkt.encode("utf-8")).hexdigest()[:12]
    return f"WKT:{digest}"


def inspect_raster(archive_path: Path, member: str) -> RasterInfo:
    dataset = gdal.OpenEx(vsi_path(archive_path, member), gdal.OF_RASTER | gdal.OF_READONLY)
    if dataset is None:
        raise ProcessorError(f"GDAL cannot open {member!r} in {archive_path}")
    try:
        spatial_ref = dataset.GetSpatialRef()
        if spatial_ref is None:
            raise ProcessorError(f"raster has no CRS: {member!r} in {archive_path}")
        projection_wkt = spatial_ref.ExportToWkt()
        geotransform = dataset.GetGeoTransform(can_return_null=True)
        if geotransform is None:
            raise ProcessorError(f"raster has no geotransform: {member!r} in {archive_path}")
        return RasterInfo(
            projection_wkt=projection_wkt,
            crs_id=crs_identifier(spatial_ref, projection_wkt),
            size=(dataset.RasterXSize, dataset.RasterYSize),
            geotransform=tuple(geotransform),
            band_count=dataset.RasterCount,
            data_types=tuple(
                gdal.GetDataTypeName(dataset.GetRasterBand(index).DataType)
                for index in range(1, dataset.RasterCount + 1)
            ),
        )
    finally:
        dataset = None


def discover_archive(
    archive_path: Path,
    selected_products: dict[str, SelectedProduct],
) -> list[Granule]:
    try:
        archive = zipfile.ZipFile(archive_path)
    except (OSError, zipfile.BadZipFile) as exc:
        raise ProcessorError(f"cannot open ZIP {archive_path}: {exc}") from exc

    with archive:
        infos = archive.infolist()
        names: set[str] = set()
        for info in infos:
            validate_member_name(info.filename, archive_path)
            if info.filename in names:
                raise ProcessorError(f"duplicate ZIP member {info.filename!r} in {archive_path}")
            names.add(info.filename)

        grouped: dict[tuple[str, str], dict[str, zipfile.ZipInfo]] = {}
        group_metadata: dict[tuple[str, str], tuple[str, str, dt.datetime]] = {}
        for info in infos:
            match = MEMBER_RE.match(info.filename)
            if not match:
                continue
            key = (match.group("safe"), match.group("granule"))
            kind = match.group("kind")
            if kind in grouped.setdefault(key, {}):
                raise ProcessorError(f"duplicate {kind} image for {key[1]} in {archive_path}")
            grouped[key][kind] = info
            acquired_at = dt.datetime.strptime(match.group("acquired"), "%Y%m%dT%H%M%S").replace(
                tzinfo=dt.timezone.utc
            )
            metadata = (match.group("tile"), match.group("basename"), acquired_at)
            prior = group_metadata.get(key)
            if prior and (prior[0] != metadata[0] or prior[2] != metadata[2]):
                raise ProcessorError(f"inconsistent tile/acquisition names for {key[1]} in {archive_path}")
            group_metadata[key] = metadata

        if not grouped:
            raise ProcessorError(f"no Sentinel-2 L2A 10 m visible images found in {archive_path}")

        discovered: list[Granule] = []
        for (safe_name, granule_name), members in sorted(grouped.items()):
            missing = [kind for kind in VISIBLE_KINDS if kind not in members]
            if missing:
                raise ProcessorError(
                    f"{archive_path} granule {granule_name} is missing: {', '.join(missing)}"
                )

            tile_id, _, acquired_at = group_metadata[(safe_name, granule_name)]
            tile_metadata_name = f"{safe_name}/GRANULE/{granule_name}/MTD_TL.xml"
            tile_metadata = parse_xml_member(archive, tile_metadata_name)
            water = parse_percentage(tile_metadata, "WATER_PERCENTAGE")
            cloudy = parse_percentage(tile_metadata, "CLOUDY_PIXEL_PERCENTAGE")
            nodata = parse_percentage(tile_metadata, "NODATA_PIXEL_PERCENTAGE")

            selected = selected_products.get(safe_name)
            if selected:
                cloud_cover = selected.cloud_cover
                cloud_source = "selected_candidates.json"
            elif cloudy is not None:
                cloud_cover = cloudy
                cloud_source = "MTD_TL.xml"
            else:
                product_metadata = parse_xml_member(archive, f"{safe_name}/MTD_MSIL2A.xml")
                product_cloud = parse_percentage(product_metadata, "Cloud_Coverage_Assessment")
                if product_cloud is None:
                    raise ProcessorError(f"no cloud percentage found for {safe_name} in {archive_path}")
                cloud_cover = product_cloud
                cloud_source = "MTD_MSIL2A.xml"

            tci_info = inspect_raster(archive_path, members["TCI"].filename)
            if tci_info.band_count != 3 or tci_info.data_types != ("Byte", "Byte", "Byte"):
                raise ProcessorError(
                    f"{safe_name} TCI must be three Byte bands, found "
                    f"{tci_info.band_count} bands {tci_info.data_types}"
                )
            for kind in RAW_KINDS:
                raw_info = inspect_raster(archive_path, members[kind].filename)
                if (
                    raw_info.band_count != 1
                    or raw_info.projection_wkt != tci_info.projection_wkt
                    or raw_info.size != tci_info.size
                    or raw_info.geotransform != tci_info.geotransform
                ):
                    raise ProcessorError(f"{safe_name} {kind} is not aligned with its TCI")

            discovered.append(
                Granule(
                    archive=archive_path,
                    safe_name=safe_name,
                    granule_name=granule_name,
                    tile_id=tile_id,
                    acquired_at=acquired_at,
                    cloud_cover=cloud_cover,
                    cloud_source=cloud_source,
                    water_percentage=water,
                    cloudy_pixel_percentage=cloudy,
                    nodata_pixel_percentage=nodata,
                    members=dict(members),
                    raster_info=tci_info,
                )
            )
        return discovered


def discover_products(input_dir: Path) -> list[Granule]:
    if not input_dir.is_dir():
        raise ProcessorError(f"input directory does not exist: {input_dir}")
    selected = load_selected_products(input_dir)
    archives = sorted(path for path in input_dir.rglob("*.zip") if path.is_file())
    if not archives:
        raise ProcessorError(f"no completed .zip products found below {input_dir}")
    granules: list[Granule] = []
    for archive in archives:
        granules.extend(discover_archive(archive, selected))
    return granules


def output_path(output_dir: Path, granule: Granule, info: zipfile.ZipInfo) -> Path:
    return output_dir / "images" / granule.product_stem / PurePosixPath(info.filename).name


def validate_output_path(path: Path, output_dir: Path) -> None:
    root = output_dir.resolve()
    try:
        relative = path.relative_to(output_dir)
        path.resolve(strict=False).relative_to(root)
    except ValueError as exc:
        raise ProcessorError(f"output path escapes the output directory: {path}") from exc
    current = output_dir
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise ProcessorError(f"symbolic links are not allowed in output paths: {current}")


def crc32_file(path: Path) -> int:
    checksum = 0
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            checksum = binascii.crc32(chunk, checksum)
    return checksum & 0xFFFFFFFF


def validate_existing_outputs(granules: Iterable[Granule], output_dir: Path) -> tuple[int, int]:
    required_bytes = 0
    reusable = 0
    destinations: set[Path] = set()
    for granule in granules:
        for kind in VISIBLE_KINDS:
            info = granule.members[kind]
            destination = output_path(output_dir, granule, info)
            validate_output_path(destination, output_dir)
            if destination in destinations:
                raise ProcessorError(f"multiple archive members map to {destination}")
            destinations.add(destination)
            if not destination.exists():
                required_bytes += info.file_size
                continue
            if not destination.is_file():
                raise ProcessorError(f"existing output is not a regular file: {destination}")
            if destination.stat().st_size != info.file_size or crc32_file(destination) != info.CRC:
                raise ProcessorError(f"existing output conflicts with ZIP content: {destination}")
            reusable += 1
    return required_bytes, reusable


def nearest_existing_parent(path: Path) -> Path:
    candidate = path.resolve()
    while not candidate.exists():
        if candidate.parent == candidate:
            raise ProcessorError(f"cannot find an existing parent for {path}")
        candidate = candidate.parent
    return candidate


def validate_free_space(output_dir: Path, required_bytes: int) -> None:
    required_with_margin = required_bytes + max(SPACE_MARGIN_BYTES, required_bytes // 10)
    available = shutil.disk_usage(nearest_existing_parent(output_dir)).free
    if available < required_with_margin:
        raise ProcessorError(
            f"insufficient free space for extraction: need {required_with_margin} bytes "
            f"including margin, have {available}"
        )


def extract_member(
    archive: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    destination: Path,
) -> str:
    if destination.exists():
        return "reused"
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=f".{destination.name}.",
            suffix=".tmp",
            dir=destination.parent,
            delete=False,
        ) as output:
            temporary = Path(output.name)
            checksum = 0
            written = 0
            with archive.open(info, "r") as source:
                while chunk := source.read(1024 * 1024):
                    output.write(chunk)
                    checksum = binascii.crc32(chunk, checksum)
                    written += len(chunk)
            output.flush()
            os.fsync(output.fileno())
        if written != info.file_size or checksum & 0xFFFFFFFF != info.CRC:
            raise ProcessorError(f"extracted content failed size/CRC validation: {info.filename}")
        os.replace(temporary, destination)
        temporary = None
        return "extracted"
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def extract_granules(granules: Iterable[Granule], output_dir: Path) -> list[ExtractedGranule]:
    extracted: list[ExtractedGranule] = []
    for granule in granules:
        paths: dict[str, Path] = {}
        statuses: dict[str, str] = {}
        try:
            archive = zipfile.ZipFile(granule.archive)
        except (OSError, zipfile.BadZipFile) as exc:
            raise ProcessorError(f"cannot reopen ZIP {granule.archive}: {exc}") from exc
        with archive:
            for kind in VISIBLE_KINDS:
                info = granule.members[kind]
                destination = output_path(output_dir, granule, info)
                statuses[kind] = extract_member(archive, info, destination)
                paths[kind] = destination
        extracted.append(ExtractedGranule(granule, paths, statuses))
    return extracted


def source_priority(granule: Granule) -> tuple[float, dt.datetime, str, str]:
    # GDAL gives later VRT sources priority, so cloudier/older inputs sort first.
    return (-granule.cloud_cover, granule.acquired_at, granule.safe_name, granule.granule_name)


def safe_crs_suffix(crs_id: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", crs_id.lower()).strip("_")


def validate_target_crs(target_crs: str) -> str:
    spatial_ref = osr.SpatialReference()
    if spatial_ref.SetFromUserInput(target_crs) != 0:
        raise ProcessorError(f"GDAL does not recognize target CRS: {target_crs}")
    return spatial_ref.ExportToWkt()


def plan_groups(
    granules: list[Granule],
    mixed_crs: str,
    target_crs: str | None,
) -> list[tuple[str | None, str | None, list[Granule]]]:
    by_crs: dict[str, list[Granule]] = {}
    for granule in granules:
        by_crs.setdefault(granule.raster_info.crs_id, []).append(granule)

    if mixed_crs == "separate" and target_crs:
        raise ProcessorError("--target-crs cannot be combined with --mixed-crs separate")
    if target_crs:
        validate_target_crs(target_crs)
        return [(None, target_crs, sorted(granules, key=source_priority))]
    if len(by_crs) == 1:
        only_crs = next(iter(by_crs))
        suffix = safe_crs_suffix(only_crs) if mixed_crs == "separate" else None
        return [(suffix, None, sorted(granules, key=source_priority))]
    if mixed_crs == "require-target":
        raise ProcessorError(
            "mixed native CRSs require --target-crs or another --mixed-crs policy: "
            + ", ".join(sorted(by_crs))
        )
    if mixed_crs == "web-mercator":
        return [(None, "EPSG:3857", sorted(granules, key=source_priority))]
    return [
        (safe_crs_suffix(crs), None, sorted(items, key=source_priority))
        for crs, items in sorted(by_crs.items())
    ]


@contextlib.contextmanager
def working_directory(path: Path) -> Iterator[None]:
    prior = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(prior)


def atomic_vrt(
    destination: Path,
    sources: list[Path],
    *,
    output_dir: Path,
    target_crs: str | None = None,
    separate: bool = False,
    color_interpretations: tuple[int, ...] | None = None,
) -> None:
    validate_output_path(destination, output_dir)
    destination.parent.mkdir(parents=True, exist_ok=True)
    relative_sources = [os.path.relpath(source, destination.parent) for source in sources]
    temporary = destination.parent / f".{destination.name}.{os.getpid()}.tmp.vrt"
    temporary.unlink(missing_ok=True)
    try:
        with working_directory(destination.parent):
            if target_crs:
                if separate:
                    raise ProcessorError("internal error: reprojection and band stacking must be separate steps")
                if len(relative_sources) != 1:
                    raise ProcessorError("internal error: a warped VRT must have exactly one source")
                dataset = gdal.Warp(
                    temporary.name,
                    relative_sources,
                    options=gdal.WarpOptions(
                        format="VRT",
                        dstSRS=target_crs,
                        srcNodata=0,
                        dstNodata=0,
                        resampleAlg=gdal.GRA_Bilinear,
                    ),
                )
            else:
                dataset = gdal.BuildVRT(
                    temporary.name,
                    relative_sources,
                    options=gdal.BuildVRTOptions(
                        separate=separate,
                        srcNodata=0,
                        VRTNodata=0,
                        resolution="highest",
                    ),
                )
            if dataset is None:
                raise ProcessorError(f"GDAL failed to create {destination}")
            if color_interpretations:
                if dataset.RasterCount != len(color_interpretations):
                    raise ProcessorError(f"unexpected band count while creating {destination}")
                for index, interpretation in enumerate(color_interpretations, start=1):
                    dataset.GetRasterBand(index).SetColorInterpretation(interpretation)
            dataset.FlushCache()
            dataset = None

            validation = gdal.OpenEx(temporary.name, gdal.OF_RASTER | gdal.OF_READONLY)
            if validation is None:
                raise ProcessorError(f"GDAL cannot reopen generated VRT {destination}")
            validation = None
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def mosaic_vrt(
    destination: Path,
    sources: list[Path],
    target_crs: str | None,
    output_dir: Path,
) -> None:
    if not target_crs:
        atomic_vrt(destination, sources, output_dir=output_dir)
        return

    warped_dir = destination.parent / ".warped" / destination.stem
    warped_sources: list[Path] = []
    for index, source in enumerate(sources, start=1):
        safe_stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", source.stem)
        warped = warped_dir / f"{index:04d}_{safe_stem}.vrt"
        atomic_vrt(warped, [source], output_dir=output_dir, target_crs=target_crs)
        warped_sources.append(warped)
    atomic_vrt(destination, warped_sources, output_dir=output_dir)


def vrt_name(stem: str, suffix: str | None) -> str:
    return f"{stem}_{suffix}.vrt" if suffix else f"{stem}.vrt"


def build_vrts(
    extracted: list[ExtractedGranule],
    output_dir: Path,
    mixed_crs: str,
    target_crs: str | None,
) -> list[Path]:
    by_identity = {
        (item.granule.archive, item.granule.safe_name, item.granule.granule_name): item
        for item in extracted
    }
    groups = plan_groups([item.granule for item in extracted], mixed_crs, target_crs)
    outputs: list[Path] = []
    vrt_dir = output_dir / "vrt"
    for suffix, group_target, ordered_granules in groups:
        ordered = [
            by_identity[(granule.archive, granule.safe_name, granule.granule_name)]
            for granule in ordered_granules
        ]
        tci = vrt_dir / vrt_name("tci_all_dates", suffix)
        mosaic_vrt(tci, [item.paths["TCI"] for item in ordered], group_target, output_dir)
        outputs.append(tci)

        band_vrts: list[Path] = []
        for kind in RAW_KINDS:
            band = vrt_dir / vrt_name(f"raw_{kind.lower()}_all_dates", suffix)
            mosaic_vrt(band, [item.paths[kind] for item in ordered], group_target, output_dir)
            band_vrts.append(band)
            outputs.append(band)
        rgb = vrt_dir / vrt_name("raw_rgb_all_dates", suffix)
        atomic_vrt(
            rgb,
            band_vrts,
            output_dir=output_dir,
            separate=True,
            color_interpretations=(gdal.GCI_RedBand, gdal.GCI_GreenBand, gdal.GCI_BlueBand),
        )
        outputs.append(rgb)
    return outputs


def relative_to(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def inventory_payload(
    granules: list[Granule],
    output_dir: Path,
    required_bytes: int,
    reusable_count: int,
    mixed_crs: str,
    target_crs: str | None,
    extracted: list[ExtractedGranule] | None = None,
    vrt_outputs: list[Path] | None = None,
) -> dict[str, Any]:
    extracted_map = {
        (item.granule.archive, item.granule.safe_name, item.granule.granule_name): item
        for item in extracted or []
    }
    records: list[dict[str, Any]] = []
    for granule in sorted(granules, key=source_priority):
        item = extracted_map.get((granule.archive, granule.safe_name, granule.granule_name))
        images = {}
        for kind in VISIBLE_KINDS:
            info = granule.members[kind]
            image: dict[str, Any] = {
                "archive_member": info.filename,
                "size": info.file_size,
                "crc32": f"{info.CRC:08x}",
            }
            if item:
                image["output"] = relative_to(item.paths[kind], output_dir)
                image["status"] = item.statuses[kind]
            images[kind] = image
        records.append(
            {
                "archive": str(granule.archive.resolve()),
                "safe_name": granule.safe_name,
                "granule": granule.granule_name,
                "tile_id": granule.tile_id,
                "acquired_at": granule.acquired_at.isoformat(),
                "cloud_cover": granule.cloud_cover,
                "cloud_source": granule.cloud_source,
                "water_percentage": granule.water_percentage,
                "cloudy_pixel_percentage": granule.cloudy_pixel_percentage,
                "nodata_pixel_percentage": granule.nodata_pixel_percentage,
                "crs": granule.raster_info.crs_id,
                "raster_size": list(granule.raster_info.size),
                "geotransform": list(granule.raster_info.geotransform),
                "images": images,
            }
        )
    return {
        "schema_version": 1,
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "mixed_crs_policy": mixed_crs,
        "target_crs": target_crs,
        "summary": {
            "archive_count": len({granule.archive for granule in granules}),
            "granule_count": len(granules),
            "native_crs": sorted({granule.raster_info.crs_id for granule in granules}),
            "bytes_to_extract": required_bytes,
            "reusable_image_count": reusable_count,
        },
        "granules_in_vrt_priority_order": records,
        "vrt_outputs": [relative_to(path, output_dir) for path in vrt_outputs or []],
    }


def atomic_write_json(path: Path, payload: dict[str, Any], output_dir: Path) -> None:
    validate_output_path(path, output_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix=f".{path.name}.",
            suffix=".tmp",
            dir=path.parent,
            delete=False,
        ) as output:
            temporary = Path(output.name)
            json.dump(payload, output, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def run(args: argparse.Namespace) -> dict[str, Any]:
    gdal.UseExceptions()
    input_dir = args.input_dir.resolve()
    output_dir = (args.output_dir or input_dir / "visible").resolve()
    granules = discover_products(input_dir)
    required_bytes, reusable_count = validate_existing_outputs(granules, output_dir)
    plan_groups(granules, args.mixed_crs, args.target_crs)
    payload = inventory_payload(
        granules,
        output_dir,
        required_bytes,
        reusable_count,
        args.mixed_crs,
        args.target_crs,
    )
    if args.dry_run:
        return payload

    validate_free_space(output_dir, required_bytes)
    extracted = extract_granules(granules, output_dir)
    vrt_outputs = build_vrts(extracted, output_dir, args.mixed_crs, args.target_crs)
    payload = inventory_payload(
        granules,
        output_dir,
        required_bytes,
        reusable_count,
        args.mixed_crs,
        args.target_crs,
        extracted,
        vrt_outputs,
    )
    atomic_write_json(output_dir / "inventory.json", payload, output_dir)
    return payload


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        payload = run(args)
    except (ProcessorError, OSError, RuntimeError, zipfile.BadZipFile) as exc:
        LOGGER.error("%s", exc)
        return 1
    if args.dry_run:
        json.dump(payload, sys.stdout, indent=2)
        sys.stdout.write("\n")
    else:
        summary = payload["summary"]
        LOGGER.info(
            "processed %d archive(s), %d granule(s); inventory: %s",
            summary["archive_count"],
            summary["granule_count"],
            (args.output_dir or args.input_dir / "visible") / "inventory.json",
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
