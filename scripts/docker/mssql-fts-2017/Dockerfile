# SQL Server 2017 with its Full-Text Search component, which search needs and the published image leaves out.
# Built by the oldest-databases workflow's test-mssql-oldest job and by `scripts/test-db start mssql-oldest`, from the
# same pinned image as before (Ubuntu 18.04; it runs as root, as the published image does).
#
# The full-text package must be the server's own build (14.0.3570.2): the image does not register mssql-server with
# dpkg, so the server package is installed at that same version too, or apt would bring in a newer engine than the
# digest pins. The image already trusts Microsoft's signing key (/etc/apt/trusted.gpg.d/microsoft-prod.gpg); the
# source line is written here, not downloaded, and only that key may sign it.
# apt retries a stalled download after 30 seconds, five times, instead of waiting on it until the CI job times out.
FROM mcr.microsoft.com/mssql/server@sha256:5f6fd78f8752390dbd3584b91dee463f1f4b2b30beef9af3fd35753d32940c52
RUN echo "deb [arch=amd64 signed-by=/etc/apt/trusted.gpg.d/microsoft-prod.gpg] https://packages.microsoft.com/ubuntu/18.04/mssql-server-2017 bionic main" \
      > /etc/apt/sources.list.d/mssql-server-2017.list \
 && apt-get -o Acquire::Retries=5 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 update \
 && ACCEPT_EULA=Y apt-get -o Acquire::Retries=5 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 install -y --no-install-recommends mssql-server=14.0.3570.2-2 mssql-server-fts=14.0.3570.2-2 \
 && rm -rf /var/lib/apt/lists/*
