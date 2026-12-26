#!/usr/bin/env bash
# Run from the extracted, licensed server bundle.
set -euo pipefail
umask 077

bundle="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
target="${1:?Usage: bash install.sh INSTALL_DIRECTORY [BIND_ADDRESS] [PORT]}"
bind="${2:-127.0.0.1}"
port="${3:-18081}"
revision="$(cat "$bundle/revision")"
[[ "$revision" =~ ^[0-9a-f]{40}$ ]]
image="elunavi-product:${revision:0:12}"
case "$bind" in *[!0-9.]*|'') echo "Use an IPv4 bind address." >&2; exit 1 ;; esac
[[ "$port" =~ ^[1-9][0-9]{0,4}$ && "$port" -le 65535 ]] || { echo "Invalid port." >&2; exit 1; }

mkdir -p "$target"
target="$(cd "$target" && pwd -P)"
project="elunavi-product-$(basename "$target")"
[[ "$project" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || { echo "Use a lowercase installation directory name." >&2; exit 1; }
exec 9>"$target/.install.lock"
flock -n 9 || { echo "An ELUNAVI installation is already running." >&2; exit 1; }

privilege=(env)
if ! docker info >/dev/null 2>&1; then privilege=(sudo env); fi
"${privilege[@]}" docker compose version >/dev/null
"${privilege[@]}" docker image load -i "$bundle/elunavi-image.tar.gz"
[[ "$("${privilege[@]}" docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image")" == "$revision" ]] ||
  { echo "The image does not match the selected release." >&2; exit 1; }

mkdir -p "$target/data"
if [[ ! -e "$target/.env" ]]; then
  password="$(openssl rand -hex 18)"
  cat > "$target/.env" <<ENV
ELUNAVI_DEMO=false
ELUNAVI_DATA_DIR=./data
ELUNAVI_BIND_ADDRESS=$bind
ELUNAVI_PORT=$port
ADMIN_LOGIN=admin
ADMIN_PASSWORD=$password
SESSION_COOKIE_SECURE=0
ENV
fi
compose() {
  local selected_image="$1" config="$2"
  shift 2
  "${privilege[@]}" ELUNAVI_IMAGE="$selected_image" docker compose --env-file "$target/.env" \
    --project-directory "$target" -p "$project" -f "$config" "$@"
}
candidate() { compose "$image" "$bundle/docker-compose.yml" "$@"; }
candidate config --quiet
previous="$(candidate ps -q api)"
previous_image=
if [[ -n "$previous" ]]; then
  previous_image="$("${privilege[@]}" docker inspect --format '{{.Config.Image}}' "$previous")"
fi

if [[ ! -e "$target/docker-compose.yml" ]]; then
  candidate run --rm --no-deps --pull never --entrypoint sh -e ELUNAVI_INIT_EMPTY=true api -c \
    'if [ ! -e /app/data/schedule.db ]; then exec python -c "from backend.app.container_start import prepare; prepare()"; fi'
fi
candidate run --rm --no-deps --pull never --entrypoint python api -m backend.app.migrate --check
if ! candidate up -d --no-build --pull never --wait --wait-timeout 120; then
  candidate logs --tail=80 api >&2
  if [[ -n "$previous_image" && -f "$target/docker-compose.yml" ]]; then
    compose "$previous_image" "$target/docker-compose.yml" up -d --no-build --pull never --wait --wait-timeout 120
  fi
  exit 1
fi
cp "$bundle/docker-compose.yml" "$target/docker-compose.yml.next"
mv "$target/docker-compose.yml.next" "$target/docker-compose.yml"
printf 'ELUNAVI %s: http://%s/\n' "$revision" "$(candidate port api 8000)"
printf 'Initial owner credentials are in %s/.env (read locally).\n' "$target"
