{ inputs, config, ... }:
{
  imports = [ inputs.sops-nix.nixosModules.sops ];
  sops = {
    defaultSopsFile = ../../secrets/common.yaml;
    # Each host decrypts with its own post-quantum age key only (2026-12-22).
    # The key is made on the host by scripts/sops/pq-host-key.sh, or installed
    # from secrets/host-keys/ by scripts/sops/install-host-key.sh. It is not
    # derived from the SSH host key (ssh-to-age keys are X25519, not
    # post-quantum), and nothing generates it, so a host without the file
    # fails to activate instead of silently getting a key no file is
    # encrypted to.
    age = {
      sshKeyPaths = [ ];
      keyFile = "/var/lib/sops-nix/pq-key.txt";
      generateKey = false;
    };
    gnupg.sshKeyPaths = [ ];
  };
}
