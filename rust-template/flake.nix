# Maintenance:
#   - rust-toolchain.toml raised past rust-overlay's newest release: `nix flake update rust-overlay`.
#   - Cargo.lock changed: nothing, unless a git dependency appears; then add its hash under
#     `cargoLock.outputHashes` in default.nix.
#   - The build reads a new top-level file or directory (build.rs, proto/, ...): add it to `src`
#     in default.nix. Nix also sees only git-tracked files, so `git add` first.
{
  description = "Bootstrap a Rust project with a pinned rust-overlay toolchain";
  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    flake-utils.url = "github:numtide/flake-utils";
    rust-overlay = {
      url = "github:oxalica/rust-overlay";
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };
  outputs = { nixpkgs, flake-utils, rust-overlay, ... }:
    flake-utils.lib.eachDefaultSystem (system:
      let
        pkgs = import nixpkgs {
          inherit system;
          overlays = [ rust-overlay.overlays.default ];
        };
        # The same toolchain rustup would install, so Nix and non-Nix builds agree.
        toolchain = pkgs.rust-bin.fromRustupToolchainFile ./rust-toolchain.toml;
        package = import ./default.nix { inherit pkgs toolchain; };
      in
      {
        packages.default = package;
        devShells.default = import ./shell.nix { inherit pkgs toolchain; };
        # `nix flake check`: the build runs `cargo test`; these add the lint and format gates.
        checks = {
          inherit package;
          clippy = package.overrideAttrs (old: {
            pname = "${old.pname}-clippy";
            buildPhase = "cargo clippy --all-targets --locked -- -D warnings";
            doCheck = false;
            installPhase = "touch $out";
          });
          fmt = pkgs.runCommand "${package.pname}-fmt" { nativeBuildInputs = [ toolchain ]; } ''
            cargo fmt --check --manifest-path ${package.src}/Cargo.toml
            touch $out
          '';
        };
        formatter = pkgs.nixpkgs-fmt;
      });
}
