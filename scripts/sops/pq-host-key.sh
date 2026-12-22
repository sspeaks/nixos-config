#!/usr/bin/env bash
# Create this host's post-quantum sops key, once, and print its public key.
#
# Run on each NixOS host (as a user with sudo):  bash pq-host-key.sh
# It writes /var/lib/sops-nix/pq-key.txt (root-only) only if it does not exist,
# and prints the age1pq1... public key to paste into .sops.yaml. The secret key
# never leaves the host. No backup is needed: the personal key opens every
# file, so a host that loses this key (reinstall, reflash) just runs this
# script again, its new public key replaces the old one in .sops.yaml, and its
# files are re-wrapped with sops updatekeys.
set -euo pipefail

KEY=/var/lib/sops-nix/pq-key.txt
# Some hosts (raspberrytimemachine) do not enable flakes; ask for them here.
NIX=(nix --extra-experimental-features "nix-command flakes")

if ! sudo test -e "$KEY"; then
  sudo install -d -m 0700 /var/lib/sops-nix
  # age 1.3+ makes post-quantum keys; the registry's nixpkgs is new enough.
  sudo "${NIX[@]}" shell nixpkgs#age -c sh -c "umask 077; age-keygen -pq -o '$KEY'"
  echo "created $KEY" >&2
else
  echo "$KEY already exists; leaving it alone" >&2
fi

PUB=$(sudo "${NIX[@]}" shell nixpkgs#age -c age-keygen -y "$KEY")
case "$PUB" in
  age1pq1*) ;;
  *) echo "ERROR: $KEY is not a post-quantum key (public key: ${PUB:0:20}...)" >&2; exit 1 ;;
esac

echo
echo "$(hostname) public key (paste this whole line back):"
echo "$(hostname) $PUB"
