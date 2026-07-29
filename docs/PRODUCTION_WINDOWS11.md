<!--
SPDX-FileCopyrightText: 2026 Alex Shapira
SPDX-License-Identifier: GPL-2.0-or-later
-->

# Production Manual: Podman Desktop on Windows 11

This manual is the operator procedure for running the Copernicus Sentinel-2
Best-Coverage Downloader on an x86-64 Windows 11 workstation with Podman
Desktop. Commands are written for PowerShell. The application itself runs in
the Podman Linux virtual machine from a public, versioned GitHub Container
Registry (GHCR) image.

For application behavior, selection rules, and the full command-line reference,
see the [project README](../README.md).

## Deployment contract

The supported Windows production configuration is:

- Windows 11 on x86-64/amd64;
- current Podman Desktop with Podman 5 or newer;
- a running Podman machine using its rootless connection;
- the public image `ghcr.io/ashapira/copernicus-downloader`;
- native Podman secrets for the CDSE username and password;
- a persistent local Windows directory bind-mounted at `/downloads`;
- production execution by digest, never by a mutable tag.

The PowerShell launcher applies the same container hardening as the RHEL
launcher:

- fixed container UID/GID 10001;
- `keep-id:uid=10001,gid=10001` user-namespace mapping;
- read-only root filesystem;
- a 64 MiB `noexec,nosuid` tmpfs at `/tmp`;
- all Linux capabilities dropped;
- `no-new-privileges`;
- secret files mounted read-only with mode `0400`;
- one writable downloads bind mount.

The Windows launcher intentionally omits the Linux-specific SELinux `:Z`
relabel option.

## 1. Install and prepare Podman Desktop

Update WSL from an elevated PowerShell window:

```powershell
wsl --update
```

If WSL is not enabled, follow the Windows 11 Podman Desktop prerequisites. The
documented Windows 11 setup may use:

```powershell
wsl --install --no-distribution
```

Restart Windows when the installation requests it.

Install the x64 Podman Desktop package from the official installer or with
WinGet:

```powershell
winget install -e --id RedHat.Podman-Desktop
```

Complete Podman Desktop onboarding. Create a Podman machine from
**Settings > Resources**, or from PowerShell:

```powershell
podman machine init
podman machine start
```

For this QGIS-based image, a practical workstation starting point is 4 CPUs,
8 GiB memory, and at least 30 GiB free machine-image storage. Product ZIPs are
written to the separate Windows output directory and need their own capacity.

Official references:

