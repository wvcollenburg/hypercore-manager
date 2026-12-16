# the Debian release is named: package names (apt) differ between releases, and a rebuild must not
# move to the next one unasked
FROM python:3.12-slim-trixie

WORKDIR /app

# Debian's security fixes on top of the base image, which can lag behind them
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*

COPY requirements.txt constraints.txt ./
# constraints.txt: every transitive package at the version this release was tested with
RUN pip install --no-cache-dir -r requirements.txt -c constraints.txt

COPY . .

RUN useradd -r -u 998 hcmbackup
USER hcmbackup

EXPOSE 8082

# single process on purpose: APScheduler lives in it, a second worker would fire backups twice
CMD ["python", "backup.py"]
