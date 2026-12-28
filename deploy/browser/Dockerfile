FROM ghcr.io/jo-inc/camofox-browser:1.13.0
RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources && \
    apt-get update && apt-get install -y --no-install-recommends nftables && rm -rf /var/lib/apt/lists/*
COPY start.sh /app/slavik-start.sh
ENTRYPOINT ["/bin/sh", "/app/slavik-start.sh"]
COPY actions.mjs /app/slavik-actions.mjs
RUN sed -i '1i import { install as installSlavik } from "./slavik-actions.mjs";' /app/server.js && \
    sed -i '/^const server = app.listen/i installSlavik(app, {sessions, normalizeUserId, findTab, withTabLock, withUserLimit, pluginEvents});' /app/server.js && \
    grep -q '^installSlavik(app' /app/server.js && node --check /app/server.js && node --check /app/slavik-actions.mjs
# Pointer coordinates must match canvas strokes without interpolated cursor paths.
RUN sed -i 's/humanize: true,/humanize: false, window: [1280, 800],/;s/viewport: null,/viewport: {width: 1280, height: 800},/' /app/server.js
