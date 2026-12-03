# nixos-config

Personal NixOS configuration flake managing multiple hosts, home-manager profiles, and custom packages.

## Hosts

| Host | Arch | Description |
|------|------|-------------|
| `nixpi` | aarch64-linux | Raspberry Pi 4 — alternate travel-router configuration (hostapd AP, dnsmasq, nftables NAT); not currently deployed |
| `nixpi4-bare` | aarch64-linux | Deployed configuration of the same Pi 4 — Pogbot and Boggle over WireGuard |
| `nixpi5` | aarch64-linux | Raspberry Pi 5 — Authentik (PostgreSQL 16), Home Assistant, go2rtc, SnappyMail |
| `NixOS-WSL` | x86_64-linux | WSL dev environment |
| `NixOS-WSL-work` | x86_64-linux | WSL dev environment (work) |
| `proxy` | aarch64-linux | Public Azure edge — eight Caddy vhosts and the WireGuard listener |
| `raspberrytimemachine` | aarch64-linux | Raspberry Pi 4 — Time Machine appliance with a USB backup disk; network hostname remains `raspberrypi` |
| `vidbox` | x86_64-linux | Home server — video streaming, AI coaching, todo-tui, fleet controller |
| `vm` | x86_64-linux | Minimal test/dev VM |
| `asahi` | aarch64-linux | Apple Silicon Mac — Niri desktop with Hyprland fallback |

## Standalone Home-Manager Profiles

| Profile | Arch | Use case |
|---------|------|----------|
| `sspeaks@NixOS-WSL` | x86_64-linux | WSL without NixOS module |
| `sspeaks@blog` | x86_64-linux | Blog server (minimal) |
| `sspeaks@darwin` | aarch64-darwin | macOS workstation |
| `sspeaks@aarch64-linux` | aarch64-linux | Generic aarch64 Linux |

## Repository Structure

```
flake.nix           # Flake entrypoint
flake-modules/      # Hosts, home profiles, packages, checks, and development shell
  treefmt.nix       # nixpkgs-fmt via treefmt-nix
temporary-fixes.nix # Upstream workarounds and obsolescence checks
overlays.nix        # Nixpkgs overlays and custom packages
hosts/
  common/          # Shared config: global defaults, sops, user definitions
  <host>/          # Per-host NixOS configurations
home/
  global/          # Shared home-manager defaults
  features/        # Opt-in home-manager feature modules (git, zsh, sops, etc.)
  sspeaks.nix      # Full home profile
  sspeaks-blog.nix  # Minimal blog server profile
modules/           # Custom NixOS service modules (wireguard, minecraft, etc.)
packages/          # Custom Nix packages (copilot-cli, gac, etc.)
secrets/           # SOPS-encrypted secrets (age-encrypted YAML)
scripts/           # Maintenance scripts (bootstrap, update helpers)
```

## Quick Start

### Rebuild locally

