# SPDX-FileCopyrightText: 2026 Alex Shapira
# SPDX-License-Identifier: GPL-2.0-or-later

FROM docker.io/qgis/qgis:4.2.0-trixie AS app-base

ARG BUILD_DATE="unknown"
ARG VERSION="dev"
ARG VCS_REF="unknown"
ARG SOURCE_URL="https://github.com/AShapira/copernicus-downloader"

ENV PATH="/opt/venv/bin:${PATH}" \
    HOME="/tmp" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

LABEL org.opencontainers.image.title="Copernicus Sentinel-2 Best-Coverage Downloader" \
      org.opencontainers.image.description="Download Sentinel-2 L2A products and build visible-image VRT mosaics" \
      org.opencontainers.image.vendor="Alex Shapira" \
      org.opencontainers.image.licenses="GPL-2.0-or-later" \
      org.opencontainers.image.source="${SOURCE_URL}" \
      org.opencontainers.image.url="${SOURCE_URL}" \
      org.opencontainers.image.documentation="${SOURCE_URL}/blob/${VCS_REF}/README.md" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.created="${BUILD_DATE}"

RUN python3 -m venv --system-site-packages /opt/venv \
    && groupadd --gid 10001 downloader \
    && useradd --uid 10001 --gid downloader --no-create-home --shell /usr/sbin/nologin downloader

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir --requirement requirements.txt

COPY --chown=downloader:downloader copernicus_downloader.py copernicus_visible_vrt.py ./
COPY LICENSE THIRD_PARTY_NOTICES.md /licenses/copernicus-downloader/

USER downloader

ENTRYPOINT ["python", "/app/copernicus_downloader.py"]
CMD ["--help"]

FROM app-base AS test

COPY --chown=downloader:downloader tests ./tests

FROM app-base AS runtime
