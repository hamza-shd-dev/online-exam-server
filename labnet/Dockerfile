# Image used by every container in the isolated exam lab.
FROM python:3.12-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends iproute2 iptables tcpdump hping3 procps iputils-ping kmod \
 && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir psutil
WORKDIR /app
COPY . /app
# marker checked by the attack scripts: they refuse to run outside this lab image
ENV LAB_ISOLATED=1
CMD ["sleep", "infinity"]
