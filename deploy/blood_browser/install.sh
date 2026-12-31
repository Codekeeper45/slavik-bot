#!/bin/sh
# Run as the bot service account so the container can read its private token.
set -eu
umask 077
dir="$HOME/.config/slavik-blood-browser"
mkdir -p "$dir"
chmod 700 "$dir"
if [ ! -s "$dir/token" ]; then
    python3 -c 'import secrets; print(secrets.token_hex(32))' >"$dir/token"
fi
chmod 600 "$dir/token"
docker network inspect slavik-web >/dev/null 2>&1 || docker network create slavik-web
docker run -d --name "${NAME:-slavik-blood-browser}" --network slavik-web --restart unless-stopped --init \
    --user "$(id -u):$(id -g)" --read-only --cap-drop ALL --security-opt no-new-privileges \
    --tmpfs /tmp:rw,noexec,nosuid,size=128m \
    --memory "${MEMORY:-1536m}" --cpus "${CPUS:-2.5}" --pids-limit 256 \
    --log-opt max-size=5m --log-opt max-file=2 -p "127.0.0.1:${PORT:-9382}:9382" \
    --mount "type=bind,src=$dir/token,dst=/run/token,readonly" \
    "${IMAGE:-ghcr.io/context-dot-dev/blood-browser:0.1.14}" \
    serve --host 0.0.0.0 --port 9382 --workers "${WORKERS:-5}" --in-flight "${IN_FLIGHT:-10}" \
    --warm-workers --memory-mb "${WORKER_MEM_MB:-256}" --max-pages 150 --timeout-ms 18000 \
    --block-private-networks --token-file /run/token
