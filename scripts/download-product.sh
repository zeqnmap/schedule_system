#!/usr/bin/env bash
set -euo pipefail
repository="${1:?Usage: bash scripts/download-product.sh OWNER/PRIVATE_REPO product-vVERSION INSTALL_DIRECTORY [BIND_ADDRESS] [PORT]}"
version="${2:?Choose an explicit product release tag}"
shift 2
[[ "$version" =~ ^product-v[0-9][0-9A-Za-z._-]*$ ]] || { echo "Invalid product release tag." >&2; exit 1; }
[[ "$(gh repo view "$repository" --json isPrivate --jq .isPrivate)" == true ]] ||
  { echo "Use the private product repository." >&2; exit 1; }

staging="$(mktemp -d)"
trap 'rm -rf "$staging"' EXIT
gh release download "$version" --repo "$repository" --pattern 'elunavi-product-*.tar' --dir "$staging"
archives=("$staging"/elunavi-product-*.tar)
[[ "${#archives[@]}" == 1 && -f "${archives[0]}" ]] ||
  { echo "Expected exactly one product installer." >&2; exit 1; }
bundle="$(basename "${archives[0]}" .tar)"
[[ "$bundle" =~ ^elunavi-product-[0-9a-f]{12}$ ]] || { echo "Invalid product bundle name." >&2; exit 1; }
tar -xf "${archives[0]}" -C "$staging" "$bundle/install.sh" "$bundle/docker-compose.yml" \
  "$bundle/elunavi-image.tar.gz" "$bundle/revision"
bash "$staging/$bundle/install.sh" "$@"
