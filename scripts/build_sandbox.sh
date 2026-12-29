#!/usr/bin/env bash
# Unified reproducible build chain for Slavik's isolated Python Docker sandbox:
#   sandbox_image/Dockerfile        -> slavik-sandbox:v4.3-base
#   sandbox_image/Dockerfile.extend -> slavik-sandbox:latest
#   sandbox_image/Dockerfile.v5     -> slavik-sandbox:v5
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IMG_DIR="${ROOT_DIR}/sandbox_image"
ENGINE="${CONTAINER_ENGINE:-docker}"
DRY_RUN=0

for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    --podman) ENGINE="podman" ;;
    *) echo "Usage: $0 [--dry-run] [--podman]" >&2; exit 2 ;;
  esac
done

run_cmd() {
  echo "+ $*"
  if [[ "$DRY_RUN" -eq 0 ]]; then
    "$@"
  fi
}

if [[ ! -d "${IMG_DIR}" ]]; then
  echo "ERROR: sandbox_image directory not found at ${IMG_DIR}" >&2
  exit 1
fi

# Reproducible clean-checkout guard: if gitignored offline wheel/site_packages cache is absent,
# create an empty directory so COPY doesn't abort and base image falls back to pip packages.
if [[ ! -d "${IMG_DIR}/site_packages" ]]; then
  mkdir -p "${IMG_DIR}/site_packages"
fi

echo "==> Building Slavik Sandbox chain via ${ENGINE} (context: ${IMG_DIR})"
run_cmd "${ENGINE}" build -f "${IMG_DIR}/Dockerfile"        -t slavik-sandbox:v4.3-base "${IMG_DIR}"
run_cmd "${ENGINE}" build -f "${IMG_DIR}/Dockerfile.extend" -t slavik-sandbox:latest    "${IMG_DIR}"
run_cmd "${ENGINE}" build -f "${IMG_DIR}/Dockerfile.v5"     -t slavik-sandbox:v5        "${IMG_DIR}"
echo "==> Done: slavik-sandbox:v5 is ready."
