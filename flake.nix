{
  description = "NixOS Config";
  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    determinate = {
      url = "https://flakehub.com/f/DeterminateSystems/determinate/*";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    authentik-nix = {
      url = "github:nix-community/authentik-nix";
      inputs.flake-parts.follows = "flake-parts";
      inputs.nixpkgs.follows = "nixpkgs";
      inputs.systems.follows = "systems";
    };
    nixos-hardware = {
      url = "github:NixOS/nixos-hardware";
    };
    home-manager = {
      url = "github:nix-community/home-manager";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    vscode-server = {
      url = "github:nix-community/nixos-vscode-server";
      inputs.flake-parts.follows = "flake-parts";
    };
    nixos-wsl = {
      url = "github:nix-community/NixOS-WSL/main";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    systems = {
      url = "github:nix-systems/default";
    };
    sops-nix = {
      url = "github:mic92/sops-nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    disko = {
      url = "github:nix-community/disko";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    pogbot = {
      url = "github:sspeaks/clipbot/listenBot";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    large-video-streamer = {
      url = "github:sspeaks/large-video-streamer";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    ai-coaching-dashboard = {
      url = "github:sspeaks/ai-coaching-dashboard";
    };
    # Not following our nixpkgs: its per-system pnpm deps hashes are tied to
    # the pnpm in its own nixpkgs pin.
    todo-tui = {
      url = "github:sspeaks/todo-tui";
    };
    spock = {
      url = "github:sspeaks/Spock-clip-trimmer";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    nixvim = {
      url = "github:nix-community/nixvim";
      # Preserve nixvim's upstream nixpkgs pin/cache; dedupe only utility inputs.
      inputs.flake-parts.follows = "flake-parts";
      inputs.systems.follows = "systems";
    };
    factorio = {
      url = "github:sspeaks/factorio-server-nix/space_age";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    boggle = {
      url = "github:sspeaks/boggle-sovler";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    haskell-conjunction = {
      url = "github:sspeaks/haskell-conjunction";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    nixos-apple-silicon = {
      url = "github:nix-community/nixos-apple-silicon";
    };
    nixos-raspberrypi = {
      # develop includes the nixpkgs 26.11 kernelFile fix (upstream f8a380d5):
      # use kernel.target after removal of the linux-kernel platform attribute.
      url = "github:nvmd/nixos-raspberrypi/develop";
      # nixpi5 shares root Home Manager modules, so keep system pkgs aligned.
      inputs.nixpkgs.follows = "nixpkgs";
    };
    # Only for the Pi kernels. Keeps upstream's nixpkgs pin (no follows), since
    # nixos-raspberrypi.cachix.org holds kernels built with exactly that pin.
    nixos-raspberrypi-cached.url = "github:nvmd/nixos-raspberrypi/develop";
    treefmt-nix = {
      url = "github:numtide/treefmt-nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    flake-parts = {
      url = "github:hercules-ci/flake-parts";
      inputs.nixpkgs-lib.follows = "nixpkgs";
    };
    devshell = {
      url = "github:numtide/devshell";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    flake-root = {
      url = "github:srid/flake-root";
    };
    # garage-monitor = {
    #   url = "git+file:///home/sspeaks/garage-monitor";
    #   inputs.nixpkgs.follows = "nixpkgs";
    # };
  };
  outputs = inputs:
    inputs.flake-parts.lib.mkFlake { inherit inputs; } {
      systems = builtins.filter (system: system != "x86_64-darwin") (import inputs.systems);
      imports = [
        inputs.treefmt-nix.flakeModule
        inputs.flake-root.flakeModule
        inputs.devshell.flakeModule
        inputs.home-manager.flakeModules.home-manager
        ./flake-modules/systems.nix
        ./flake-modules/overlays.nix
        ./flake-modules/packages.nix
        ./flake-modules/deployment.nix
        ./flake-modules/checks.nix
        ./flake-modules/images.nix
        ./flake-modules/templates.nix
        ./flake-modules/treefmt.nix
        ./flake-modules/devshell.nix
        ./flake-modules/hosts.nix
        ./flake-modules/home.nix
        ./flake-modules/modules.nix
      ];
    };
  nixConfig = {
    extra-substituters = [
      "https://sspeaks-nix.cachix.org"
      "https://nixos-raspberrypi.cachix.org"
      "https://install.determinate.systems"
      "https://nix-community.cachix.org"
      "https://nixos-apple-silicon.cachix.org"
    ];
    extra-trusted-public-keys = [
      "sspeaks-nix.cachix.org-1:Umjs3o8MgvHklkotM8S4XBfTz+zEQCnyr8TFpIC9x+o="
      "nixos-raspberrypi.cachix.org-1:4iMO9LXa8BqhU+Rpg6LQKiGa2lsNh/j2oiYLNOQ5sPI="
      "cache.flakehub.com-3:hJuILl5sVK4iKm86JzgdXW12Y2Hwd5G07qKtHTOcDCM="
      "nix-community.cachix.org-1:mB9FSh9qf2dCimDSUo8Zy7bkq5CX+/rkCWyvRCYg3Fs="
      "nixos-apple-silicon.cachix.org-1:8psDu5SA5dAD7qA0zMy5UT292TxeEPzIz8VVEr2Js20="
    ];
  };
}
