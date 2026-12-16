FROM postgres:16
# Debian's security fixes on top of the base image, which can lag behind them (the database itself is unchanged)
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*

# Bake init scripts directly into the image so they are always present
# in /docker-entrypoint-initdb.d/ regardless of host OS or mount behaviour.
# Scripts run in filename order on a fresh (empty) data volume.
COPY init/*.sql /docker-entrypoint-initdb.d/
