FROM influxdb:2.10.3
# Debian's security fixes on top of the base image, which can lag behind them (the database itself is unchanged)
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*
COPY init.sh /docker-entrypoint-initdb.d/init.sh
RUN chmod +x /docker-entrypoint-initdb.d/init.sh