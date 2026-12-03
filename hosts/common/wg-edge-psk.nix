# WireGuard's Curve25519 handshake alone is open to harvest-now-decrypt-later
# across the public edge tunnels; a per-tunnel preshared key adds a symmetric
# layer. The proxy and each home host must enable this in the same deploy.
{ lib, ... }:
{
  options.wgEdge.presharedKeys = lib.mkOption {
    type = lib.types.bool;
    # Flip once every wg-edge-psk* secret below exists in sops.
    default = false;
    description = ''
      Use the wg-edge-psk sops secrets as preshared keys on the wg-edge
      tunnels between the proxy and nixpi5, nixpi4-bare and vidbox.
    '';
  };
}
