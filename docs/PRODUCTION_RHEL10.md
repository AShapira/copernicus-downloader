<!--
SPDX-FileCopyrightText: 2026 Alex Shapira
SPDX-License-Identifier: GPL-2.0-or-later
-->

# Production Manual: Rootless Podman on RHEL 10

This manual is the operator procedure for running the Copernicus Sentinel-2
Best-Coverage Downloader on a RHEL 10 x86-64 host. It uses the public,
versioned image from GitHub Container Registry (GHCR), records its immutable
digest locally, and runs it with native Podman secrets and a hardened rootless
configuration.

For application behavior, selection rules, and the full command-line reference,
see the [project README](../README.md).

## Deployment contract

The supported production configuration is:

- RHEL 10 on x86-64/amd64;
- Podman 5 or newer, run by an unprivileged operating-system account;
- the public image `ghcr.io/ashapira/copernicus-downloader`;
- native Podman secrets for the CDSE username and password;
- a local, persistent host directory bind-mounted at `/downloads`;
- production execution by digest, never by a mutable tag.

The launcher applies these controls on every run:

- fixed container UID/GID 10001;
- `keep-id:uid=10001,gid=10001` user-namespace mapping;
- read-only root filesystem;
- a 64 MiB `noexec,nosuid` tmpfs at `/tmp`;
- all Linux capabilities dropped;
- `no-new-privileges`;
- secret files mounted read-only with mode `0400`;
- SELinux relabeling (`:Z`) only on the downloads bind mount.

Do not run the project launcher with `sudo`. Rootful Podman has a different
image, secret, and storage namespace and is rejected by the launcher.

## 1. Prepare the host

Install Podman and Git:

```sh
sudo dnf install -y podman git
```

Use a dedicated, non-root operator account. Log in as that account and verify
the client, rootless mode, and architecture:

```sh
podman version
podman info --format '{{.Host.Security.Rootless}} {{.Host.Arch}}'
```

The second command must print `true` followed by `amd64` or `x86_64`. The
launcher also enforces Podman major version 5 or newer.

If rootless Podman reports a user-namespace error, ask the system administrator
to verify that the operator account has non-overlapping allocations in both
`/etc/subuid` and `/etc/subgid`. After either file changes, run:

```sh
podman system migrate
```

The host needs outbound HTTPS access to:

- `ghcr.io` for the production image;
- CDSE identity, catalogue, and product-download services;
- GitHub when the source is obtained directly from the repository.

Use a local XFS or ext4 filesystem for production downloads when possible.
Allow space for the QGIS-based image, operational metadata, partial transfers,
and every selected Sentinel-2 ZIP. A single product can exceed 1 GiB.

References:

