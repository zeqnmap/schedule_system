#!/usr/bin/env bash
set -euo pipefail

fail() { printf 'ELUNAVI: %s\n' "$*" >&2; exit 1; }
step() { printf '\nELUNAVI: %s\n' "$*"; }

init_empty=false
build=false
for arg in "$@"; do
  case "$arg" in
    --init-empty) init_empty=true ;;
    --build) build=true ;;
    -h|--help)
      printf '%s\n' 'Usage: bash scripts/deploy-from-github.sh [--init-empty] [--build]' \
        '  --init-empty  Create a new database and its first owner.' \
        '  --build       Build the selected revision using the server Docker engine.'
      exit 0 ;;
    *) fail "Unknown option: $arg. See --help." ;;
  esac
done

cd "$(dirname "${BASH_SOURCE[0]}")/.."
project_dir="$(pwd -P)"
repository="zeqnmap/schedule_system"
project="${ELUNAVI_PROJECT_NAME:-elunavi-college}"
env_file="$project_dir/.env"

branch="$(git branch --show-current)"
[[ "$branch" == main || "$branch" == develop ]] || fail "Check out main or develop first."
command -v python3 >/dev/null || fail "Install Python 3 before deploying."
exec 9>"$(git rev-parse --absolute-git-dir)/elunavi-deploy.lock"
# The lock lives on the shared open descriptor until this Bash process exits.
python3 -c '
import fcntl
import sys
try:
    fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit(1)
' || fail "Another ELUNAVI deployment is running."
[[ -z "$(git status --porcelain --untracked-files=no)" ]] || fail "Commit or restore tracked changes before deploying."

if [[ "$init_empty" == false && ! -f "$env_file" ]]; then
  fail "Configure .env first. For a new installation run with --init-empty."
fi

docker_command=(docker)
if ! docker info >/dev/null 2>&1; then
  docker_command=(sudo docker)
fi
"${docker_command[@]}" compose version >/dev/null
case "$("${docker_command[@]}" info --format '{{.OSType}}/{{.Architecture}}')" in
  linux/amd64|linux/x86_64) platform=linux/amd64 ;;
  linux/arm64|linux/aarch64) platform=linux/arm64 ;;
  *) fail "The Docker engine must support Linux x86-64 or ARM64 containers." ;;
esac

step "Fetching origin/$branch."
git fetch --no-tags origin "$branch"
revision="$(git rev-parse FETCH_HEAD)"
git merge-base --is-ancestor HEAD "$revision" || fail "Local $branch cannot be fast-forwarded to origin/$branch."
short_revision="${revision:0:12}"
image="elunavi:$short_revision"
bundle="elunavi-offline-$short_revision"
tmp_dir="$(mktemp -d)"
trap 'rm -rf "$tmp_dir"' EXIT

if [[ ! -f "$env_file" ]]; then
  git show "$revision:.env.example" > "$tmp_dir/env.example"
  (umask 077; set -o noclobber; cat "$tmp_dir/env.example" > "$env_file") ||
    fail "Could not safely create $env_file."
  step "Created .env with private permissions."
fi

compose() {
  local image_name="$1" compose_file="$2"
  shift 2
  if [[ "${docker_command[0]}" == sudo ]]; then
    sudo --preserve-env=ELUNAVI_DATA_DIR,ELUNAVI_BIND_ADDRESS,ELUNAVI_PORT,ADMIN_LOGIN,ADMIN_PASSWORD \
      env "ELUNAVI_IMAGE=$image_name" \
      docker compose --project-directory "$project_dir" --env-file "$env_file" -p "$project" -f "$compose_file" "$@"
  else
    ELUNAVI_IMAGE="$image_name" docker compose --project-directory "$project_dir" \
      --env-file "$env_file" -p "$project" -f "$compose_file" "$@"
  fi
}

git show "$revision:docker-compose.yml" > "$tmp_dir/compose.yml"
candidate() { compose "$image" "$tmp_dir/compose.yml" "$@"; }
candidate config --quiet
project_containers="$("${docker_command[@]}" ps -aq --filter "label=com.docker.compose.project=$project")"
for container in $project_containers; do
  working_dir="$("${docker_command[@]}" inspect --format '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' "$container")"
  [[ "$working_dir" == "$project_dir" ]] || fail "Compose project $project belongs to $working_dir. Choose another ELUNAVI_PROJECT_NAME."