- [Podman Desktop for Windows](https://podman-desktop.io/downloads/windows)
- [Creating a Podman machine](https://podman-desktop.io/docs/podman/creating-a-podman-machine)
- [Troubleshooting Podman on Windows](https://podman-desktop.io/docs/troubleshooting/troubleshooting-podman-on-windows)

## 2. Select the rootless connection

This project rejects a rootful Podman connection. Configure the machine for
rootless operation:

```powershell
podman machine set --rootful=false
podman machine stop
podman machine start
```

Verify the active connection, engine version, and architecture:

```powershell
podman machine list
podman system connection list
podman version
podman info --format "{{.Host.Security.Rootless}} {{.Host.Arch}}"
```

The last command must print `true` followed by `amd64` or `x86_64`, and the
Podman client must be major version 5 or newer. In `podman system connection
list`, the default connection should be the non-`-root` machine connection.

Podman Desktop and the command-line client must point to the same connection.
See [setting the Podman machine default connection](https://podman-desktop.io/docs/podman/setting-podman-machine-default-connection)
if they show different images or secrets.

## 3. Install the exact release source

Install Git for Windows if it is not already available. In a normal,
non-elevated PowerShell window, clone the same release tag that will be
promoted. The commands below use `v0.2.0`:

```powershell
git clone `
  --branch v0.2.0 `
  --depth 1 `
  https://github.com/AShapira/copernicus-downloader.git
Set-Location .\copernicus-downloader
git describe --tags --exact-match
git status --short
```

Expected results are `v0.2.0` and an empty status. Keep the checkout on a local
NTFS volume, not in a synchronized OneDrive directory or a network share.

If Windows marks the downloaded launcher as blocked, unblock only that file:

```powershell
Unblock-File .\scripts\podman.ps1
```

Do not run PowerShell or Podman Desktop as Administrator for normal operation.
The rootless Podman machine, secrets, images, and connection belong to the
Windows user who configured them.

## 4. Create the persistent output directory

The default is `downloads` below the repository. A dedicated local data volume
is preferable for large production transfers:

```powershell
$env:COPERNICUS_DOWNLOADS_DIR = "D:\Copernicus\production-v0.2.0"
New-Item -ItemType Directory -Force $env:COPERNICUS_DOWNLOADS_DIR | Out-Null
```

Choose a local NTFS path owned by the current Windows user. Ensure that the
drive has room for complete product ZIPs and temporary `.part` files. A single
Sentinel-2 product can exceed 1 GiB.

Set `COPERNICUS_DOWNLOADS_DIR` in the scheduled task or operator environment
for every invocation. Use a different output directory for each independent
query or campaign. Do not run two processes against the same `state.db`.

## 5. Provision CDSE credentials

The downloader cannot read Chrome, Edge, Windows Credential Manager, or a
browser-imported password. Create protected staging files, then let the
launcher import their contents into the Podman machine's native secret store.

Run in the repository directory:

```powershell
$SecretDirectory = Join-Path $PWD ".secrets"
New-Item -ItemType Directory -Force $SecretDirectory | Out-Null

$CdseUsername = Read-Host "CDSE account email"
$CdsePassword = Read-Host "CDSE password" -AsSecureString
$PasswordPointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR(
    $CdsePassword
)
$Utf8NoBom = [Text.UTF8Encoding]::new($false)

try {
    [IO.File]::WriteAllText(
        (Join-Path $SecretDirectory "cdse_username"),
        $CdseUsername,
        $Utf8NoBom
    )
    [IO.File]::WriteAllText(
        (Join-Path $SecretDirectory "cdse_password"),
        [Runtime.InteropServices.Marshal]::PtrToStringBSTR($PasswordPointer),
        $Utf8NoBom
    )
} finally {
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($PasswordPointer)
    Remove-Variable CdsePassword, PasswordPointer
}
```

Import or replace the secrets:

```powershell
.\scripts\podman.ps1 setup-secrets
podman secret inspect copernicus-downloader-cdse-username *> $null
if ($LASTEXITCODE -ne 0) { throw "Username secret is missing." }
podman secret inspect copernicus-downloader-cdse-password *> $null
if ($LASTEXITCODE -ne 0) { throw "Password secret is missing." }
```

The command creates these secrets:

```text
copernicus-downloader-cdse-username
copernicus-downloader-cdse-password
```

It does not display their values. Credential files held in an approved secure
location can be supplied explicitly:

```powershell
.\scripts\podman.ps1 setup-secrets `
  "C:\Secure\cdse_username" `
  "C:\Secure\cdse_password"
```

Protect or remove staging material according to the workstation's credential
policy after successful import. Never add credentials to Git, image build
arguments, environment-value files, PowerShell arguments, issue reports, or
GitHub Actions.

Podman documents that secrets are stored separately from images and are not
included by `podman commit` or `podman export`:
[Podman secret documentation](https://docs.podman.io/en/stable/markdown/podman-secret-create.1.html).

## 6. Perform first-workstation acceptance

Before trusting a new workstation, build the tagged source and validate the
runtime:

```powershell
.\scripts\podman.ps1 build
.\scripts\podman.ps1 verify
.\scripts\podman.ps1 test
```

`verify` confirms UID/GID 10001, readable `0400` secret mounts, a writable
Windows downloads bind mount, and a read-only application filesystem. `test`
builds the test target and runs the Python unit suite in the hardened
container.

The initial build downloads a large QGIS base image. Repeat acceptance after a
Podman Desktop upgrade, machine recreation, connection change, Windows storage
move, or material security-policy change.

## 7. Promote an immutable production image

Promotion accepts only a full `vMAJOR.MINOR.PATCH` tag:

```powershell
.\scripts\podman.ps1 promote v0.2.0
```

The launcher:

1. pulls `ghcr.io/ashapira/copernicus-downloader:v0.2.0`;
2. validates its GPL license, source, and full Git-revision labels;
3. resolves the registry SHA-256 digest;
4. writes the digest-qualified reference to
   `.podman\production-image`.

Inspect the public image reference:

```powershell
Get-Content .podman\production-image
```

It must have this form:

```text
ghcr.io/ashapira/copernicus-downloader@sha256:<64 hexadecimal characters>
```

`run-production` rejects tags and any state value outside the approved GHCR
repository. Because the package is public, a GHCR login is not required.

## 8. Run a production dry run

Choose the bounding box and date interval deliberately. Bounding-box order is
`WEST SOUTH EAST NORTH`, in WGS84 longitude/latitude.

Preview the exact query:

```powershell
$env:COPERNICUS_DOWNLOADS_DIR = "D:\Copernicus\israel-2026-07"

.\scripts\podman.ps1 run-production `
  --bbox 34.70 31.90 35.00 32.20 `
  --start-date 2026-07-01 `
  --end-date 2026-07-26 `
  --dry-run
```

The dry run authenticates, searches, ranks candidates, and writes operational
metadata, but does not download product ZIPs. Review:

```powershell
Get-Content `
  (Join-Path $env:COPERNICUS_DOWNLOADS_DIR "selected_candidates.json")
Get-Content `
  (Join-Path $env:COPERNICUS_DOWNLOADS_DIR "copernicus_downloader.log") `
  -Tail 100
```

Confirm the selected dates, coverage class and ratio, cloud score, product
names, product count, and expected bytes before proceeding.

## 9. Perform the download

Run the same request without `--dry-run`:

```powershell
.\scripts\podman.ps1 run-production `
  --bbox 34.70 31.90 35.00 32.20 `
  --start-date 2026-07-01 `
  --end-date 2026-07-26
```

Keep the PowerShell session open until the command finishes. Prevent sleep or
hibernation during long transfers. The process runs in the foreground and
returns the downloader's exit status.

Each invocation uses `podman run --rm`, so Podman Desktop normally shows the
container only while the command is active. There is no stopped production
container to restart afterward.

## 10. Validate completion

No `.part` files should remain after a fully successful run:

```powershell
Get-ChildItem `
  -Path $env:COPERNICUS_DOWNLOADS_DIR `
  -Filter *.part `
  -File `
  -Recurse

Get-ChildItem `
  -Path $env:COPERNICUS_DOWNLOADS_DIR `
  -Filter *.zip `
  -File `
  -Recurse |
Select-Object Length, FullName
```

Inspect SQLite status with a local Windows Python installation:

```powershell
$StateDatabase = Join-Path $env:COPERNICUS_DOWNLOADS_DIR "state.db"
python -c @'
import sqlite3
import sys

with sqlite3.connect(sys.argv[1]) as connection:
    for row in connection.execute(
        "SELECT product_name, status, downloaded_bytes, expected_bytes, "
        "error_text "
        "FROM downloads ORDER BY product_name"
    ):
        print(row)
'@ $StateDatabase
```

This command requires a local Windows Python installation. If Python is not
installed, inspect `state.db` with an approved SQLite tool or perform the
equivalent query on an operations workstation.

Every expected product should be `COMPLETE`, with matching downloaded and
expected byte counts and no error. Test each ZIP when Python is available:

```powershell
Get-ChildItem `
  -Path $env:COPERNICUS_DOWNLOADS_DIR `
  -Filter *.zip `
  -File `
  -Recurse |
ForEach-Object {
    python -m zipfile -t $_.FullName
    if ($LASTEXITCODE -ne 0) {
        throw "ZIP validation failed: $($_.FullName)"
    }
}
```

Retain `selected_candidates.json`, `state.db`, and
`copernicus_downloader.log` with the ZIP files.

## 11. Inspect and extract visible imagery

The independent processor does not authenticate to CDSE and does not modify
the downloaded ZIPs. It extracts only each L2A granule's 10 m TCI, B04, B03,
and B02 JP2 files, then creates portable VRT mosaics below `visible`.

The processor is included in release `v0.2.0`. After promoting that release,
use `process-production` for the corresponding immutable-image workflow. Use
`build` and `process` only for a reviewed development checkout.

Inspect without writing:

```powershell
.\scripts\podman.ps1 build
.\scripts\podman.ps1 process --dry-run
```

Review archive/granule counts, native CRSs, `bytes_to_extract`, metadata, and
free space. Process a single-CRS job with:

```powershell
.\scripts\podman.ps1 process
```

For mixed UTM zones, select one policy:

```powershell
# Keep one native VRT set per CRS.
.\scripts\podman.ps1 process --mixed-crs separate

# Build one virtually reprojected mosaic.
.\scripts\podman.ps1 process --mixed-crs web-mercator

# Supply an explicit target.
.\scripts\podman.ps1 process --target-crs EPSG:3857
```

The default policy fails safely on mixed CRSs. Matching images are verified by
size and ZIP CRC and reused; conflicting output is not overwritten.

Validate:

```powershell
Get-ChildItem `
  (Join-Path $env:COPERNICUS_DOWNLOADS_DIR "visible\images") `
  -Filter *.jp2 -File -Recurse |
Select-Object Length, FullName

Get-ChildItem `
  (Join-Path $env:COPERNICUS_DOWNLOADS_DIR "visible\vrt") `
  -Filter *.vrt -File

Get-Content `
  (Join-Path $env:COPERNICUS_DOWNLOADS_DIR "visible\inventory.json")
```

Open `tci_all_dates.vrt` for display-ready colour or
`raw_rgb_all_dates.vrt` for unscaled reflectance. Keep the complete `visible`
tree together because VRT references are relative. Processor containers do
not receive CDSE secrets.

## Resume after interruption

Restart the Podman machine if necessary:

```powershell
podman machine start
```

Then rerun the exact same production command with the same
`COPERNICUS_DOWNLOADS_DIR`. A remaining `.zip.part` file triggers an HTTP
range-resume attempt. If CDSE does not honor the range request, the downloader
safely restarts that product from byte zero.

Do not rename partial files, edit `state.db`, or use the directory for a
different query while recovering.

## Credential rotation

1. Change the password in CDSE.
2. Update the protected source files.
3. Reimport both secrets:

   ```powershell
   .\scripts\podman.ps1 setup-secrets `
     "C:\Secure\cdse_username" `
     "C:\Secure\cdse_password"
   ```

4. Run a production `--dry-run` to verify authentication.

The next one-shot container receives the replacement secrets. Rotation does
not modify the image or `.podman\production-image`.

## Upgrade and rollback

For an upgrade to `vNEXT`, obtain the exact tag, review its release notes, and
repeat workstation acceptance:

```powershell
git fetch --depth 1 origin tag vNEXT
git checkout --detach vNEXT
.\scripts\podman.ps1 build
.\scripts\podman.ps1 verify
.\scripts\podman.ps1 test
.\scripts\podman.ps1 promote vNEXT
```

Use a new output directory for the upgraded release's dry run. Promotion
replaces only the local digest reference; it does not delete old images or
downloads.

Rollback uses the same controlled operation:

```powershell
git checkout --detach vPREVIOUS
.\scripts\podman.ps1 promote vPREVIOUS
```

Never hand-edit `.podman\production-image` to use a tag.

## Backup and Podman-machine recovery

Back up these items while no downloader process is running:

- the complete Windows downloads directory, including ZIPs and `.part` files;
- `selected_candidates.json`;
- `state.db`;
- `copernicus_downloader.log`;
- the exact source release tag;
- `.podman\production-image`.

Keep credential backups in the organization's approved secret store, separate
from downloaded products.

Removing or resetting the Podman machine removes its local images and native
secrets. The Windows bind-mounted downloads remain on the host, but after
machine recreation you must:

1. select the rootless connection;
2. rerun `setup-secrets`;
3. rerun first-workstation acceptance;
4. rerun `promote`.

## Troubleshooting

### Podman Desktop cannot find or start the machine

```powershell
podman machine list
podman system connection list
podman machine start
```

If the CLI and Desktop disagree, restart Podman Desktop and reconnect its
provider. Use `podman machine reset` only as a last resort: it destroys machine
images and secrets and requires the recovery procedure above.

### The launcher says Podman is not rootless

```powershell
podman machine set --rootful=false
podman machine stop
podman machine start
podman info --format "{{.Host.Security.Rootless}}"
```

Run the launcher from the same non-elevated Windows account that owns the
machine.

### Secret not found

Machine recreation and connection changes can make a different secret store
active:

```powershell
podman system connection list
podman secret ls
.\scripts\podman.ps1 setup-secrets
```

List names only. Do not expose values in diagnostic output.

### Windows bind mount is not writable

Use a local fixed-drive NTFS path, ensure the current user can write it, and
avoid OneDrive, UNC, removable FAT/exFAT, and network paths for the operational
SQLite database:

```powershell
Test-Path $env:COPERNICUS_DOWNLOADS_DIR
.\scripts\podman.ps1 verify
```

If endpoint security blocks Podman from the directory, approve the narrow
project and output paths according to workstation policy.

### VPN or proxy prevents pulls or CDSE access

Podman Desktop supports **user-mode networking** for a Windows Podman machine
when traffic must follow the Windows session's VPN. Configure it under
**Settings > Resources** when required, then restart the machine. Check the
official [Windows Podman troubleshooting guide](https://podman-desktop.io/docs/troubleshooting/troubleshooting-podman-on-windows).

Do not disable TLS verification. Add an organizational certificate authority
to the supported Windows/Podman trust path instead.

### No promoted image

```powershell
.\scripts\podman.ps1 promote v0.2.0
```

If promotion rejects a label or digest, stop and verify the release and public
GHCR package. Do not write a mutable tag into the state file.

### PowerShell refuses to run the launcher

Check the file's signature/origin policy with the workstation administrator.
For an Internet-zone mark on this known source checkout, unblock only the
launcher:

```powershell
Unblock-File .\scripts\podman.ps1
```

Avoid weakening the machine-wide execution policy.

### Authentication fails

Confirm the CDSE account can sign in, rotate/reimport the secrets, and retry a
dry run. Do not pass the password through `--password` during troubleshooting.

## Production acceptance checklist

- [ ] Host is Windows 11 x86-64 with current Podman Desktop and Podman 5+.
- [ ] The Podman machine is running with its rootless connection selected.
- [ ] The checkout is an exact, clean SemVer tag.
- [ ] The output path is local, persistent, writable, and has sufficient space.
- [ ] Both Podman secret names exist in the active machine.
- [ ] `build`, `verify`, and `test` pass on this workstation.
- [ ] `promote` records a digest-qualified GHCR reference.
- [ ] The dry run selects the expected products and byte count.
- [ ] Sleep/hibernation is disabled for the real transfer window.
- [ ] The real run exits successfully.
- [ ] No `.part` files remain.
- [ ] SQLite rows are `COMPLETE` with matching byte counts.
- [ ] Every downloaded ZIP passes `python -m zipfile -t`.
- [ ] Selection metadata, state, logs, and products are retained together.
