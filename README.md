<!--
SPDX-FileCopyrightText: 2026 Alex Shapira
SPDX-License-Identifier: GPL-2.0-or-later
-->

# Copernicus Sentinel-2 Best-Coverage Downloader

[![License: GPL-2.0-or-later](https://img.shields.io/badge/License-GPL--2.0--or--later-blue.svg)](LICENSE)

## Production run manuals

- [RHEL 10: rootless Podman production manual](docs/PRODUCTION_RHEL10.md)
- [Windows 11: Podman Desktop production manual](docs/PRODUCTION_WINDOWS11.md)

A command-line application that searches the
[Copernicus Data Space Ecosystem (CDSE)](https://dataspace.copernicus.eu/),
ranks Sentinel-2 Level-2A acquisition dates by area coverage and cloud
metadata, and downloads the original product ZIP files.

The supported deployment is a hardened, rootless Podman container on:

- RHEL 10 with Podman 5 or newer;
- Podman Desktop on x86-64 Windows 11.

The same OCI `Dockerfile` is built with Docker Buildx in GitHub Actions and
published to:

```text
ghcr.io/ashapira/copernicus-downloader
```

Docker Compose is intentionally not part of the deployment. Local and
production operation use native Podman secrets and the supplied Bash or
PowerShell launcher.

## What the downloader does

- Searches the CDSE OData catalogue for Sentinel-2 `S2MSI2A` products.
- Accepts a rectangular WGS84 longitude/latitude bounding box.
- Splits multi-year searches into one catalogue interval per calendar year.
- Deduplicates repeated publications for each acquisition date and tile.
- Unions tile footprints and measures how much of the requested box they cover.
- Prefers acquisition dates that reach a configurable full-coverage threshold.
- Uses catalogue `cloudCover` metadata to rank otherwise suitable dates.
- Downloads every tile needed for each selected acquisition date.
- Supports up to four concurrent product transfers.
- Retains partial files and attempts HTTP range resume on the next run.
- Writes a JSON selection summary, SQLite operational state, and a run log.

The downloader retrieves complete `.SAFE` products packaged by CDSE as ZIP
files. The downloader itself does not extract, crop, mosaic, reproject, or
analyze raster bands. The independent `copernicus_visible_vrt.py` processor can
inspect completed downloads, selectively extract visible imagery, and create
GDAL Virtual Raster (VRT) mosaics. Both applications use the same reproducible
QGIS base image.

## How best coverage is selected

```mermaid
flowchart TD
    A["Search Sentinel-2 L2A products intersecting the bounding box"] --> B["Discard incomplete catalogue records"]
    B --> C["Keep the best publication for each date and tile"]
    C --> D["Group retained tiles by UTC acquisition date"]
    D --> E["Union footprints and measure bounding-box coverage"]
    E --> F["Classify the date as FULL or PARTIAL"]
    F --> G["Rank by class, cloud score, coverage, and recency"]
    G --> H["Select the requested number of dates"]
    H --> I["Download every tile for each selected date"]
```

For each acquisition date:

- `coverage_ratio` is the intersection area of the requested bounding box and
  the union of all retained tile footprints, divided by bounding-box area;
- the candidate is `FULL` when `coverage_ratio >= --min-coverage`; the default
  is `0.99`;
- `cloud_score` is the maximum `cloudCover` among its required products, so the
  cloudiest required tile determines the score.

Candidates are sorted by:

1. `FULL` before `PARTIAL`;
2. lower cloud score;
3. higher coverage ratio;
4. newer acquisition date.

For repeated publications of one date/tile pair, the lowest-cloud product is
retained. A cloud-score tie is resolved in favor of the latest publication.
If any `FULL` candidate exists, selection never fills unused `--count` slots
with `PARTIAL` candidates.

> [!IMPORTANT]
> Selection is footprint- and product-metadata-based. It does not inspect
> per-pixel cloud masks. “Best” means best according to the rules above.

## Prerequisites

You need:

- a [registered CDSE account](https://documentation.dataspace.copernicus.eu/Registration.html);
- rootless Podman 5 or newer;
- an x86-64/amd64 machine;
- network access to the CDSE identity, catalogue, and download services;
- enough disk space for complete Sentinel-2 products;
- Bash on RHEL, or PowerShell on Windows.

The pinned `docker.io/qgis/qgis:4.2.0-trixie` base image currently publishes an
amd64 image only. ARM64 is not supported by this repository.

Verify RHEL:

```sh
podman version
podman info --format '{{.Host.Security.Rootless}} {{.Host.Arch}}'
```

The second command must report `true` and `amd64` or `x86_64`.

On Windows, install Podman Desktop, initialize and start its Podman machine,
then verify from PowerShell:

```powershell
podman version
podman machine list
podman info --format "{{.Host.Security.Rootless}} {{.Host.Arch}}"
```

## Quick start on RHEL 10

### 1. Prepare credential files

Existing credential files can be reused. To create them without placing the
password in shell history:

```sh
mkdir -p .secrets downloads
printf '%s' 'your-cdse-email@example.com' >.secrets/cdse_username
read -r -s -p 'CDSE password: ' CDSE_PASSWORD_INPUT
printf '\n'
printf '%s' "${CDSE_PASSWORD_INPUT}" >.secrets/cdse_password
unset CDSE_PASSWORD_INPUT
chmod 600 .secrets/cdse_username .secrets/cdse_password
```

`.secrets/`, `.podman/`, and `downloads/` are excluded from Git and the
container build context.

### 2. Import native Podman secrets

```sh
./scripts/podman.sh setup-secrets
```

This creates or replaces:

```text
copernicus-downloader-cdse-username
copernicus-downloader-cdse-password
```

Podman stores the values in its rootless secret store. The container receives
read-only secret mounts, not credential environment values.

To import files from other paths:

```sh
./scripts/podman.sh setup-secrets /secure/cdse-user /secure/cdse-password
```

### 3. Build and verify

```sh
./scripts/podman.sh build
./scripts/podman.sh verify
./scripts/podman.sh test
```

`verify` checks the fixed UID/GID, secret modes, writable output mount, and
read-only application filesystem.

### 4. Preview a selection

```sh
./scripts/podman.sh run \
  --bbox 34.70 31.90 35.00 32.20 \
  --start-date 2026-07-01 \
  --end-date 2026-07-26 \
  --dry-run
```

The launcher forces `--output-dir /downloads`, mapped to the repository
`downloads/` directory by default.

### 5. Download the selected product

Run the same request without `--dry-run`:

```sh
./scripts/podman.sh run \
  --bbox 34.70 31.90 35.00 32.20 \
  --start-date 2026-07-01 \
  --end-date 2026-07-26
```

## Quick start on Windows 11

Run these commands in PowerShell from the repository directory:

```powershell
New-Item -ItemType Directory -Force .secrets, downloads | Out-Null
Set-Content -NoNewline .secrets\cdse_username "your-cdse-email@example.com"
$Credential = Get-Credential -UserName "your-cdse-email@example.com" -Message "CDSE credentials"
$Pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($Credential.Password)
try {
    [IO.File]::WriteAllText(
        (Join-Path $PWD ".secrets\cdse_password"),
        [Runtime.InteropServices.Marshal]::PtrToStringBSTR($Pointer)
    )
} finally {
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($Pointer)
    Remove-Variable Credential, Pointer
}

.\scripts\podman.ps1 setup-secrets
.\scripts\podman.ps1 build
.\scripts\podman.ps1 verify
.\scripts\podman.ps1 test
```

Preview:

```powershell
.\scripts\podman.ps1 run `
  --bbox 34.70 31.90 35.00 32.20 `
  --start-date 2026-07-01 `
  --end-date 2026-07-26 `
  --dry-run
```

Podman Desktop handles the Windows bind mount. The PowerShell launcher does not
add the Linux-specific `:Z` SELinux relabel option.

## Launcher command reference

Both launchers expose the same interface:

| Command | Behavior |
| --- | --- |
| `build` | Builds `localhost/copernicus-downloader:dev` from the runtime target. |
| `setup-secrets [USER_FILE] [PASSWORD_FILE]` | Creates or rotates the two Podman secrets without displaying values. |
| `verify` | Checks rootless prerequisites and hardened runtime behavior. |
| `test` | Builds the test target and runs the complete unit suite in a hardened container. |
| `run APP_ARGS...` | Runs the local development image with the output bind mount and secrets. |
| `process PROCESSOR_ARGS...` | Runs the independent visible-image/VRT processor without CDSE secrets. |
| `promote VERSION` | Pulls `vMAJOR.MINOR.PATCH`, validates labels, resolves the registry digest, and saves an immutable image reference. |
| `run-production APP_ARGS...` | Runs only the saved digest-qualified production image. |
| `process-production PROCESSOR_ARGS...` | Processes completed products with the saved digest-qualified image. |
| `help` | Displays launcher help. |

Launcher configuration:

| Environment variable | Default |
| --- | --- |
| `COPERNICUS_DOWNLOADS_DIR` | Repository `downloads/` |
| `COPERNICUS_IMAGE` | `localhost/copernicus-downloader:dev` |
| `COPERNICUS_TEST_IMAGE` | `localhost/copernicus-downloader:test` |
| `COPERNICUS_REGISTRY_IMAGE` | `ghcr.io/ashapira/copernicus-downloader` |

The Linux launcher adds `:Z` to the output bind mount for SELinux. To keep data
elsewhere:

```sh
export COPERNICUS_DOWNLOADS_DIR=/data/copernicus/job-42
./scripts/podman.sh run --bbox 34.70 31.90 35.00 32.20 --dry-run
```

## Native Python development

Containerized execution is the supported production path. For development:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

Set file-based credentials:

```sh
export CDSE_USERNAME_FILE="$PWD/.secrets/cdse_username"
export CDSE_PASSWORD_FILE="$PWD/.secrets/cdse_password"
```

Run:

```sh
python copernicus_downloader.py \
  --bbox 34.70 31.90 35.00 32.20 \
  --start-date 2026-07-01 \
  --end-date 2026-07-26 \
  --dry-run
```

Runtime dependencies are:

- `requests` for authentication, catalogue queries, and streaming downloads;
- `shapely` for footprint operations and coverage calculations;
- `tqdm` for transfer progress.

## Application examples

### Default three-year search

When dates are omitted, the end date is the current UTC date and the start date
is three years earlier:

```sh
./scripts/podman.sh run --bbox 34.70 31.90 35.00 32.20
```

### Require 99.5% coverage

```sh
./scripts/podman.sh run \
  --bbox 34.70 31.90 35.00 32.20 \
  --start-date 2026-01-01 \
  --end-date 2026-07-26 \
  --min-coverage 0.995 \
  --no-allow-partial-coverage
```

### Select multiple acquisition dates

```sh
./scripts/podman.sh run \
  --bbox 34.70 31.90 35.00 32.20 \
  --count 3 \
  --concurrency 4
```

`--count` means acquisition-date candidates, not ZIP count. A candidate can
contain several tiles.

### Stop scheduling near a deadline

```sh
./scripts/podman.sh run \
  --bbox 34.70 31.90 35.00 32.20 \
  --stop-at 2026-07-27T22:00:00+03:00
```

When ten minutes or less remain, the application submits no additional
downloads. Already submitted transfers finish; this is not a hard shutdown
timer.

## Application command-line reference

```text
copernicus_downloader.py --bbox MIN_LON MIN_LAT MAX_LON MAX_LAT [options]
```

| Option | Default | Description |
| --- | --- | --- |
| `--bbox MIN_LON MIN_LAT MAX_LON MAX_LAT` | Required | WGS84 bounding box in longitude/latitude order. |
| `--start-date YYYY-MM-DD` | UTC today minus 3 years | Inclusive search start. |
| `--end-date YYYY-MM-DD` | Current UTC date | Inclusive search end. |
| `--count N` | `1` | Maximum selected acquisition-date candidates. |
| `--min-coverage RATIO` | `0.99` | Threshold for `FULL`, in `(0, 1]`. |
| `--allow-partial-coverage` | Enabled | Use `PARTIAL` only when no `FULL` candidate exists. |
| `--no-allow-partial-coverage` | — | Fail when no `FULL` candidate exists. |
| `--output-dir PATH` | `downloads` | ZIP, summary, state, and log destination. The Podman launchers force `/downloads`. |
| `--state-db PATH` | `<output-dir>/state.db` | SQLite state path. |
| `--concurrency N` | `4` | Concurrent downloads, from 1 through 4. |
| `--page-size N` | `100` | OData page size, from 1 through 1000. |
| `--stop-at TIMESTAMP` | None | Stop new scheduling inside the ten-minute guard. |
| `--dry-run` | Disabled | Authenticate, search, rank, and persist metadata without products. |
| `--log-level LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, or `ERROR`. |
| `--username VALUE` | None | Legacy direct username input; prefer a file. |
| `--password VALUE` | None | Legacy direct password input; avoid shell exposure. |
| `--prompt-password` | Disabled | Prompt only when no other password source exists. |

## Visible-image extraction and VRT mosaics

The independent processor scans one completed downloader job, extracts only
the 10 m true-colour image (`TCI`) and visible reflectance bands (`B04`,
`B03`, and `B02`), and builds:

```text
visible/
├── images/<product>/*.jp2
├── inventory.json
└── vrt/
    ├── tci_all_dates.vrt
    ├── raw_b04_all_dates.vrt
    ├── raw_b03_all_dates.vrt
    ├── raw_b02_all_dates.vrt
    └── raw_rgb_all_dates.vrt
```

The TCI VRT is an 8-bit display-ready RGB mosaic. The raw RGB VRT preserves
the original reflectance values and stacks B04/B03/B02 as red/green/blue. VRT
source paths are relative, so move or copy the complete `visible/` tree rather
than an individual VRT.

Set the downloads directory to one logical job. Processing does not need CDSE
credentials:

```sh
export COPERNICUS_DOWNLOADS_DIR="$PWD/downloads/job-42"
./scripts/podman.sh build
./scripts/podman.sh process --dry-run
./scripts/podman.sh process
```

On Windows:

```powershell
$env:COPERNICUS_DOWNLOADS_DIR = "D:\Copernicus\job-42"
.\scripts\podman.ps1 build
.\scripts\podman.ps1 process --dry-run
.\scripts\podman.ps1 process
```

The processor validates ZIP paths, required members, raster alignment,
metadata, existing output CRCs, and free space before extraction. Matching
images are reused on rerun; unexpected existing content is never overwritten.
`inventory.json` records cloud, water, cloud-pixel, nodata-pixel, CRS, raster,
and extraction details. Lowest product cloud cover has priority where dates
overlap; ties prefer the newest acquisition.

Sentinel products can cross UTM zones. Choose one policy:

| Option | Behavior |
| --- | --- |
| `--mixed-crs require-target` | Default. Fail on mixed CRSs unless `--target-crs CRS` is supplied. |
| `--mixed-crs web-mercator` | Create one virtually reprojected EPSG:3857 mosaic. |
| `--mixed-crs separate` | Create one native VRT set per CRS. Cannot be combined with `--target-crs`. |

An explicit target can also reproject a single-CRS job:

```sh
./scripts/podman.sh process --target-crs EPSG:3857
```

Direct native-Python execution additionally requires the GDAL Python bindings
and JP2OpenJPEG driver supplied by the pinned QGIS image:

```text
copernicus_visible_vrt.py --input-dir PATH [options]
```

| Option | Default | Description |
| --- | --- | --- |
| `--input-dir PATH` | Required | One downloader job containing completed ZIPs. |
| `--output-dir PATH` | `<input-dir>/visible` | Extracted images, VRTs, and inventory destination. |
| `--mixed-crs POLICY` | `require-target` | `require-target`, `web-mercator`, or `separate`. |
| `--target-crs CRS` | None | GDAL target CRS such as `EPSG:3857`. |
| `--dry-run` | Disabled | Print discovery, CRS, and space results without writing. |
| `--log-level LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, or `ERROR`. |

## Credentials and security

Username and password are resolved independently. Each must come from exactly
one source:

| Method | Username | Password | Guidance |
| --- | --- | --- | --- |
| Secret file | `CDSE_USERNAME_FILE` | `CDSE_PASSWORD_FILE` | Container default and recommended native method. |
| Environment value | `CDSE_USERNAME` | `CDSE_PASSWORD` | Retained for compatibility; can be exposed by inspection. |
| Command line | `--username` | `--password` | Retained for compatibility; avoid passwords in history/process listings. |
| Interactive prompt | — | `--prompt-password` | Attached native runs only. |

Conflicting sources are rejected. Secret files must be readable UTF-8 and
non-empty. One trailing LF or CRLF is removed; other content is preserved.

The Podman launchers mount native secrets at:

```text
/run/secrets/cdse_username
/run/secrets/cdse_password
```

Both are presented to UID/GID 10001 with mode `0400`. Only their paths enter the
container environment:

```text
CDSE_USERNAME_FILE=/run/secrets/cdse_username
CDSE_PASSWORD_FILE=/run/secrets/cdse_password
```

Never add credential values to container `ARG`, `ENV`, image layers, GitHub
Actions, issue reports, logs, or support commands. The launchers do not access
browser or Chrome password stores.

Rotate credentials by updating the protected source files and rerunning
`setup-secrets`. Existing containers are one-shot `--rm` processes, so the next
run receives the replacement secrets.

## Runtime hardening

Every downloader and processor invocation uses:

- rootless Podman;
- fixed container UID/GID 10001;
- `keep-id:uid=10001,gid=10001` user namespace mapping;
- read-only root filesystem;
- writable 64 MiB `/tmp` tmpfs with `noexec` and `nosuid`;
- all Linux capabilities dropped;
- `no-new-privileges`;
- one writable `/downloads` bind mount.

Downloader `run`, `run-production`, and `verify` additionally mount the two
read-only native Podman secrets. Processor commands do not mount credentials.

The Linux launcher uses SELinux `:Z`. The Windows launcher intentionally omits
relabeling. The image never includes CDSE credentials.

## Outputs, state, and resume behavior

A single-product result contains:

```text
downloads/
├── S2B_MSIL2A_..._T36SXA_....zip
├── copernicus_downloader.log
├── selected_candidates.json
└── state.db
```

Multi-tile candidates place ZIPs below `candidate_NNN/`.

`selected_candidates.json` records the selected date, coverage class and ratio,
cloud score, product IDs, names, tiles, cloud values, and expected sizes.

SQLite tables:

- `candidates`: ranks, dates, coverage, cloud score, type, selection state, and
  product count;
- `downloads`: product identity, status, byte counts, path, resume support,
  error, and last update.

Download states are `PENDING`, `RUNNING`, `COMPLETE`, and `FAILED`.

Transfers write `<product>.zip.part`. On rerun:

1. an existing partial file triggers `Range: bytes=<size>-`;
2. HTTP `206` appends;
3. HTTP `200` means resume was ignored, so partial data is removed and the
   download restarts;
4. completion atomically renames `.part` to `.zip`.

An existing complete ZIP is not a cache hit and can be replaced by a matching
rerun. Use separate output directories for unrelated queries; candidate IDs and
the SQLite tables are operational state, not append-only history.

## Immutable production images

GitHub Actions builds and tests pull requests without publishing. A push to
`main` publishes:

```text
ghcr.io/ashapira/copernicus-downloader:main
ghcr.io/ashapira/copernicus-downloader:sha-<40-character-commit>
```

Pushing `v0.1.0` publishes:

```text
v0.1.0
0.1.0
0.1
0
latest
sha-<40-character-commit>
```

Release images include OCI labels, an SBOM, BuildKit provenance, and a GitHub
artifact attestation. Workflow actions are pinned to full commits and
Dependabot checks them weekly. CDSE credentials are never required in CI.

Mutable tags are discovery aliases, not production identities. Promote a
release on each target machine:

```sh
./scripts/podman.sh promote v0.1.0
```

The command validates the GPL, source, and revision labels; resolves the
top-level OCI index digest when the release carries SBOM/provenance
attestations (falling back to the image-manifest digest for a single-manifest
image); and saves a reference such as:

```text
ghcr.io/ashapira/copernicus-downloader@sha256:<64-hex-digest>
```

The ignored `.podman/production-image` file contains only that public image
reference. Production refuses tags:

```sh
./scripts/podman.sh run-production \
  --bbox 34.70 31.90 35.00 32.20 \
  --start-date 2026-07-01 \
  --end-date 2026-07-26
```

Equivalent PowerShell:

```powershell
.\scripts\podman.ps1 promote v0.1.0
.\scripts\podman.ps1 run-production `
  --bbox 34.70 31.90 35.00 32.20 `
  --start-date 2026-07-01 `
  --end-date 2026-07-26
```

## Release process

1. Ensure `main` is clean and all local acceptance tests pass.
2. Push `main` and wait for the `main` image workflow.
3. Create and push an annotated SemVer tag:

   ```sh
   git tag -a v0.1.0 -m "Copernicus Downloader v0.1.0"
   git push origin v0.1.0
   ```

4. Wait for the release-tag image and record its digest.
5. Create a source archive from the exact tag, a SHA-256 checksum, and a GitHub
   release that states the image digest and `GPL-2.0-or-later` license.
6. For the first publication, set the GHCR package visibility to public in the
   GitHub package settings and verify an unauthenticated pull.
7. Promote the version on production machines; execute only by digest.

GitHub automatically provides tag source archives. A release-specific archive
can also be generated reproducibly with:

```sh
git archive \
  --format=tar.gz \
  --prefix=copernicus-downloader-0.1.0/ \
  --output=copernicus-downloader-0.1.0.tar.gz \
  v0.1.0
sha256sum copernicus-downloader-0.1.0.tar.gz
```

The tagged repository contains the `Dockerfile`, launcher scripts, requirements,
tests, license, notices, and workflow needed to rebuild the application layer.

## Testing

Native unit tests:

```sh
python -m unittest discover -s tests -v
```

Supported container tests:

```sh
./scripts/podman.sh test
./scripts/podman.sh verify
```

The unit suite covers credential resolution and failures, date partitioning,
live-shaped metadata parsing, deduplication, candidate ranking, token expiry,
SQLite state, and range-restart behavior. Network calls are mocked.

An authenticated acceptance dry run should validate current CDSE behavior:

```sh
./scripts/podman.sh run \
  --bbox 34.70 31.90 35.00 32.20 \
  --start-date 2026-07-01 \
  --end-date 2026-07-26 \
  --dry-run
```

For a real download, verify:

```sh
find downloads -name '*.part' -print
sqlite3 downloads/state.db \
  "SELECT product_name,status,downloaded_bytes,expected_bytes FROM downloads;"
python -m zipfile -t downloads/*.zip
```

No `.part` output, a `COMPLETE` SQLite row, matching byte counts, correct JSON
metadata, and a successful ZIP test form the product acceptance gate.

## Troubleshooting

### Missing Podman secret

Run:

```sh
./scripts/podman.sh setup-secrets
podman secret ls
```

Secret listings show names and metadata, not values.

### Conflicting credential sources

The image config supplies only `_FILE` paths. If extra variables were injected
manually, remove `CDSE_USERNAME`, `CDSE_PASSWORD`, or duplicate `_FILE` values.

### Authentication failure

- Confirm the account can sign in to CDSE.
- Confirm the username is the account email.
- Check for accidental spaces in the original secret file.
- Rotate both Podman secrets after changing the account password.
- The application supports username/password token exchange, not browser,
  device-code, or explicit OTP authentication.

### Permission denied for downloads

Use the launcher rather than constructing an incomplete `podman run` command:

```sh
./scripts/podman.sh verify
```

On RHEL, confirm the target filesystem supports the rootless user mapping and
SELinux relabel. On Windows, confirm the directory is shared with the Podman
machine.

### Base image cannot be resolved

The `Dockerfile` uses the fully qualified
`docker.io/qgis/qgis:4.2.0-trixie` name. Check registry access, proxy settings,
Podman machine state, and free image storage.

### No full-coverage candidate

Expand the date range, lower `--min-coverage`, or allow partial coverage. Check
longitude/latitude ordering and inspect `selected_candidates.json` or
`state.db`.

### Catalogue `$skip` warning

CDSE pagination stops after the 10,000 `$skip` ceiling for a calendar-year
interval. Reduce the geographic or date range.

### Download restarts

CDSE returned HTTP `200` instead of `206` for a range request. The downloader
records that resume was unsupported and safely starts from byte zero.

## Repository layout

```text
.
├── .github/
│   ├── dependabot.yml
│   └── workflows/container.yml
├── docs/
│   ├── PRODUCTION_RHEL10.md
│   └── PRODUCTION_WINDOWS11.md
├── scripts/
│   ├── podman.ps1
│   └── podman.sh
├── tests/
│   ├── test_copernicus_downloader.py
│   └── test_copernicus_visible_vrt.py
├── .containerignore
├── Dockerfile
├── LICENSE
├── README.md
├── THIRD_PARTY_NOTICES.md
├── copernicus_downloader.py
├── copernicus_visible_vrt.py
└── requirements.txt
```

## Known limitations

- Only rectangular WGS84 boxes are accepted; arbitrary polygons and
  antimeridian-crossing boxes are unsupported.
- Coverage uses planar longitude/latitude Shapely area, not a geodesic or
  equal-area projection.
- Cloud ranking uses product-level metadata rather than AOI pixel masks.
- The code does not solve a minimum-tile set-cover problem.
- The catalogue `Online` flag is parsed but does not affect selection.
- There is no general retry/backoff policy or checksum validation.
- Completed ZIPs are replaced on matching reruns.
- `--stop-at` does not terminate active transfers.
- Broad searches are held in memory.
- Visible processing extracts full tiles and does not crop to the requested
  downloader bbox.
- VRT cloud priority uses product/tile metadata, not per-pixel cloud masks.
- The QGIS base limits published images to linux/amd64.
- PowerShell behavior must be acceptance-tested on a Windows 11 Podman Desktop
  host; no Windows Podman engine is available on the RHEL development machine.

## License

Copyright © 2026 Alex Shapira.

This project is free software licensed under the
[GNU General Public License version 2 or any later version](LICENSE)
(`GPL-2.0-or-later`). You may use it commercially. Distribution and
modification must follow the GPL terms, including corresponding-source
obligations.

QGIS and every other third-party component retain their own copyright and
license. See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) and the release
SBOM. Copernicus services and downloaded products are not relicensed by this
repository.

## Official references

- [CDSE documentation](https://documentation.dataspace.copernicus.eu/Home.html)
- [CDSE registration](https://documentation.dataspace.copernicus.eu/Registration.html)
- [CDSE OData catalogue](https://documentation.dataspace.copernicus.eu/APIs/OData.html)
- [CDSE quotas](https://documentation.dataspace.copernicus.eu/Quotas.html)
- [QGIS license statement](https://docs.qgis.org/4.2/en/docs/about/preamble.html)
- [QGIS source repository](https://github.com/qgis/QGIS)