done
if [[ "$init_empty" == true ]]; then
  data_dir="$(candidate config --format json | python3 -c '
import json, sys
mounts = json.load(sys.stdin)["services"]["api"]["volumes"]
print(next(mount["source"] for mount in mounts if mount["target"] == "/app/data" and mount["type"] == "bind"))
')"
  [[ "$data_dir" == /* && ! -L "$data_dir" ]] || fail "Use a real directory for ELUNAVI_DATA_DIR."
  [[ ! -e "$data_dir/schedule.db" && ! -L "$data_dir/schedule.db" ]] ||
    fail "A database already exists in $data_dir. Run without --init-empty to deploy it."
  [[ -z "$project_containers" ]] || fail "Compose project $project already has containers."
  (umask 077; mkdir -p -- "$data_dir")
fi

matches_image() {
  local installed
  installed="$("${docker_command[@]}" image inspect --format '{{.Os}}/{{.Architecture}} {{index .Config.Labels "org.opencontainers.image.revision"}}' "$image" 2>/dev/null)" &&
    [[ "$installed" == "$platform $revision" ]]
}

if ! matches_image; then
  if [[ "$build" == true || "$branch" == develop || "$platform" != linux/amd64 ]]; then
    step "Building $image for $platform from the selected commit."
    git archive "$revision" | "${docker_command[@]}" buildx build --load --platform "$platform" \
      --label "org.opencontainers.image.revision=$revision" --tag "$image" -
  else
    step "Downloading release $short_revision from GitHub."
    download_url="https://github.com/$repository/releases/download/elunavi-server-$revision/$bundle.tar"
    if ! curl --fail --progress-bar --show-error --location --retry 2 \
      --output "$tmp_dir/$bundle.tar" \
      "$download_url?download=1&requested=$(date +%s)" ||
      [[ ! -s "$tmp_dir/$bundle.tar" ]]; then
      fail "Could not download $short_revision. Check the GitHub Actions run and the connection to GitHub Releases."
    fi
    tar -xOf "$tmp_dir/$bundle.tar" "$bundle/elunavi-image.tar.gz" > "$tmp_dir/elunavi-image.tar.gz"
    step "Loading $image into Docker."
    "${docker_command[@]}" image load -i "$tmp_dir/elunavi-image.tar.gz"
  fi
fi
matches_image || fail "The image revision or platform does not match the selected release."

previous_container="$(candidate ps -q api)"
previous_image=
if [[ -n "$previous_container" ]]; then
  previous_image="$("${docker_command[@]}" inspect --format '{{.Config.Image}}' "$previous_container")"
fi

if [[ "$init_empty" == true ]]; then
  step "Creating the database and first owner."
  terminal=--interactive
  if [[ ! -t 0 || ! -t 1 ]]; then
    terminal=-T
  fi
  candidate run --rm --no-deps --pull never "$terminal" --entrypoint python api -m backend.app.initialize
fi
step "Checking database compatibility."
candidate run --rm --no-deps --pull never -T --entrypoint python api -m backend.app.migrate --check
if [[ -n "$previous_image" && "$previous_image" != "$image" ]]; then
  step "Backing up the database before replacing $previous_image."
  candidate run --rm --no-deps --pull never -T --entrypoint python api -m backend.app.migrate --backup
fi

step "Starting $image and waiting for /health."
if ! candidate up -d --no-build --pull never --wait --wait-timeout 120 ||
   ! git merge --ff-only "$revision"; then
  candidate ps -a >&2 || true
  candidate logs --tail=80 api >&2 || true
  if [[ -n "$previous_image" ]]; then
    step "Restoring the previous image $previous_image."
    compose "$previous_image" "$project_dir/docker-compose.yml" \
      up -d --no-build --pull never --wait --wait-timeout 120 ||
      fail "Deployment and restoration both failed. Check Compose logs."
  fi
  fail "Deployment of $short_revision failed."
fi
printf 'ELUNAVI %s is healthy. Published API address: ' "$short_revision"
candidate port api 8000
