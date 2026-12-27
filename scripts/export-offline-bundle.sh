#!/usr/bin/env bash
# ============================================================
# Dawn HIS 离线交付打包脚本
# ------------------------------------------------------------
# 功能：在联网环境构建全部镜像 -> 导出为 tar 包 -> 连同部署文件
#       打包为 offline-bundle/ 目录，供医院内网离线部署。
#
# 用法：
#   bash scripts/export-offline-bundle.sh
#   bash scripts/export-offline-bundle.sh --help
#
# 可选环境变量（签名四轨离线清单）：
#   DAWN_AIRGAP_SIGN_KEY            Ed25519 私钥 PEM 路径；设置后在打包末尾生成 airgap/
#   DAWN_AIRGAP_RELEASE_SEQ          发布序号（默认 1）
#   DAWN_AIRGAP_RELEASE_VERSION      发布版本（默认 3.1.0）
#   DAWN_AIRGAP_BASELINE_MANIFEST    上一版 manifest.json 路径（差分复用基线）
#
# 产物（offline-bundle/）：
#   images/              所有服务镜像的 docker save tar 包
#   deploy/              部署文件（compose、nginx、env 示例、脚本）
#   airgap/              可选：四轨签名清单、Ed25519 签名与差分包
#   load-images.sh       一键 docker load 导入脚本
#   README.txt           内网部署说明
# ============================================================

set -euo pipefail

