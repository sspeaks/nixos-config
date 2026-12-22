#!/usr/bin/env bash
# Create this host's post-quantum sops key, once, and print its public key.
#
# Run on each NixOS host (as a user with sudo):  bash pq-host-key.sh
# It writes /var/lib/sops-nix/pq-key.txt (root-only) only if it does not exist,
# and prints the age1pq1... public key to paste into .sops.yaml. The secret key
# never leaves the host. Keep an offline copy of it: unlike the old key, it
# cannot be recreated from the SSH host key, so a reinstall or reflash needs
# this file restored (or a new key added to .sops.yaml).
set -euo pipefail

KEY=/var/lib/sops-nix/pq-key.txt

if ! sudo test -e "$KEY"; then
  sudo install -d -m 0700 /var/lib/sops-nix
  # age 1.3+ makes post-quantum keys; the registry's nixpkgs is new enough.
  sudo nix shell nixpkgs#age -c sh -c "umask 077; age-keygen -pq -o '$KEY'" 2>/dev/null
  echo "created $KEY" >&2
else
  echo "$KEY already exists; leaving it alone" >&2
fi

PUB=$(sudo nix shell nixpkgs#age -c age-keygen -y "$KEY")
case "$PUB" in
  age1pq1*) ;;
  *) echo "ERROR: $KEY is not a post-quantum key (public key: ${PUB:0:20}...)" >&2; exit 1 ;;
esac

echo
echo "$(hostname) public key (paste this whole line back):"
echo "$(hostname) $PUB"
