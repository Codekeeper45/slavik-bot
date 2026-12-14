#!/bin/sh
# Run as the bot service account after building slavik-browser:1.13.0-4.
set -eu
umask 077
dir="$HOME/.config/slavik-browser"
mkdir -p "$dir"
if [ ! -s "$dir/access" ]; then
    python3 -c 'import secrets; print("CAMOFOX_ACCESS_KEY="+secrets.token_hex(32))' >"$dir/access"
fi
docker network inspect slavik-web >/dev/null 2>&1 || docker network create slavik-web
docker run -d --name "${NAME:-slavik-browser}" --network slavik-web --restart unless-stopped \
    --cap-drop ALL --cap-add NET_ADMIN --cap-add SETPCAP --security-opt no-new-privileges \
    --env-file "$dir/access" -p 127.0.0.1:${PORT:-9381}:9377 --memory 1600m --cpus=1.6 \
    --shm-size=256m --pids-limit 384 --log-opt max-size=5m --log-opt max-file=2 \
    -e CAMOFOX_BIND_HOST=0.0.0.0 -e CAMOFOX_PORT=9377 -e NODE_ENV=production \
    -e CAMOFOX_DISABLE_DEFAULT_ADDONS=1 -e SESSION_TIMEOUT_MS=600000 -e TAB_INACTIVITY_MS=600000 \
    -e MAX_SESSIONS=12 -e MAX_TABS_PER_SESSION=8 -e MAX_TABS_GLOBAL=32 \
    -e BROWSER_IDLE_TIMEOUT_MS=600000 -e TZ=Asia/Almaty slavik-browser:1.13.0-4