These commands may build packages locally. For cache-only remote deployment,
use `./deploy <hostname>` or [update the fleet](#updating-the-fleet).

```bash
# Rebuild the current host
sudo nixos-rebuild switch --flake .#<hostname>

# Build with nix-output-monitor (available in devShell)
nom build .#nixosConfigurations.<hostname>.config.system.build.toplevel
```

### Apply a home-manager profile

```bash
home-manager switch --flake .#sspeaks@darwin
```

### Development shell

```bash
nix develop  # provides: treefmt, sops, age, ssh-to-age, nom
```

### Format all Nix files

```bash
nix fmt
```

### Run checks

```bash
nix flake check
```

## Updating the fleet

`./update-fleet` deploys the latest successfully CI-built `main` commit to all
always-on machines in one command. No flake updates, no PRs, no prompts. A
working Nix installation, GitHub authentication, and trusted SSH/sudo access are required:
Bash, Git, `gh`, OpenSSH and the required GNU tools are supplied without
installing them globally or entering `nix develop`.

```bash
./update-fleet                  # deploy latest CI-published main to all hosts
./update-fleet --check          # report reachability and which CI manifest would be used
./update-fleet --prefetch-only  # copy closures to hosts, skip activation
./update-fleet --only proxy     # restrict to one host (repeatable)
```

GitHub authentication is always required (`gh auth login`). The script fetches
the latest successful push-to-`main` workflow run and its `fleet-host-paths`
artifact containing the exact Nix store path for every host. No builds are
performed for system closures on the Mac or on any target (Nix may fetch or
build the launcher's local tooling). Authenticate `gh` without installing it
globally:

```bash
nix --extra-experimental-features 'nix-command flakes' shell \
  --no-write-lock-file --inputs-from . nixpkgs#gh -c gh auth login
```

The fleet launcher defaults to its own checkout, regardless of the current
directory. `--repo PATH` changes the working checkout, not the deployed revision;
local uncommitted changes are not deployed. Standalone `./deploy`
continues to default to the current directory, with `--flake-dir PATH` as its
override. The equivalent packaged commands are `nix run .#update-fleet -- ...`
and `nix run .#deploy -- ...`.

**How it works.** CI builds all host closures, pushes them to Cachix, and then
publishes a `fleet-host-paths.json` artifact recording the exact store path for
each host tied to the successful run's head SHA. `./update-fleet` downloads that
artifact, verifies its SHA against the successful run returned by GitHub, prefetches each
closure on its target (cache-only — targets never build), then activates with
`switch-to-configuration switch` for a persistent change. If the new system
differs from the booted kernel/initrd/kernel-modules, the host is rebooted automatically; the
script waits up to five minutes, verifies the boot ID changed, and confirms SSH
and the expected running system before continuing. The working branch and
Git refs are not changed, and local NixOS evaluation is unnecessary.

All target access requires independently verified SSH host keys and the normal
unprivileged SSH account; activation also requires noninteractive `sudo` and
the target's NixOS deployment tools. Do not bypass host-key verification or
trust an unverified `ssh-keyscan` result.

Activation proceeds from lower-impact hosts to the public edge:
`raspberrytimemachine`, `vidbox`, `nixpi4-bare`, `nixpi5`, then `proxy`.
Each host is attempted independently; unreachable or failed hosts are reported
and the run continues. The final exit code is nonzero if any host failed or was
skipped. A per-host summary is printed after all hosts are processed.
There are no confirmation prompts or automatic rollback timers in fleet mode;
activation and reboots can interrupt services or active backups. Standalone
`./deploy` retains its interactive rollback-protected behavior.

If a host's `nixos-upgrade.service` is active at activation time, that host is
skipped to avoid a concurrent-upgrade collision and reported in the summary.

**Running from vidbox.** vidbox is set up as the fleet controller
(`hosts/vidbox/fleet-controller.nix`). There, `update-fleet` is on `PATH`, reads
a GitHub token from sops, connects with `~/.ssh/id_fleet` and uses pinned host keys.
It needs a checkout at `~/nixos-config` (`gh repo clone sspeaks/nixos-config ~/nixos-config`).
When the script runs on a fleet host, it updates that host last. If that host needs a
reboot, the script schedules it for one minute after the summary instead of rebooting mid-run.

**Bootstrap note.** The `fleet-host-paths` artifact is produced by the
`collect-paths` job added to `.github/workflows/host-build-cache.yml`. Until a
successful CI run with that job completes on `main`, `./update-fleet` will exit
with a bootstrap error. Push the updated workflow to `main` and wait for CI
before the first `./update-fleet` run.

**Deprecated flags.** `--no-update` is a deprecated alias that warns and
proceeds (equivalent to the new default). `--auto-merge` now exits with an
error; the PR workflow no longer exists.

Limitations:

- Configurations outside the fleet table are not updated.
- If a CI run only partially succeeded (some host jobs failed), no
  deployment is attempted from that run. The script selects the most recent
  successful run. Missing or expired artifacts are an error, not a reason
  to silently deploy an older successful build.

## Host Cache Builds

The workflow [.github/workflows/host-build-cache.yml](.github/workflows/host-build-cache.yml) builds and caches:

- `vidbox` on `x86_64-linux`
- `nixpi` and `nixpi4-bare` on `aarch64-linux`
- `nixpi5` on `aarch64-linux`
- `asahi` on `aarch64-linux`
- `proxy` on `aarch64-linux`
- `raspberrytimemachine` as a bootable SD image on `aarch64-linux` (including its system closure)

The workflow runs on pushes to `main` and can also be started manually via `workflow_dispatch`.

`NixOS-WSL`, `NixOS-WSL-work`, and `vm` remain flake configurations but are not
part of this cache workflow. Both Pi 4 variants are built; they are alternatives
for one physical machine, not two deployed hosts.

The `proxyAzureImage` package is a separate Gen2 VHD output. It is not built by
this workflow: image creation needs KVM, which the hosted ARM runner lacks.
Build it on `nixpi5`, where `/dev/kvm` is available.

ARM jobs use `ubuntu-24.04-arm`; use a self-hosted aarch64 runner if that label
is unavailable for the repository.

### CI variables/secrets

Set the repository secret `CACHIX_AUTH_TOKEN` to publish to the `sspeaks-nix`
cache. It is exposed only to each job's final publish step, never to builds.

### sops-nix safety in CI

CI builds closures and the Pi installation image without activating them.
sops-nix decryption happens on target hosts using their age keys, not in CI.

## Secrets Management

Secrets are managed with [sops-nix](https://github.com/Mic92/sops-nix) using age encryption.

- **`.sops.yaml`** — defines which age keys can decrypt each secret file
- **`secrets/common.yaml`** — shared secrets (user password, SSH keys, Copilot tokens)
- **`secrets/<host>.yaml`** — host-specific secrets (WireGuard keys, service tokens)

### Adding a new host's key

1. Get the host's post-quantum age recipient, which activation generates in
   `hosts/common/sops.nix`:
   ```bash
   sudo age-keygen -y /var/lib/sops-nix/key.txt | grep age1pq
   ```
   The SSH-derived X25519 recipient (`ssh-to-age -i
   /etc/ssh/ssh_host_ed25519_key.pub`) is classical only; do not add new ones.
2. Add the key to `.sops.yaml` under `keys.hosts`
3. Add the host to the relevant `creation_rules` entries
4. Re-encrypt affected secret files:
   ```bash
   sops updatekeys secrets/common.yaml
   ```

### Editing secrets

```bash
sops secrets/common.yaml
```
