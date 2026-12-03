#!/usr/bin/env bash
set -euo pipefail

if [ -z "${_SOPS_WRAPPED:-}" ]; then
  export _SOPS_WRAPPED=1
  exec nix shell nixpkgs#sops nixpkgs#ssh-to-age --command bash "$0" "$@"
fi

DEFAULT_SECRETS="secrets/common.yaml"
SECRETS_FILE="${1:-$DEFAULT_SECRETS}"

# The SSH-derived X25519 identity plus the post-quantum one from sops.nix.
host_age_keys() {
  sudo cat /etc/ssh/ssh_host_ed25519_key | ssh-to-age -private-key
  echo
  sudo cat /var/lib/sops-nix/key.txt 2>/dev/null || true
}

if [[ ! -f "$SECRETS_FILE" ]]; then

	echo "---" | SOPS_AGE_KEY="$(host_age_keys)" sops -e --input-type yaml --output-type yaml --filename-override "$SECRETS_FILE" /dev/stdin > "$SECRETS_FILE"
fi
SOPS_AGE_KEY="$(host_age_keys)" sops "$SECRETS_FILE"
