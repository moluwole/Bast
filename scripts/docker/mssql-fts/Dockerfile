# SQL Server 2022 with its Full-Text Search component, which search needs and the published image leaves out.
# Built by ci.yml's test-mssql job and by `scripts/test-db start mssql`, from the same pinned image as before.
#
# The full-text package must be the server's own build (16.0.4315.2): the image does not register mssql-server with
# dpkg, so the server package is installed at that same version too, or apt would bring in a newer engine than the
# digest pins. The image already trusts Microsoft's signing key (/etc/apt/trusted.gpg.d/microsoft-prod.gpg); the
# source line is written here, not downloaded, and only that key may sign it.
# apt retries a stalled download after 30 seconds, five times, instead of waiting on it until the CI job times out.
FROM mcr.microsoft.com/mssql/server@sha256:11927f5edc5122658e90b3a80ee36e8aef779310bf771415c1d89271859c73fd
USER root
RUN echo "deb [arch=amd64 signed-by=/etc/apt/trusted.gpg.d/microsoft-prod.gpg] https://packages.microsoft.com/ubuntu/22.04/mssql-server-2022 jammy main" \
      > /etc/apt/sources.list.d/mssql-server-2022.list \
 && apt-get -o Acquire::Retries=5 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 update \
 && ACCEPT_EULA=Y apt-get -o Acquire::Retries=5 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 install -y --no-install-recommends mssql-server=16.0.4315.2-1 mssql-server-fts=16.0.4315.2-1 \
 && rm -rf /var/lib/apt/lists/*
USER mssql
