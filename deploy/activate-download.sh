#!/usr/bin/env bash
set -Eeuo pipefail

DEPLOY_SHA="${1:?missing deploy sha}"
ARCHIVE="${2:?missing download site archive}"
ASSET_URL="${3:?missing client asset url}"
ASSET_SHA="${4:?missing client asset sha256}"
ASSET_FILENAME="${5:?missing client asset filename}"
APP_ROOT="${APP_ROOT:-/opt/campus-relay}"
SITE_ROOT="${SITE_ROOT:-${APP_ROOT}/download-site}"
RELEASES_DIR="${SITE_ROOT}/releases"
CURRENT_LINK="${SITE_ROOT}/current"
NGINX_CONFIG_FILE="/etc/nginx/sites-available/download-orlyn"
NGINX_LINK="/etc/nginx/sites-enabled/download-orlyn"
CLOUDFLARED_CONFIG="/etc/cloudflared/config.yml"
KEEP_RELEASES="${KEEP_RELEASES:-3}"

if [[ ! "${DEPLOY_SHA}" =~ ^[0-9a-f]{40}$ ]]; then
  echo "deploy sha must be 40 lowercase hex" >&2
  exit 2
fi
if [[ ! -f "${ARCHIVE}" ]]; then
  echo "missing download site archive: ${ARCHIVE}" >&2
  exit 1
fi

WORK_DIR="$(mktemp -d)"
cleanup() { rm -rf -- "${WORK_DIR}"; }
trap cleanup EXIT
tar -xzf "${ARCHIVE}" -C "${WORK_DIR}"
if [[ ! -f "${WORK_DIR}/index.html" || ! -f "${WORK_DIR}/releases.json" || ! -s "${WORK_DIR}/releases.json.sig" ]]; then
  echo "download site archive is missing index.html, releases.json, or a non-empty releases.json.sig" >&2
  exit 1
fi
if [[ ! "$(tr -d '\r\n' < "${WORK_DIR}/releases.json.sig")" =~ ^[A-Za-z0-9+/]+={0,2}$ ]]; then
  echo "download site archive has an invalid releases.json.sig (expected single-line Base64)" >&2
  exit 1
fi
if [[ ! "${ASSET_FILENAME}" =~ ^CampusRelayClient-[A-Za-z0-9._-]+-win-x64\.zip$ ]]; then
  echo "invalid client asset filename" >&2
  exit 2
fi
if [[ ! "${ASSET_SHA}" =~ ^[0-9a-f]{64}$ ]]; then
  echo "invalid client asset sha256" >&2
  exit 2
fi
ASSET_PATH="${WORK_DIR}/${ASSET_FILENAME}"
DOWNLOADED=0
for prefix in "https://gh-proxy.com/" "https://gh-proxy.org/" "https://gh.ddlc.top/" "https://ghfile.geekertao.top/" ""; do
  source_url="${prefix}${ASSET_URL}"
  echo "downloading client asset: ${source_url}"
  rm -f -- "${ASSET_PATH}"
  if curl -fL --retry 1 --retry-delay 1 --connect-timeout 15 --max-time 180 --speed-time 20 --speed-limit 50000 "${source_url}" -o "${ASSET_PATH}"; then
    actual="$(sha256sum "${ASSET_PATH}" | awk '{print $1}')"
    if [[ "${actual}" == "${ASSET_SHA}" ]]; then DOWNLOADED=1; break; fi
    echo "SHA-256 mismatch from ${prefix:-GitHub official}; trying next source" >&2
  else
    echo "download failed from ${prefix:-GitHub official}; trying next source" >&2
  fi
done
if [[ "${DOWNLOADED}" -ne 1 ]]; then
  echo "could not download client asset or SHA-256 verification failed" >&2
  exit 1
fi
echo "client asset downloaded and verified: ${ASSET_FILENAME}"

