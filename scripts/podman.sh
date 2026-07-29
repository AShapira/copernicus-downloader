#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Alex Shapira
# SPDX-License-Identifier: GPL-2.0-or-later

set -Eeuo pipefail

readonly SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly REPO_DIR="$(cd -- "${SCRIPT_DIR}/.." && pwd -P)"
readonly LOCAL_IMAGE="${COPERNICUS_IMAGE:-localhost/copernicus-downloader:dev}"
readonly TEST_IMAGE="${COPERNICUS_TEST_IMAGE:-localhost/copernicus-downloader:test}"
readonly REGISTRY_IMAGE="${COPERNICUS_REGISTRY_IMAGE:-ghcr.io/ashapira/copernicus-downloader}"
readonly USERNAME_SECRET="copernicus-downloader-cdse-username"
readonly PASSWORD_SECRET="copernicus-downloader-cdse-password"
readonly PRODUCTION_STATE_DIR="${REPO_DIR}/.podman"
readonly PRODUCTION_IMAGE_FILE="${PRODUCTION_STATE_DIR}/production-image"

usage() {
    cat <<'EOF'
Usage: scripts/podman.sh COMMAND [ARGUMENTS]

Commands:
  build                         Build the local runtime image.
  setup-secrets [USER] [PASS]  Import/replace native Podman secrets. Defaults
                                to .secrets/cdse_username and cdse_password.
  verify                        Verify rootless runtime hardening and mounts.
  test                          Build the test target and run unit tests.
  run [APP_ARGS...]             Run the local image and force /downloads output.
  process [PROCESSOR_ARGS...]   Inspect/extract visible images with the local image.
  promote VERSION               Pull a vMAJOR.MINOR.PATCH tag and save its
                                immutable digest after validating OCI labels.
  run-production [APP_ARGS...] Run only the saved digest-qualified image.
  process-production [ARGS...] Process products with the saved production image.
  help                          Show this help.

Environment:
  COPERNICUS_DOWNLOADS_DIR      Host output directory (default: ./downloads).
  COPERNICUS_IMAGE              Local development image override.
  COPERNICUS_TEST_IMAGE         Local test image override.
  COPERNICUS_REGISTRY_IMAGE     Registry repository override.
EOF
}

die() {
    printf 'ERROR: %s\n' "$*" >&2
    exit 1
}

require_podman() {
    command -v podman >/dev/null 2>&1 || die "Podman is not installed or not on PATH"

    local major rootless arch
    major="$(podman version --format '{{.Client.Version}}' 2>/dev/null | cut -d. -f1)"
    [[ "${major}" =~ ^[0-9]+$ ]] || die "Cannot determine the Podman client version"
    (( major >= 5 )) || die "Podman 5 or newer is required"

    rootless="$(podman info --format '{{.Host.Security.Rootless}}')"
    [[ "${rootless}" == "true" ]] || die "This project supports rootless Podman only"

    arch="$(podman info --format '{{.Host.Arch}}')"
    [[ "${arch}" == "amd64" || "${arch}" == "x86_64" ]] \
        || die "The pinned QGIS image supports x86-64/amd64 only (detected: ${arch})"
}

downloads_dir() {
    local output="${COPERNICUS_DOWNLOADS_DIR:-${REPO_DIR}/downloads}"
    mkdir -p -- "${output}"
    (cd -- "${output}" && pwd -P)
}

secret_exists() {
    podman secret inspect "$1" >/dev/null 2>&1
}

require_secrets() {
    secret_exists "${USERNAME_SECRET}" \
        || die "Missing Podman secret ${USERNAME_SECRET}; run setup-secrets first"
    secret_exists "${PASSWORD_SECRET}" \
        || die "Missing Podman secret ${PASSWORD_SECRET}; run setup-secrets first"
}

base_runtime_options() {
    local output
    output="$(downloads_dir)"
    RUNTIME_OPTIONS=(
        --rm
        --user 10001:10001
        --userns keep-id:uid=10001,gid=10001
        --read-only
        --read-only-tmpfs=false
        --tmpfs /tmp:rw,noexec,nosuid,size=64m
        --cap-drop ALL
        --security-opt no-new-privileges
        --volume "${output}:/downloads:Z"
    )
}

