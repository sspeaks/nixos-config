{ pkgs, toolchain, ... }:
let
  inherit (pkgs) lib;
  cargoToml = lib.importTOML ./Cargo.toml;
  # Build the crate with the same pinned toolchain the dev shell uses.
  rustPlatform = pkgs.makeRustPlatform {
    cargo = toolchain;
    rustc = toolchain;
  };
in
rustPlatform.buildRustPackage {
  pname = cargoToml.package.name;
  inherit (cargoToml.package) version;
  # Only what the build reads, so editing a README or the flake rebuilds nothing.
  src = lib.fileset.toSource {
    root = ./.;
    fileset = lib.fileset.unions [
      ./Cargo.toml
      ./Cargo.lock
      ./clippy.toml
      ./rustfmt.toml
      ./src
    ];
  };
  cargoLock.lockFile = ./Cargo.lock;
  meta.mainProgram = cargoToml.package.name;
}