sudo install -d -o campusrelay -g campusrelay -m 755 "${SITE_ROOT}" "${RELEASES_DIR}"
NEW_RELEASE="${RELEASES_DIR}/${DEPLOY_SHA}"
sudo rm -rf -- "${NEW_RELEASE}"
sudo install -d -o campusrelay -g campusrelay -m 755 "${NEW_RELEASE}" "${NEW_RELEASE}/files"
sudo cp "${WORK_DIR}/index.html" "${WORK_DIR}/releases.json" "${WORK_DIR}/releases.json.sig" "${NEW_RELEASE}/"
sudo cp "${ASSET_PATH}" "${NEW_RELEASE}/files/${ASSET_FILENAME}"
sudo chown -R campusrelay:campusrelay "${NEW_RELEASE}"
sudo chmod -R u=rwX,go=rX "${NEW_RELEASE}"

PREVIOUS_TARGET=""
if [[ -L "${CURRENT_LINK}" ]]; then PREVIOUS_TARGET="$(readlink "${CURRENT_LINK}")"; fi
NEXT_LINK="${CURRENT_LINK}.next"
sudo rm -f -- "${NEXT_LINK}"
sudo ln -s -- "${NEW_RELEASE}" "${NEXT_LINK}"
sudo mv -Tf -- "${NEXT_LINK}" "${CURRENT_LINK}"
echo "download site release active: ${DEPLOY_SHA}"

sudo tee "${NGINX_CONFIG_FILE}" >/dev/null <<'NGINX'
server {
    listen 80;
    server_name download.orlyn.top;
    root /opt/campus-relay/download-site/current;
    index index.html;
    charset utf-8;

    location / {
        try_files $uri $uri/ =404;
    }

    location = /releases.json {
        add_header Cache-Control "no-cache, no-store, must-revalidate";
        try_files $uri =404;
    }

    location = /releases.json.sig {
        add_header Cache-Control "no-cache, no-store, must-revalidate";
        try_files $uri =404;
    }

    location /files/ {
        add_header Cache-Control "public, max-age=3600";
        try_files $uri =404;
    }

    location = /health {
        default_type text/plain;
        return 200 "ok\n";
    }
}
NGINX
sudo ln -sfn "${NGINX_CONFIG_FILE}" "${NGINX_LINK}"
sudo nginx -t
sudo systemctl reload nginx
echo "download nginx vhost active"

if ! sudo grep -q '^  - hostname: download.orlyn.top$' "${CLOUDFLARED_CONFIG}"; then
  sudo cp -a "${CLOUDFLARED_CONFIG}" "${CLOUDFLARED_CONFIG}.bak-$(date -u +%Y%m%dT%H%M%SZ)"
  sudo python3 - "${CLOUDFLARED_CONFIG}" <<'PY'
import sys
from pathlib import Path
p = Path(sys.argv[1])
text = p.read_text()
block = "  - hostname: download.orlyn.top\n    service: http://localhost:80\n"
marker = "  - service: http_status:404"
if "hostname: download.orlyn.top" not in text:
    if marker not in text:
        raise SystemExit("cloudflared config missing catch-all ingress rule")
    p.write_text(text.replace(marker, block + marker, 1))
PY
  echo "cloudflared ingress added; scheduling a delayed restart"
  sudo systemd-run --quiet --collect --unit="campusrelay-download-tunnel-${DEPLOY_SHA:0:12}" --on-active=4s /bin/systemctl restart cloudflared.service
else
  echo "cloudflared ingress already present"
fi

mapfile -t releases < <(find "${RELEASES_DIR}" -mindepth 1 -maxdepth 1 -type d -printf '%T@ %p\n' | sort -rn | cut -d' ' -f2-)
if (( ${#releases[@]} > KEEP_RELEASES )); then
  for old in "${releases[@]:KEEP_RELEASES}"; do
    if [[ "${old}" != "${NEW_RELEASE}" && "${old}" != "${PREVIOUS_TARGET}" ]]; then
      sudo rm -rf -- "${old}"
    fi
  done
fi
echo "download site deploy complete"