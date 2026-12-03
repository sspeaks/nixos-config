{ inputs, config, lib, pkgs, ... }:
let
  keyFile = "/var/lib/sops-nix/key.txt";
in
{
  imports = [ inputs.sops-nix.nixosModules.sops ];
  sops = {
    defaultSopsFile = ../../secrets/common.yaml;
    age = {
      # Classical X25519 identity, kept only until every file is re-encrypted
      # to the host's post-quantum recipient below.
      sshKeyPaths = [ "/etc/ssh/ssh_host_ed25519_key" ];
      inherit keyFile;
      generateKey = true;
    };
  };

  # Replace sops-nix's classical `age-keygen` with an ML-KEM-768 hybrid key,
  # appended so hosts keep the X25519 key they already have. Register the
  # host with: sudo age-keygen -y /var/lib/sops-nix/key.txt | grep age1pq
  system.activationScripts.generate-age-key = lib.mkForce (lib.stringAfter [ ] ''
    if ! grep -qs '^AGE-SECRET-KEY-PQ-1' ${lib.escapeShellArg keyFile}; then
      echo generating machine-specific post-quantum age key...
      mkdir -p $(dirname ${lib.escapeShellArg keyFile})
      (umask 077; ${pkgs.age}/bin/age-keygen -pq >> ${lib.escapeShellArg keyFile})
    fi
  '');
}
