#!/usr/bin/env bash
set -Eeuo pipefail

# 原子发布 CampusRelay Web 构建产物。
# 用法: bash deploy/activate-web.sh <40位提交SHA> <服务上的tar.gz路径>

DEPLOY_SHA="${1:?missing deploy sha}"
ARCHIVE="${2:?missing web archive}"
APP_ROOT="${APP_ROOT:-/opt/campus-relay}"
FRONTEND_DIR="${FRONTEND_DIR:-${APP_ROOT}/frontend}"
RELEASES_DIR="${RELEASES_DIR:-${FRONTEND_DIR}/releases}"
CURRENT_LINK="${CURRENT_LINK:-${FRONTEND_DIR}/dist}"
PUBLIC_URL="${PUBLIC_URL:-https://cr.orlyn.top}"
KEEP_RELEASES="${KEEP_RELEASES:-5}"

if [[ ! "${DEPLOY_SHA}" =~ ^[0-9a-f]{40}$ ]]; then
    echo "用法: $0 <40位Git提交SHA> <tar.gz路径>" >&2
    exit 2
fi
if [[ ! -f "${ARCHIVE}" ]]; then
    echo "找不到前端构建包: ${ARCHIVE}" >&2
    exit 1
fi

WORK_DIR="$(mktemp -d)"
cleanup() { rm -rf -- "${WORK_DIR}"; }
trap cleanup EXIT
tar -xzf "${ARCHIVE}" -C "${WORK_DIR}"
if [[ ! -f "${WORK_DIR}/index.html" || ! -d "${WORK_DIR}/assets" ]]; then
    echo "前端构建包缺少 index.html 或 assets/" >&2
    exit 1
fi

sudo install -d -m 755 "${RELEASES_DIR}"
NEW_RELEASE="${RELEASES_DIR}/${DEPLOY_SHA}"
sudo rm -rf -- "${NEW_RELEASE}"
sudo install -d -m 755 "${NEW_RELEASE}"
sudo cp -a "${WORK_DIR}/." "${NEW_RELEASE}/"
sudo chown -R campusrelay:campusrelay "${NEW_RELEASE}"
sudo chmod -R u=rwX,go=rX "${NEW_RELEASE}"

PREVIOUS_TARGET=""
if [[ -L "${CURRENT_LINK}" ]]; then
    PREVIOUS_TARGET="$(readlink "${CURRENT_LINK}")"
elif [[ -d "${CURRENT_LINK}" ]]; then
    # 第一次发布时，/frontend/dist 还是旧静态站点目录；保留旧目录用于回滚。
    LEGACY_DIR="${FRONTEND_DIR}/dist.legacy-$(date -u +%Y%m%dT%H%M%SZ)"
    sudo mv -- "${CURRENT_LINK}" "${LEGACY_DIR}"
    PREVIOUS_TARGET="${LEGACY_DIR}"
fi

NEXT_LINK="${CURRENT_LINK}.next"
sudo rm -f -- "${NEXT_LINK}"
sudo ln -s -- "${NEW_RELEASE}" "${NEXT_LINK}"
sudo mv -Tf -- "${NEXT_LINK}" "${CURRENT_LINK}"
echo "已切换前端版本: ${CURRENT_LINK} -> ${NEW_RELEASE}"

rollback_web() {
    if [[ -n "${PREVIOUS_TARGET}" && -e "${PREVIOUS_TARGET}" ]]; then
        sudo rm -f -- "${NEXT_LINK}"
        sudo ln -s -- "${PREVIOUS_TARGET}" "${NEXT_LINK}"
        sudo mv -Tf -- "${NEXT_LINK}" "${CURRENT_LINK}"
        echo "已回滚前端到: ${PREVIOUS_TARGET}" >&2
    else
        echo "没有可回滚的旧前端版本" >&2
    fi
}

verify_local() {
    local page asset
    page="$(curl -fsS --max-time 10 -H 'Host: cr.orlyn.top' http://127.0.0.1/)" || return 1
    grep -q 'assets/index-' <<< "${page}" || return 1
    asset="$(grep -oE '/assets/index-[^" ]+\.js' <<< "${page}" | head -n 1)"
    [[ -n "${asset}" ]] || return 1
    curl -fsS --max-time 10 -H 'Host: cr.orlyn.top' "http://127.0.0.1${asset}" -o /dev/null || return 1
    curl -fsS --max-time 10 -H 'Host: cr.orlyn.top' http://127.0.0.1/login | grep -q 'assets/index-' || return 1
}

verify_public() {
    local page asset
    page="$(curl -fsS --max-time 10 -H 'Cache-Control: no-cache' "${PUBLIC_URL}/?v=${DEPLOY_SHA}")" || return 1
    grep -q 'assets/index-' <<< "${page}" || return 1
    asset="$(grep -oE '/assets/index-[^" ]+\.js' <<< "${page}" | head -n 1)"
    [[ -n "${asset}" ]] || return 1
    curl -fsS --max-time 10 "${PUBLIC_URL}${asset}" -o /dev/null || return 1
    curl -fsS --max-time 10 "${PUBLIC_URL}/login" | grep -q 'assets/index-' || return 1
}

if ! verify_local; then
    echo "本机 Nginx 验证失败" >&2
    rollback_web
    exit 1
fi

PUBLIC_OK=0
for attempt in $(seq 1 10); do
    if verify_public; then
        PUBLIC_OK=1
        break
    fi
    echo "等待公网生效 (${attempt}/10)..."
    sleep 2
done
if (( PUBLIC_OK == 0 )); then
    echo "公网验证失败" >&2
    rollback_web
    exit 1
fi

rm -f -- "${ARCHIVE}"
# 只保留最近若干发布；不删除当前版本与仍用于回滚的上一个版本。
mapfile -t releases < <(find "${RELEASES_DIR}" -mindepth 1 -maxdepth 1 -type d -printf '%T@ %p\n' | sort -rn | cut -d' ' -f2-)
if (( ${#releases[@]} > KEEP_RELEASES )); then
    for old in "${releases[@]:KEEP_RELEASES}"; do
        if [[ "${old}" != "${NEW_RELEASE}" && "${old}" != "${PREVIOUS_TARGET}" ]]; then
            sudo rm -rf -- "${old}"
        fi
    done
fi
echo "前端部署成功: ${DEPLOY_SHA}"