- [RHEL 10 container tools documentation](https://docs.redhat.com/en/documentation/red_hat_enterprise_linux/10/html/building_running_and_managing_containers/introduction-to-containers)
- [Podman installation documentation](https://podman.io/docs/installation)

## 2. Install the exact release source

The launcher is part of the release source, while the application runs from the
published image. Use the same SemVer tag for both. The commands below use
`v0.2.0`:

```sh
git clone \
  --branch v0.2.0 \
  --depth 1 \
  https://github.com/AShapira/copernicus-downloader.git
cd copernicus-downloader
git describe --tags --exact-match
git status --short
```

Expected results are `v0.2.0` and an empty status. Do not make production-only
edits in this checkout. Site-specific state belongs in ignored `.podman/`,
`.secrets/`, and download directories.

## 3. Create the persistent output directory

The default is the repository `downloads/` directory. For a dedicated
production location, create a directory owned by the rootless operator:

```sh
sudo install -d \
  -o "$(id -un)" \
  -g "$(id -gn)" \
  -m 0750 \
  /srv/copernicus-downloader
export COPERNICUS_DOWNLOADS_DIR=/srv/copernicus-downloader
```

Add the export to the operator account's normal environment if the location
must persist across logins. The launcher creates the directory when its parent
is writable and applies the SELinux `:Z` mount suffix.

Use one output directory per independent query or operational campaign.
Do not run two downloader processes against the same `state.db`.

## 4. Provision CDSE credentials

The downloader cannot access credentials imported into a browser. Supply
credential files to the launcher, which imports them into the rootless Podman
secret store.

To create short-lived staging files without putting the password in shell
history:

```sh
mkdir -p .secrets
chmod 700 .secrets
printf '%s' 'your-cdse-email@example.com' >.secrets/cdse_username
read -r -s -p 'CDSE password: ' CDSE_PASSWORD_INPUT
printf '\n'
printf '%s' "${CDSE_PASSWORD_INPUT}" >.secrets/cdse_password
unset CDSE_PASSWORD_INPUT
chmod 600 .secrets/cdse_username .secrets/cdse_password
```

Import or replace the secrets:

```sh
./scripts/podman.sh setup-secrets
podman secret inspect copernicus-downloader-cdse-username >/dev/null
podman secret inspect copernicus-downloader-cdse-password >/dev/null
```

The command creates these rootless secrets:

```text
copernicus-downloader-cdse-username
copernicus-downloader-cdse-password
```

It does not print their values. Files held elsewhere can be imported explicitly:

```sh
./scripts/podman.sh setup-secrets \
  /secure/path/cdse_username \
  /secure/path/cdse_password
```

Keep the source files in an access-controlled credential store if they are
needed for recovery. Never add credentials to Git, image build arguments,
environment-value files, shell command arguments, issue reports, or GitHub
Actions.

Podman documents that secrets are separate from images and are not included by
`podman commit` or `podman export`:
[Podman secret documentation](https://docs.podman.io/en/stable/markdown/podman-secret-create.1.html).

## 5. Perform first-host acceptance

Before trusting a new machine, build the tagged source locally and validate the
entire runtime contract:

```sh
./scripts/podman.sh build
./scripts/podman.sh verify
./scripts/podman.sh test
```

`verify` confirms UID/GID 10001, readable `0400` secret mounts, a writable
downloads directory, and a read-only application filesystem. `test` builds the
test target and runs the Python unit suite inside the hardened container.

These commands can take time on the first run because the QGIS base image must
be downloaded. Repeat them after a Podman upgrade, storage migration, SELinux
policy change, or material host rebuild.

## 6. Promote an immutable production image

Promotion accepts only a full `vMAJOR.MINOR.PATCH` tag:

```sh
./scripts/podman.sh promote v0.2.0
```

The launcher:

1. pulls `ghcr.io/ashapira/copernicus-downloader:v0.2.0`;
2. validates its GPL license, source, and full Git-revision labels;
3. resolves the registry SHA-256 digest;
4. writes the digest-qualified reference to
   `.podman/production-image` with mode `0600`.

Inspect the public reference without exposing credentials:

```sh
cat .podman/production-image
```

The value must have this form:

```text
ghcr.io/ashapira/copernicus-downloader@sha256:<64 hexadecimal characters>
```

`run-production` rejects tags and any state value outside the approved GHCR
repository. Because the package is public, production pull does not require a
GHCR login.

## 7. Run a production dry run

Choose the bounding box and date interval deliberately. Bounding-box order is
`WEST SOUTH EAST NORTH`, in WGS84 longitude/latitude.

Use a dedicated output directory and preview the exact query:

```sh
export COPERNICUS_DOWNLOADS_DIR=/srv/copernicus-downloader/israel-2026-07

./scripts/podman.sh run-production \
  --bbox 34.70 31.90 35.00 32.20 \
  --start-date 2026-07-01 \
  --end-date 2026-07-26 \
  --dry-run
```

The dry run authenticates, searches, ranks candidates, and writes operational
metadata, but does not download product ZIPs. Review:

```sh
sed -n '1,240p' \
  "${COPERNICUS_DOWNLOADS_DIR}/selected_candidates.json"
tail -n 100 \
  "${COPERNICUS_DOWNLOADS_DIR}/copernicus_downloader.log"
```

Confirm the selected dates, coverage class and ratio, cloud score, product
names, product count, and expected bytes before proceeding.

## 8. Perform the download

Run the same request without `--dry-run`:

```sh
./scripts/podman.sh run-production \
  --bbox 34.70 31.90 35.00 32.20 \
  --start-date 2026-07-01 \
  --end-date 2026-07-26
```

The process runs in the foreground. Capture its exit status in automation and
retain the output directory. Each invocation uses `podman run --rm`, so there
is no long-lived container to restart or inspect afterward.

For long runs, use a supported terminal/session manager or a supervised job
runner that preserves the command's exit code. Do not background a command
without arranging durable logs and failure notification.

## 9. Validate completion

No `.part` files should remain after a fully successful run:

```sh
find "${COPERNICUS_DOWNLOADS_DIR}" -type f -name '*.part' -print
find "${COPERNICUS_DOWNLOADS_DIR}" -type f -name '*.zip' \
  -printf '%s %p\n'
```

Inspect download state with Python, which avoids requiring the `sqlite3` CLI:

```sh
python3 - "${COPERNICUS_DOWNLOADS_DIR}/state.db" <<'PY'
import sqlite3
import sys

with sqlite3.connect(sys.argv[1]) as connection:
    for row in connection.execute(
        "SELECT product_name, status, downloaded_bytes, expected_bytes, "
        "error_text "
        "FROM downloads ORDER BY product_name"
    ):
        print(row)
PY
```

Every expected product should be `COMPLETE`, with matching downloaded and
expected byte counts and no error. Validate each ZIP:

```sh
find "${COPERNICUS_DOWNLOADS_DIR}" -type f -name '*.zip' -print0 |
while IFS= read -r -d '' archive; do
  python3 -m zipfile -t "${archive}"
done
```

Also retain `selected_candidates.json`, `state.db`, and
`copernicus_downloader.log` with the ZIP files. They explain what was selected
and provide the state required for resume.

## 10. Inspect and extract visible imagery

The independent processor does not authenticate to CDSE and does not modify
the downloaded ZIPs. It extracts only each L2A granule's 10 m TCI, B04, B03,
and B02 JP2 files, then creates portable VRT mosaics below `visible/`.

The processor is included in release `v0.2.0`. After promoting that release,
use `process-production` for the same immutable-image guarantee as
downloading. Use `build` and `process` only for a reviewed development
checkout.

Inspect without writing:

```sh
./scripts/podman.sh build
./scripts/podman.sh process --dry-run
```

Review the JSON printed to the terminal. Confirm archive/granule counts,
native CRSs, `bytes_to_extract`, water/cloud/nodata percentages, and available
space. For a single native CRS, process with:

```sh
./scripts/podman.sh process
```

For mixed UTM zones, choose explicitly:

```sh
# One VRT set per native CRS; no resampling.
./scripts/podman.sh process --mixed-crs separate

# One virtually reprojected mosaic.
./scripts/podman.sh process --mixed-crs web-mercator

# Explicit target CRS.
./scripts/podman.sh process --target-crs EPSG:3857
```

The default `require-target` policy fails safely when native CRSs differ.
Matching extracted files are verified by size and ZIP CRC and reused on
rerun. A conflicting existing file stops processing and is not overwritten.

Validate the result:

```sh
find "${COPERNICUS_DOWNLOADS_DIR}/visible/images" \
  -type f -name '*.jp2' -printf '%s %p\n'
find "${COPERNICUS_DOWNLOADS_DIR}/visible/vrt" \
  -maxdepth 1 -type f -name '*.vrt' -print
sed -n '1,260p' \
  "${COPERNICUS_DOWNLOADS_DIR}/visible/inventory.json"
```

Open `tci_all_dates.vrt` for display-ready true colour or
`raw_rgb_all_dates.vrt` for unscaled B04/B03/B02 reflectance. Move or back up
the complete `visible/` directory because its VRT references are relative.
Processor commands retain the hardened runtime but do not mount CDSE secrets.

## Resume after interruption

Rerun the exact same production command with the same output directory. A
remaining `.zip.part` file triggers an HTTP range-resume attempt. If CDSE does
not honor the range request, the downloader safely restarts that product from
byte zero.

Do not rename partial files, edit `state.db`, or change to a different query in
the same output directory while recovering. Review the final state and ZIPs
using the validation procedure above.

## Credential rotation

1. Change the password in CDSE.
2. Update the protected source credential files.
3. Reimport both secrets:

   ```sh
   ./scripts/podman.sh setup-secrets \
     /secure/path/cdse_username \
     /secure/path/cdse_password
   ```

4. Run a production `--dry-run` to verify authentication.

`setup-secrets` uses Podman's replace operation. The downloader containers are
one-shot processes; the next run receives the new values. Rotation does not
modify the image or `.podman/production-image`.

## Upgrade and rollback

For an upgrade to `vNEXT`, obtain the exact tag, inspect the release notes, and
rerun first-host acceptance:

```sh
git fetch --depth 1 origin tag vNEXT
git checkout --detach vNEXT
./scripts/podman.sh build
./scripts/podman.sh verify
./scripts/podman.sh test
./scripts/podman.sh promote vNEXT
```

Run a dry run in a new output directory before downloading. Promotion replaces
only the small local digest reference; it does not delete previous images or
downloaded data.

Rollback uses the same controlled operation:

```sh
git checkout --detach vPREVIOUS
./scripts/podman.sh promote vPREVIOUS
```

Then rerun the query in an output directory compatible with that release.
Never hand-edit `.podman/production-image` to point at a tag.

## Backup and recovery

Back up these items while no downloader process is running:

- the complete downloads directory, including ZIPs and `.part` files;
- `selected_candidates.json`;
- `state.db`;
- `copernicus_downloader.log`;
- the tagged source checkout or an exact record of its release tag;
- `.podman/production-image`.

Back up credential source material through the organization's secret-management
process, not with the downloaded data. If the rootless Podman storage is lost,
recreate the two secrets with `setup-secrets` and rerun `promote`.

## Troubleshooting

### The launcher says Podman is not rootless

Check that commands are running as the intended unprivileged account:

```sh
id
podman info --format '{{.Host.Security.Rootless}}'
```

Do not use `sudo`. Rootless and rootful Podman stores are separate.

### Secret not found

List names only, then reimport:

```sh
podman secret ls
./scripts/podman.sh setup-secrets
```

Do not inspect secret source files during support collection.

### Permission denied under `/downloads`

Confirm that the host directory is owned and writable by the operator:

```sh
namei -l "${COPERNICUS_DOWNLOADS_DIR}"
test -w "${COPERNICUS_DOWNLOADS_DIR}"
ls -Zd "${COPERNICUS_DOWNLOADS_DIR}"
```

Then rerun `./scripts/podman.sh verify`. The launcher applies `:Z`; avoid
manually disabling SELinux. On shared storage, coordinate SELinux labeling with
the system administrator.

### Image pull or CDSE connection fails

Check DNS, proxy, firewall, and TLS-interception policy from the host. A custom
certificate authority must be trusted by the host/container environment.
Never bypass certificate validation for production.

### No promoted image

Run:

```sh
./scripts/podman.sh promote v0.2.0
```

If promotion rejects a label or digest, stop. Do not replace the state file
manually; verify that the requested release exists and that the public GHCR
package is reachable.

### Authentication fails

Confirm the CDSE account can sign in, rotate/reimport the secrets, and retry a
dry run. Do not pass the password through `--password` during troubleshooting.

## Production acceptance checklist

- [ ] Host is RHEL 10 x86-64 with Podman 5 or newer.
- [ ] `podman info` reports rootless mode.
- [ ] The checkout is an exact, clean SemVer tag.
- [ ] The output directory is persistent, writable, and has sufficient space.
- [ ] Both Podman secret names exist.
- [ ] `build`, `verify`, and `test` pass on the host.
- [ ] `promote` records a digest-qualified GHCR reference.
- [ ] The dry run selects the expected products and byte count.
- [ ] The real run exits successfully.
- [ ] No `.part` files remain.
- [ ] SQLite rows are `COMPLETE` with matching byte counts.
- [ ] Every downloaded ZIP passes `python3 -m zipfile -t`.
- [ ] Selection metadata, state, logs, and products are retained together.
