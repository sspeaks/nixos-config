{
  perSystem = { pkgs, lib, ... }:
    let
      # On macOS, use Apple's /usr/bin/ssh. Local Network privacy blocks
      # ad-hoc-signed binaries such as nixpkgs' ssh from reaching LAN hosts
      # ("No route to host"), even when the terminal app is allowed; Apple's
      # own binaries are exempt. Public hosts (proxy) work either way.
      ssh =
        if pkgs.stdenv.hostPlatform.isDarwin then
          pkgs.runCommand "apple-ssh" { } ''
            mkdir -p $out/bin
            ln -s /usr/bin/ssh $out/bin/ssh
          ''
        else
          pkgs.openssh;

      runtimeInputs = with pkgs; [
        bash
        git
        gh
        ssh
        coreutils
        gnused
        gnugrep
        jq
        curl
      ];

      deploy = pkgs.writeShellApplication {
        name = "deploy";
        inherit runtimeInputs;
        text = ''
          exec ${lib.getExe pkgs.bash} ${../scripts/deploy.sh} "$@"
        '';
      };

      update-fleet = pkgs.writeShellApplication {
        name = "update-fleet";
        inherit runtimeInputs;
        text = ''
          exec ${lib.getExe pkgs.bash} ${../scripts/update-fleet.sh} "$@"
        '';
      };
    in
    {
      packages = { inherit deploy update-fleet; };
      apps = {
        deploy = {
          type = "app";
          program = lib.getExe deploy;
          meta.description = "Deploy a reviewed cached NixOS closure with a rollback guard";
        };
        update-fleet = {
          type = "app";
          program = lib.getExe update-fleet;
          meta.description = "Update and inspect the NixOS fleet using CI-published closures";
        };
      };
    };
}
