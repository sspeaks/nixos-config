#!/usr/bin/env bash
set -euo pipefail

if [ -z "${_SOPS_WRAPPED:-}" ]; then
  export _SOPS_WRAPPED=1
  exec nix shell --inputs-from "$(cd "$(dirname "$0")/../.." && pwd)" nixpkgs#sops --command bash "$0" "$@"
fi

# Decrypt with the personal post-quantum key (the only key that opens every
# file), not a host key: host keys are no longer recipients.
export SOPS_AGE_KEY_FILE="${SOPS_AGE_KEY_FILE:-$HOME/.config/sops/age/keys.txt}"

DEFAULT_SECRETS="secrets/common.yaml"
SECRETS_FILE="${1:-$DEFAULT_SECRETS}"

if [[ ! -f "$SECRETS_FILE" ]]; then

	echo "---" | sops -e --input-type yaml --output-type yaml --filename-override "$SECRETS_FILE" /dev/stdin > "$SECRETS_FILE"
fi
sops "$SECRETS_FILE"
