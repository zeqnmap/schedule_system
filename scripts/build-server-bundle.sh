#!/usr/bin/env bash
set -euo pipefail

output_dir="${1:?Usage: bash scripts/build-server-bundle.sh OUTPUT_DIR}"
mkdir -p "$output_dir"
output_dir="$(cd "$output_dir" && pwd)"
cd "$(git rev-parse --show-toplevel)"

revision="$(git rev-parse HEAD)"
short_revision="${revision:0:12}"
image="elunavi:$short_revision"
bundle="elunavi-offline-$short_revision"
product_key="${ELUNAVI_PRODUCT_PUBLIC_KEY:-}"
if [[ -n "$product_key" ]]; then
  bundle="elunavi-product-$short_revision"
  image="elunavi-product:$short_revision"
fi
staging="$(mktemp -d "${TMPDIR:-/tmp}/elunavi.XXXXXXXX")"
trap 'rm -rf "$staging"' EXIT
mkdir -p "$staging/$bundle" "$staging/check"

git archive "$revision" | docker buildx build --platform linux/amd64 --provenance=false --load \
  --build-arg "ELUNAVI_PRODUCT_PUBLIC_KEY=$product_key" \
  --label "org.opencontainers.image.revision=$revision" --tag "$image" -
docker image save "$image" | gzip > "$staging/$bundle/elunavi-image.tar.gz"
git show "$revision:docker-compose.yml" > "$staging/$bundle/docker-compose.yml"
git show "$revision:docs/offline-server.md" > "$staging/$bundle/README.md"
git show "$revision:docs/elunavi.nginx.conf.example" > "$staging/$bundle/elunavi.nginx.conf.example"
git show "$revision:.env.example" | sed "s/^# ELUNAVI_IMAGE=elunavi:SHA$/ELUNAVI_IMAGE=$image/" > "$staging/$bundle/.env.example"
if [[ -n "$product_key" ]]; then
  git show "$revision:scripts/install-product.sh" > "$staging/$bundle/install.sh"
  git show "$revision:docs/product.md" > "$staging/$bundle/README.md"
  printf '%s\n' "$revision" > "$staging/$bundle/revision"
fi
git show "$revision:scripts/check-server-demo.py" > "$staging/check/check-server-demo.py"

docker image load -i "$staging/$bundle/elunavi-image.tar.gz"
test "$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$image")" = linux/amd64

# Keep the password and database created by the smoke test outside the bundle.
cp "$staging/$bundle/"{docker-compose.yml,.env.example} "$staging/check/"
(
  cd "$staging/check"
  project="elunavi-bundle-$(basename "$staging" | tr '[:upper:].' '[:lower:]-')"
  cat > compose.check.yml <<'YAML'
services:
  api:
    platform: linux/amd64
    volumes:
      - demo-data:/app/data
volumes:
  demo-data:
YAML
  export ELUNAVI_IMAGE="$image" ELUNAVI_DEMO=true ELUNAVI_BIND_ADDRESS=127.0.0.1
  export ELUNAVI_PORT=0 ADMIN_LOGIN=demo-admin SESSION_COOKIE_SECURE=0
  ADMIN_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_hex(18))')"
  export ADMIN_PASSWORD
  compose() {
    docker compose --env-file .env.example -f docker-compose.yml -f compose.check.yml -p "$project" "$@"
  }
  trap 'compose down --volumes >/dev/null 2>&1 || true' EXIT
  if ! compose up -d --no-build --pull never --wait --wait-timeout 120; then
    compose ps -a
    compose logs --tail=80 api
    exit 1
  fi
  ELUNAVI_CHECK_LICENSE="$product_key" python3 check-server-demo.py "http://$(compose port api 8000)"
)

COPYFILE_DISABLE=1 tar -cf "$staging/$bundle.tar" -C "$staging" "$bundle"
mv "$staging/$bundle.tar" "$output_dir/"
printf 'Bundle: %s/%s.tar\n' "$output_dir" "$bundle"
