FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MPLBACKEND=Agg \
    MPLCONFIGDIR=/tmp/mpl \
    IPYTHONDIR=/tmp/ipython \
    HOME=/workspace

COPY site_packages /usr/local/lib/python3.12/site-packages
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir imageio \
    && useradd -m -u 10001 -s /bin/sh sandbox && mkdir -p /workspace /app && chown -R sandbox:sandbox /workspace /app

USER sandbox
WORKDIR /workspace
