#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
project_dir="$(pwd -P)"
repository="zeqnmap/schedule_system"
project="${ELUNAVI_PROJECT_NAME:-elunavi-college}"

fail() { printf '%s\n' "$*" >&2; exit 1; }

test -f .env || fail "Create .env from .env.example and configure the ELUNAVI installation first."
[[ "$(git branch --show-current)" == main ]] || fail "Check out the main branch first."

exec 9>"$(git rev-parse --absolute-git-dir)/elunavi-deploy.lock"
flock -n 9 || fail "Another ELUNAVI deployment is running."
[[ -z "$(git status --porcelain --untracked-files=no)" ]] || fail "Commit or restore tracked changes before deploying."

docker_command=(docker)
if ! docker info >/dev/null 2>&1; then
  docker_command=(sudo docker)
fi
"${docker_command[@]}" compose version >/dev/null

git fetch --no-tags origin main
revision="$(git rev-parse FETCH_HEAD)"
git merge-base --is-ancestor HEAD "$revision" || fail "Local main cannot be fast-forwarded to origin/main."
short_revision="${revision:0:12}"
image="elunavi:$short_revision"
bundle="elunavi-offline-$short_revision"
tmp_dir="$(mktemp -d)"
trap 'rm -rf "$tmp_dir"' EXIT

if [[ "$("${docker_command[@]}" image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image" 2>/dev/null || true)" != "$revision" ]]; then
  # A release that was not ready during an earlier deployment can leave a cached 404.
  download_url="https://github.com/$repository/releases/download/elunavi-server-$revision/$bundle.tar"
  if ! curl --fail --silent --show-error --location --retry 2 \
    --output "$tmp_dir/$bundle.tar" \
    "$download_url?download=1&requested=$(date +%s)" ||
    [[ ! -s "$tmp_dir/$bundle.tar" ]]; then
    fail "Cannot download the verified image for $short_revision. Check the GitHub Actions run and the connection to GitHub Releases."
  fi
  tar -xOf "$tmp_dir/$bundle.tar" "$bundle/elunavi-image.tar.gz" > "$tmp_dir/elunavi-image.tar.gz"
  "${docker_command[@]}" image load -i "$tmp_dir/elunavi-image.tar.gz"
fi
[[ "$("${docker_command[@]}" image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image")" == "$revision" ]] ||
  fail "The image revision does not match origin/main."

git show "$revision:docker-compose.yml" > "$tmp_dir/compose.yml"
compose() {
  local image_name="$1" compose_file="$2"
  shift 2
  if [[ "${docker_command[0]}" == sudo ]]; then
    sudo env "ELUNAVI_IMAGE=$image_name" docker compose --project-directory "$project_dir" \
      --env-file "$project_dir/.env" -p "$project" -f "$compose_file" "$@"
  else
    ELUNAVI_IMAGE="$image_name" docker compose --project-directory "$project_dir" \
      --env-file "$project_dir/.env" -p "$project" -f "$compose_file" "$@"
  fi
}

candidate() { compose "$image" "$tmp_dir/compose.yml" "$@"; }
candidate config --quiet
previous_container="$(candidate ps -q api)"
previous_image=
if [[ -n "$previous_container" ]]; then
  previous_image="$("${docker_command[@]}" inspect --format '{{.Config.Image}}' "$previous_container")"
fi

# Check existing databases read-only before replacing a running container.
candidate run --rm --no-deps --pull never --entrypoint sh api -c \
  'if [ "$ELUNAVI_DEMO" != true ]; then exec python -m backend.app.migrate --check; fi'

if ! candidate up -d --no-build --pull never --wait --wait-timeout 120 ||
   ! git merge --ff-only "$revision"; then
  candidate ps -a >&2
  candidate logs --tail=80 api >&2
  if [[ -n "$previous_image" ]]; then
    printf 'Restoring the previous image %s\n' "$previous_image" >&2
    compose "$previous_image" "$project_dir/docker-compose.yml" \
      up -d --no-build --pull never --wait --wait-timeout 120
  fi
  fail "Deployment of $short_revision failed."
fi
printf 'ELUNAVI %s is healthy. Published API address: ' "$short_revision"
candidate port api 8000