usage() {
  sed -n '/^# 用法：/,/^# =====/p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

if [[ "${1:-}" == "--help" || "${1:-}" == "-h" ]]; then
  usage
  exit 0
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
BUNDLE_DIR="${ROOT_DIR}/offline-bundle"
STAGE_DIR="${ROOT_DIR}/offline-bundle.staging.$$"
IMAGES_DIR="${STAGE_DIR}/images"
DEPLOY_DIR="${STAGE_DIR}/deploy"
COMPOSE_BASE=(docker compose -f "${ROOT_DIR}/docker-compose.yml")
COMPOSE_OFFLINE=(docker compose -f "${ROOT_DIR}/docker-compose.yml" -f "${ROOT_DIR}/docker-compose.offline.yml")

cleanup() {
  if [[ -d "${STAGE_DIR}" ]]; then
    rm -rf "${STAGE_DIR}"
  fi
}
trap cleanup EXIT

cd "${ROOT_DIR}"
mkdir -p "${IMAGES_DIR}" "${DEPLOY_DIR}"

echo "[1/5] 构建离线编排所需全部服务镜像..."
"${COMPOSE_OFFLINE[@]}" build

echo "[2/5] 解析并校验离线部署所需镜像清单..."
mapfile -t IMAGES < <("${COMPOSE_OFFLINE[@]}" config --images | sed '/^[[:space:]]*$/d' | sort -u)
if [[ ${#IMAGES[@]} -eq 0 ]]; then
  echo "  ! 无法从 docker compose config --images 获取镜像清单" >&2
  exit 1
fi

POSTGRES_SOURCE="postgres:17-alpine"
POSTGRES_TARGET="dawn-his/db:17-alpine-offline"
if ! docker image inspect "${POSTGRES_SOURCE}" >/dev/null 2>&1; then
  echo "  -> 拉取基础数据库镜像 ${POSTGRES_SOURCE}"
  docker pull "${POSTGRES_SOURCE}"
fi
docker tag "${POSTGRES_SOURCE}" "${POSTGRES_TARGET}"

MISSING=0
for image in "${IMAGES[@]}"; do
  if ! docker image inspect "${image}" >/dev/null 2>&1; then
    echo "  ! 缺少必需镜像：${image}" >&2
    MISSING=1
  fi
done
if [[ ${MISSING} -ne 0 ]]; then
  echo "  ! 镜像清单校验失败，终止离线包导出（绝不交付残缺离线包）" >&2
  exit 1
fi
printf '  必需镜像：\n'
printf '    - %s\n' "${IMAGES[@]}"

echo "[3/5] 导出镜像 tar 包..."
for image in "${IMAGES[@]}"; do
  safe_name="$(echo "${image}" | tr '/:' '--')"
  echo "  -> 导出 ${image}"
  docker save "${image}" -o "${IMAGES_DIR}/${safe_name}.tar"
  if [[ ! -s "${IMAGES_DIR}/${safe_name}.tar" ]]; then
    echo "  ! 镜像导出文件为空或失败：${image}" >&2
    exit 1
  fi
done

echo "[4/5] 拷贝部署文件..."
cp "${ROOT_DIR}/docker-compose.yml" \
  "${ROOT_DIR}/docker-compose.prod.yml" \
  "${ROOT_DIR}/docker-compose.offline.yml" \
  "${ROOT_DIR}/docker-compose.llm.example.yml" \
  "${ROOT_DIR}/.env.example" \
  "${ROOT_DIR}/Makefile" \
  "${DEPLOY_DIR}/"
cp -r "${ROOT_DIR}/deploy" "${DEPLOY_DIR}/deploy"
cp -r "${ROOT_DIR}/backend" "${DEPLOY_DIR}/backend"
cp -r "${ROOT_DIR}/simulator" "${DEPLOY_DIR}/simulator"
cp -r "${ROOT_DIR}/frontend" "${DEPLOY_DIR}/frontend"
mkdir -p "${DEPLOY_DIR}/scripts"
cp "${ROOT_DIR}/scripts/airgap_common.py" \
  "${ROOT_DIR}/scripts/airgap_repo_store.py" \
  "${ROOT_DIR}/scripts/airgap_pack.py" \
  "${ROOT_DIR}/scripts/dawn_repo_import.py" \
  "${DEPLOY_DIR}/scripts/"

echo "[5/5] 生成内网导入脚本与说明..."
cat > "${STAGE_DIR}/load-images.sh" <<'EOF'
#!/usr/bin/env bash
# 在内网主机执行本脚本导入全部镜像
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
shopt -s nullglob
tars=(images/*.tar)
if [[ ${#tars[@]} -eq 0 ]]; then
  echo "未找到任何镜像 tar 包" >&2
  exit 1
fi
for f in "${tars[@]}"; do
  echo "导入 ${f} ..."
  docker load -i "${f}"
done
echo "镜像导入完成，可执行：docker compose -f deploy/docker-compose.yml -f deploy/docker-compose.offline.yml up -d --no-build"
EOF
chmod +x "${STAGE_DIR}/load-images.sh"

cat > "${STAGE_DIR}/README.txt" <<'EOF'
Dawn HIS 离线部署说明
=====================
1. 将整个 offline-bundle/ 目录拷贝到目标内网主机。
2. 执行：bash load-images.sh    # 导入全部镜像
3. 复制 .env.example 为 .env 并修改数据库密码、SECRET_KEY 等敏感项。
4. 启动：
   docker compose -f deploy/docker-compose.yml -f deploy/docker-compose.offline.yml up -d --no-build
5. 访问 http://<主机IP>:8080
6. 离线包验签导入（dawn-repo，防降级）：
   若离线包包含 airgap/ 目录，说明已由 DAWN_AIRGAP_SIGN_KEY 签发四轨签名清单与 Ed25519 签名。
   请将发布方预置公钥 pub.pem 提前放入内网主机，然后执行：
   python3 deploy/scripts/dawn_repo_import.py \
     --bundle airgap --repo-dir /var/lib/dawn-his/repo --pubkey /etc/dawn-his/pub.pem
   导入器会先验签，再校验制品 SHA-256，并强制 release_seq 单调递增防止降级重放；
   可使用 --dry-run 预检，受控回退须使用签名回退令牌 --allow-rollback-token。
EOF

if [[ -n "${DAWN_AIRGAP_SIGN_KEY:-}" ]]; then
  echo "[6/6] 签发四轨签名清单与 Ed25519 签名..."
  AIRGAP_ARGS=(
    pack
    --source-dir "${STAGE_DIR}"
    --out-dir "${STAGE_DIR}/airgap"
    --private-key "${DAWN_AIRGAP_SIGN_KEY}"
    --release-seq "${DAWN_AIRGAP_RELEASE_SEQ:-1}"
    --release-version "${DAWN_AIRGAP_RELEASE_VERSION:-3.1.0}"
  )
  if [[ -n "${DAWN_AIRGAP_BASELINE_MANIFEST:-}" ]]; then
    AIRGAP_ARGS+=(--baseline-manifest "${DAWN_AIRGAP_BASELINE_MANIFEST}")
  fi
  python3 "${SCRIPT_DIR}/airgap_pack.py" "${AIRGAP_ARGS[@]}"
fi

rm -rf "${BUNDLE_DIR}"
mv "${STAGE_DIR}" "${BUNDLE_DIR}"
trap - EXIT

echo ""
echo "完成！离线交付包位于：${BUNDLE_DIR}"
echo "  - 镜像 tar 包：${BUNDLE_DIR}/images"
echo "  - 部署文件：${BUNDLE_DIR}/deploy"
echo "  - 导入脚本：${BUNDLE_DIR}/load-images.sh"
