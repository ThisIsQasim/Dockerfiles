FROM python:3.14-slim

RUN apt-get update && \
    apt-get upgrade -y && \
    DEBIAN_FRONTEND=noninteractive apt-get install -y \
    pkg-config \
    libsystemd-dev \
    gcc \
    patch && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir paho-mqtt systemd-python mppsolar[systemd]

# Fix PI18 replies whose CRC contains a comma. The build fails if this no longer
# applies: check whether upstream has fixed it, then update or remove the patch.
COPY pi18-crc-comma.patch /tmp/
RUN patch --forward --fuzz=0 -p1 \
    -d "$(python3 -c 'import sysconfig; print(sysconfig.get_path("purelib"))')" \
    < /tmp/pi18-crc-comma.patch

WORKDIR /etc/mpp-solar

CMD ["mpp-solar", "-C", "mpp-solar.conf", "--daemon"]
