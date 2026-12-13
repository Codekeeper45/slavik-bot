FROM ghcr.io/jo-inc/camofox-browser:1.13.0
RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources && \
    apt-get update && apt-get install -y --no-install-recommends nftables && rm -rf /var/lib/apt/lists/*
COPY start.sh /app/slavik-start.sh
ENTRYPOINT ["/bin/sh", "/app/slavik-start.sh"]
