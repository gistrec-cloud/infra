# shellcheck shell=bash
# Sourced by terraform/<module>/.envrc (direnv) to export that module's provider
# tokens from 1Password:
#
#   source_env ../op-env.sh
#   op_env HCLOUD_TOKEN="op://Gistrec Cloud/hetzner-token/password" ...
#
# One `op inject` resolves every reference, so a load costs one Touch ID prompt
# (separate `op read` calls without a terminal prompt once each). The result is
# read as data, one value per line, and exported without eval. On any failure
# (Touch ID denied or timed out, missing item, empty or multi-line value) nothing
# is exported and the .envrc exits with status 1, so direnv reports an error instead
# of a silently empty load (`return` would be lost: direnv's source_env ends in popd).
op_env() {
  local pair out value i
  local template=""
  local -a names=() values=()
  for pair in "$@"; do
    if [[ $pair != [A-Za-z_]*=op://* ]]; then
      echo "op-env: expected NAME=op://..., got '${pair%%=*}=...'; nothing exported" >&2
      exit 1
    fi
    names+=("${pair%%=*}")
    template+="{{ ${pair#*=} }}"$'\n'
  done
  if ! out=$(printf '%s' "$template" | op inject); then
    echo "op-env: op inject failed; no 1Password tokens exported" >&2
    exit 1
  fi
  while IFS= read -r value; do
    values+=("$value")
  done < <(printf '%s\n' "$out")
  if [[ ${#values[@]} -ne ${#names[@]} ]]; then
    echo "op-env: expected ${#names[@]} values from op inject, got ${#values[@]}; nothing exported" >&2
    exit 1
  fi
  for value in "${values[@]}"; do
    if [[ -z $value ]]; then
      echo "op-env: op inject returned an empty value; nothing exported" >&2
      exit 1
    fi
  done
  for i in "${!names[@]}"; do
    export "${names[i]}=${values[i]}"
  done
}