downloader_runtime_options() {
    base_runtime_options
    RUNTIME_OPTIONS+=(
        --secret "${USERNAME_SECRET},target=cdse_username,type=mount,uid=10001,gid=10001,mode=0400"
        --secret "${PASSWORD_SECRET},target=cdse_password,type=mount,uid=10001,gid=10001,mode=0400"
        --env CDSE_USERNAME_FILE=/run/secrets/cdse_username
        --env CDSE_PASSWORD_FILE=/run/secrets/cdse_password
    )
}

build_image() {
    local revision build_date version
    revision="$(git -C "${REPO_DIR}" rev-parse HEAD 2>/dev/null || printf 'unknown')"
    build_date="$(date -u +'%Y-%m-%dT%H:%M:%SZ')"
    version="${COPERNICUS_BUILD_VERSION:-dev}"
    podman build \
        --target runtime \
        --tag "${LOCAL_IMAGE}" \
        --build-arg "BUILD_DATE=${build_date}" \
        --build-arg "VERSION=${version}" \
        --build-arg "VCS_REF=${revision}" \
        "${REPO_DIR}"
}

setup_secrets() {
    (( "$#" <= 2 )) || die "setup-secrets accepts at most USER_FILE and PASSWORD_FILE"
    local username_file="${1:-${REPO_DIR}/.secrets/cdse_username}"
    local password_file="${2:-${REPO_DIR}/.secrets/cdse_password}"

    [[ -f "${username_file}" ]] || die "Username file not found: ${username_file}"
    [[ -f "${password_file}" ]] || die "Password file not found: ${password_file}"
    [[ -s "${username_file}" ]] || die "Username file is empty: ${username_file}"
    [[ -s "${password_file}" ]] || die "Password file is empty: ${password_file}"

    podman secret create --replace "${USERNAME_SECRET}" "${username_file}" >/dev/null
    podman secret create --replace "${PASSWORD_SECRET}" "${password_file}" >/dev/null
    printf 'Imported Podman secrets %s and %s.\n' "${USERNAME_SECRET}" "${PASSWORD_SECRET}"
}

verify_runtime() {
    require_secrets
    podman image exists "${LOCAL_IMAGE}" || die "Local image not found; run build first"
    downloader_runtime_options
    podman run "${RUNTIME_OPTIONS[@]}" \
        --entrypoint /bin/sh \
        "${LOCAL_IMAGE}" \
        -eu -c '
            test "$(id -u)" = 10001
            test "$(id -g)" = 10001
            test -r /run/secrets/cdse_username
            test -r /run/secrets/cdse_password
            test "$(stat -c %a /run/secrets/cdse_username)" = 400
            test "$(stat -c %a /run/secrets/cdse_password)" = 400
            test -w /downloads
            test ! -w /app/copernicus_downloader.py
            test ! -w /app/copernicus_visible_vrt.py
            touch /downloads/.podman-write-test
            rm /downloads/.podman-write-test
            printf "Runtime verification passed: uid=10001 gid=10001, secrets=0400, downloads=writable, rootfs=read-only\n"
        '
}

run_tests() {
    local revision build_date
    revision="$(git -C "${REPO_DIR}" rev-parse HEAD 2>/dev/null || printf 'unknown')"
    build_date="$(date -u +'%Y-%m-%dT%H:%M:%SZ')"
    podman build \
        --target test \
        --tag "${TEST_IMAGE}" \
        --build-arg "BUILD_DATE=${build_date}" \
        --build-arg "VERSION=test" \
        --build-arg "VCS_REF=${revision}" \
        "${REPO_DIR}"
    podman run --rm \
        --user 10001:10001 \
        --userns keep-id:uid=10001,gid=10001 \
        --read-only \
        --read-only-tmpfs=false \
        --tmpfs /tmp:rw,noexec,nosuid,size=256m \
        --cap-drop ALL \
        --security-opt no-new-privileges \
        --entrypoint python \
        "${TEST_IMAGE}" \
        -m unittest discover -s /app/tests -v
}

run_image() {
    local image="$1"
    shift
    require_secrets
    downloader_runtime_options
    podman run "${RUNTIME_OPTIONS[@]}" "${image}" "$@" --output-dir /downloads
}

process_image() {
    local image="$1"
    shift
    base_runtime_options
    podman run "${RUNTIME_OPTIONS[@]}" \
        --entrypoint python \
        "${image}" \
        /app/copernicus_visible_vrt.py \
        --input-dir /downloads \
        "$@"
}

