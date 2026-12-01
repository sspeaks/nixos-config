{ pkgs, toolchain, ... }:
pkgs.mkShell {
  packages = [
    toolchain
    pkgs.pkg-config
    # Common native deps live behind pkg-config; uncomment as needed:
    # pkgs.openssl
    # Checks a crate is maintained before you add it (RustSec advisories):
    # pkgs.cargo-audit
  ];
  shellHook = ''
    echo "$(rustc --version)"
  '';
}
