{ inputs, config, lib, pkgs, ... }:
# Boggle and pogbot are exposed only through the home-initiated edge tunnel.
let
  sopsFileLocation = {
    format = "yaml";
    # nixpi4-bare and nixpi share a device and SSH-derived age identity.
    sopsFile = ../../secrets/nixpi.yaml;
  };

  # pogbot's flake asks for Python 3.12, which nixpkgs barely caches and newer
  # Sphinx no longer supports. Give it a newer interpreter under that name.
  pogbotPython = pkgs.python314.override {
    packageOverrides = pythonFinal: pythonPrev: {
      buildPythonPackage = args:
        pythonPrev.buildPythonPackage (
          if !lib.isAttrs args then args
          else if (args.pname or null) == "discord_ext_voice_recv" then
            args // {
              postPatch = (args.postPatch or "") + ''
                substituteInPlace discord/ext/voice_recv/__init__.py \
                  --replace-fail "__version__ = '0.5.2a'" "__version__ = '${args.version}'"
              '';
            }
          else if (args.pname or null) == "discord_py" then
          # Python 3.13 removed audioop from the standard library.
            args // {
              propagatedBuildInputs = args.propagatedBuildInputs ++ [ pythonFinal.audioop-lts ];
            }
          else args
        );
    };
  };
  patchedPkgs = pkgs // {
    python312 = pogbotPython;
    python312Packages = pogbotPython.pkgs;
  };
in
{
  imports = [ inputs.pogbot.nixosModules.default ];

  sops.secrets = {
    ASSETS_PATH = sopsFileLocation;
    DISCORD_TOKEN = sopsFileLocation;
    GIPHY_API_KEY = sopsFileLocation;
    OPEN_AI_KEY = sopsFileLocation;
  };

  # Keep service assets independent of the home-manager-managed user home.
  systemd.tmpfiles.rules = [
    "d /srv/pogbot 0750 pogbot pogbot -"
    "d /srv/pogbot/assets 0750 pogbot pogbot -"
  ];

  services.pogbot = {
    enable = true;
    package = pkgs.pogbot.override { pkgs = patchedPkgs; };
    assetsPathFile = config.sops.secrets.ASSETS_PATH.path;
    discordTokenFile = config.sops.secrets.DISCORD_TOKEN.path;
    giphyAPIKeyFile = config.sops.secrets.GIPHY_API_KEY.path;
    openAIAPIKeyFile = config.sops.secrets.OPEN_AI_KEY.path;
    trimmerUrl = "https://mycatsonfire.com/pogbot";
  };

  # Allow workload access only over the overlay, not directly from LAN/internet.
  networking.firewall.interfaces.wg-edge.allowedTCPPorts = [ 8080 8081 ];
}