promote_image() {
    local version="${1:-}"
    [[ "${version}" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] \
        || die "VERSION must match vMAJOR.MINOR.PATCH"

    local tagged_ref="${REGISTRY_IMAGE}:${version}"
    podman pull "${tagged_ref}"

    local digest="" candidate license source revision immutable_ref
    while IFS= read -r candidate; do
        [[ "${candidate}" == "${REGISTRY_IMAGE}@sha256:"* ]] || continue
        if podman manifest inspect "${candidate}" >/dev/null 2>&1; then
            digest="${candidate#*@}"
            break
        fi
    done < <(podman image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "${tagged_ref}")
    if [[ -z "${digest}" ]]; then
        digest="$(podman image inspect --format '{{.Digest}}' "${tagged_ref}")"
    fi
    [[ "${digest}" =~ ^sha256:[0-9a-f]{64}$ ]] || die "Registry image has no valid sha256 digest"

    license="$(podman image inspect --format '{{index .Labels "org.opencontainers.image.licenses"}}' "${tagged_ref}")"
    source="$(podman image inspect --format '{{index .Labels "org.opencontainers.image.source"}}' "${tagged_ref}")"
    revision="$(podman image inspect --format '{{index .Labels "org.opencontainers.image.revision"}}' "${tagged_ref}")"
    [[ "${license}" == "GPL-2.0-or-later" ]] || die "Unexpected OCI license label: ${license}"
    [[ "${source}" == "https://github.com/AShapira/copernicus-downloader" ]] \
        || die "Unexpected OCI source label: ${source}"
    [[ "${revision}" =~ ^[0-9a-f]{40}$ ]] || die "OCI revision label is not a full Git commit"

    immutable_ref="${REGISTRY_IMAGE}@${digest}"
    mkdir -p -- "${PRODUCTION_STATE_DIR}"
    printf '%s\n' "${immutable_ref}" >"${PRODUCTION_IMAGE_FILE}"
    chmod 600 "${PRODUCTION_IMAGE_FILE}"
    printf 'Promoted %s\nDigest: %s\nRevision: %s\n' "${version}" "${digest}" "${revision}"
}

run_production() {
    [[ -f "${PRODUCTION_IMAGE_FILE}" ]] \
        || die "No promoted image; run promote VERSION first"
    local immutable_ref
    IFS= read -r immutable_ref <"${PRODUCTION_IMAGE_FILE}"
    local digest="${immutable_ref#"${REGISTRY_IMAGE}"@}"
    [[ "${immutable_ref}" == "${REGISTRY_IMAGE}@${digest}" && "${digest}" =~ ^sha256:[0-9a-f]{64}$ ]] \
        || die "Saved production image is not an approved digest-qualified GHCR reference"
    run_image "${immutable_ref}" "$@"
}

process_production() {
    [[ -f "${PRODUCTION_IMAGE_FILE}" ]] \
        || die "No promoted image; run promote VERSION first"
    local immutable_ref
    IFS= read -r immutable_ref <"${PRODUCTION_IMAGE_FILE}"
    local digest="${immutable_ref#"${REGISTRY_IMAGE}"@}"
    [[ "${immutable_ref}" == "${REGISTRY_IMAGE}@${digest}" && "${digest}" =~ ^sha256:[0-9a-f]{64}$ ]] \
        || die "Saved production image is not an approved digest-qualified GHCR reference"
    process_image "${immutable_ref}" "$@"
}

main() {
    local command="${1:-help}"
    [[ "$#" -eq 0 ]] || shift

    case "${command}" in
        help|-h|--help)
            usage
            ;;
        build)
            require_podman
            build_image "$@"
            ;;
        setup-secrets)
            require_podman
            setup_secrets "$@"
            ;;
        verify)
            require_podman
            verify_runtime "$@"
            ;;
        test)
            require_podman
            run_tests "$@"
            ;;
        run)
            require_podman
            run_image "${LOCAL_IMAGE}" "$@"
            ;;
        process)
            require_podman
            process_image "${LOCAL_IMAGE}" "$@"
            ;;
        promote)
            require_podman
            promote_image "$@"
            ;;
        run-production)
            require_podman
            run_production "$@"
            ;;
        process-production)
            require_podman
            process_production "$@"
            ;;
        *)
            usage >&2
            die "Unknown command: ${command}"
            ;;
    esac
}

main "$@"
