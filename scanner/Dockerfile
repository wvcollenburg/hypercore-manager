# Grype matches Linux packages against the distro security trackers; pinned by digest (multi-arch), so an update
# of the scanner is a deliberate change here, checked like every other pin
FROM anchore/grype:v0.122.1@sha256:35e6adfef62c2d04fa4995a30dd28829963ce62506c343bf3ed4ae9b5db1dadc AS grype

# the Debian release is named: a rebuild must not move to the next one unasked
FROM python:3.12-slim-trixie

COPY --from=grype /grype /usr/local/bin/grype

# Debian's security fixes on top of the base image, which can lag behind them
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*

WORKDIR /app
# standard library only: no pip packages to keep up to date
COPY *.py ./

RUN useradd -r -u 996 hcmscanner && mkdir -p /data && chown hcmscanner /data
USER hcmscanner
VOLUME /data

EXPOSE 8085

CMD ["python", "server.py"]
