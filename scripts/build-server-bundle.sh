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
platform="${ELUNAVI_BUNDLE_PLATFORM:-linux/amd64}"
staging="$(mktemp -d "${TMPDIR:-/tmp}/elunavi.XXXXXXXX")"
trap 'rm -rf "$staging"' EXIT
mkdir -p "$staging/$bundle" "$staging/check"

git archive "$revision" | docker buildx build --platform "$platform" --provenance=false --load \
  --label "org.opencontainers.image.revision=$revision" --tag "$image" -
docker image save "$image" | gzip > "$staging/$bundle/elunavi-image.tar.gz"
git show "$revision:docker-compose.yml" > "$staging/$bundle/docker-compose.yml"
git show "$revision:docs/offline-server.md" > "$staging/$bundle/README.md"
git show "$revision:docs/elunavi.nginx.conf.example" > "$staging/$bundle/elunavi.nginx.conf.example"
git show "$revision:.env.example" | sed "s/^# ELUNAVI_IMAGE=elunavi:SHA$/ELUNAVI_IMAGE=$image/" > "$staging/$bundle/.env.example"
git show "$revision:scripts/check-server-install.py" > "$staging/check/check-server-install.py"

docker image load -i "$staging/$bundle/elunavi-image.tar.gz"
test "$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$image")" = "$platform"

# Exercise the shipped installer against a local origin and isolated Compose project.
source_dir="$(pwd)"
(
  cd "$staging/check"
  git init --bare origin.git >/dev/null
  git -C "$source_dir" push "$PWD/origin.git" "$revision:refs/heads/main"
  git clone --branch main origin.git installation
  cd installation

  ELUNAVI_PROJECT_NAME="elunavi-bundle-$(basename "$staging" | tr '[:upper:].' '[:lower:]-')"
  export ELUNAVI_PROJECT_NAME ELUNAVI_DATA_DIR="$PWD/data" ELUNAVI_BIND_ADDRESS=127.0.0.1 ELUNAVI_PORT=0
  export ADMIN_LOGIN=install-owner SESSION_COOKIE_SECURE=0
  ADMIN_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_hex(18))')"
  export ADMIN_PASSWORD
  compose() {
    docker compose --env-file .env -p "$ELUNAVI_PROJECT_NAME" "$@"
  }
  cleanup_check() {
    compose down >/dev/null 2>&1 || true
    if [[ -d data ]]; then
      docker run --rm --entrypoint chown -v "$PWD/data:/check" "$image" -R "$(id -u):$(id -g)" /check
    fi
  }
  trap cleanup_check EXIT

  bash scripts/deploy-from-github.sh --init-empty
  python3 ../check-server-install.py "http://$(compose port api 8000)" empty
  if bash scripts/deploy-from-github.sh --init-empty; then
    printf '%s\n' 'Repeated initialization unexpectedly succeeded.' >&2
    exit 1
  fi
  python3 ../check-server-install.py "http://$(compose port api 8000)" preserved

  # Simulate the next published image without publishing anything from CI.
  git -c user.name=CI -c user.email=ci@localhost commit --allow-empty -m 'Verify a subsequent deployment'
  next_revision="$(git rev-parse HEAD)"
  next_image="elunavi:${next_revision:0:12}"
  printf 'FROM %s\nLABEL org.opencontainers.image.revision="%s"\n' "$image" "$next_revision" |
    docker buildx build --load --platform "$platform" --tag "$next_image" -
  git push origin main
  git checkout --detach "$revision"
  git branch -f main "$revision"
  git checkout main

  bash scripts/deploy-from-github.sh
  test "$(git rev-parse HEAD)" = "$next_revision"
  test "$(docker inspect --format '{{.Config.Image}}' "$(compose ps -q api)")" = "$next_image"
  docker run --rm --entrypoint sh -v "$PWD/data:/check:ro" "$next_image" \
    -ec 'test -f "$(find /check -maxdepth 1 -name "schedule.db.pre-deploy-*.bak" -print -quit)"'
  python3 ../check-server-install.py "http://$(compose port api 8000)" preserved
)

COPYFILE_DISABLE=1 tar -cf "$staging/$bundle.tar" -C "$staging" "$bundle"
mv "$staging/$bundle.tar" "$output_dir/"
printf 'Bundle: %s/%s.tar\n' "$output_dir" "$bundle"
