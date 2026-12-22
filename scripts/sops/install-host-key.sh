#!/usr/bin/env bash
# Install a host's post-quantum sops key that was made off the host.
#
#   scripts/sops/install-host-key.sh <host> <ssh-target>
#   e.g. scripts/sops/install-host-key.sh asahi sspeaks@asahi
#
# Some hosts (NixOS-WSL, asahi) were not reachable when the fleet moved to
# post-quantum keys, so their keys were made on the Mac and kept in the repo as
# secrets/host-keys/<host>.age, encrypted to the personal post-quantum key.
# This decrypts one with the personal key and writes it, root-only, to
# /var/lib/sops-nix/pq-key.txt on the host, where hosts/common/sops.nix reads
# it. Run it before the host's first deploy after the switch. It refuses to
# overwrite a key that is already there.
set -euo pipefail

host=${1:?usage: install-host-key.sh <host> <ssh-target>}
target=${2:?usage: install-host-key.sh <host> <ssh-target>}
repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
enc="$repo/secrets/host-keys/$host.age"
id=${SOPS_AGE_KEY_FILE:-$HOME/.config/sops/age/keys.txt}

[[ -f $enc ]] || { echo "no $enc" >&2; exit 1; }

key=$(nix shell nixpkgs#age -c age -d -i "$id" "$enc")
[[ $key == *AGE-SECRET-KEY-PQ-1* ]] || { echo "ERROR: $enc is not a post-quantum key" >&2; exit 1; }

printf '%s\n' "$key" | ssh "$target" '
  set -e
  KEY=/var/lib/sops-nix/pq-key.txt
  if sudo test -e "$KEY"; then echo "$KEY already exists on $(hostname); leaving it alone" >&2; exit 1; fi
  sudo install -d -m 0700 /var/lib/sops-nix
  sudo sh -c "umask 077; cat > $KEY"
  echo "installed $KEY on $(hostname)"
'
