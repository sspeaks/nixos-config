# The chord learning game at https://chords.sspeaks.net, open to anyone: its game
# server serves the site, and sign-in through Authentik. The edge proxies to it
# over wg-edge (hosts/proxy/edge.nix). The older tailnet-only copy is separate:
# chord-learning-game.nix.
#
# Only the host's side is here. The program comes from the game's own repo, whose
# scripts/deploy-chords.sh copies each version to /srv/chords/releases/<version>,
# points /srv/chords/current at it and restarts the service; until the first deploy
# the service is skipped, not failed.
{ config, pkgs, ... }:
let
  root = "/srv/chords";
  port = 8787;

  # The proxy's overlay address: the only peer on wg-edge.
  edgeAddress = "10.10.0.4";
  # Its public address, which auth.sspeaks.net resolves to. Sign-in calls Authentik there.
  edgePublicAddress = "20.83.103.87";
in
{
  users.groups.chords = { };
  users.users.chords = {
    isSystemUser = true;
    group = "chords";
  };

  # Must match the `chords` client registered in Authentik.
  sops.secrets.chords-oidc-client-secret = {
    format = "yaml";
    sopsFile = ../../secrets/vidbox.yaml;
    owner = "chords";
    group = "chords";
    mode = "0400";
    restartUnits = [ "chords.service" ];
  };

  # Written by the deploy script as sspeaks; the service can only read it.
  systemd.tmpfiles.rules = [
    "d ${root} 0755 sspeaks users -"
    "d ${root}/releases 0755 sspeaks users -"
  ];

  systemd.services.chords = {
    description = "Chord learning game: chords.sspeaks.net";
    wantedBy = [ "multi-user.target" ];
    wants = [ "network-online.target" ];
    after = [ "network-online.target" ];
    unitConfig = {
      ConditionPathExists = "${root}/current/server.mjs";
      StartLimitIntervalSec = 0;
    };
    environment = {
      PUBLIC_URL = "https://chords.sspeaks.net";
      # Accounts are matched on the issuer: never change the application's slug.
      OIDC_ISSUER = "https://auth.sspeaks.net/application/o/chords/";
      OIDC_CLIENT_ID = "chords";
      OIDC_CLIENT_SECRET_FILE = config.sops.secrets.chords-oidc-client-secret.path;
      DATABASE_PATH = "/var/lib/chords/game.sqlite";
      SITE_DIR = "${root}/current/site";
      HOST = "0.0.0.0";
      PORT = toString port;
      NODE_ENV = "production";
    };
    serviceConfig = {
      ExecStart = "${pkgs.nodejs_24}/bin/node ${root}/current/server.mjs";
      Restart = "on-failure";
      RestartSec = 5;
      User = "chords";
      Group = "chords";
      StateDirectory = "chords";
      StateDirectoryMode = "0700";
      UMask = "0077";

      # Only the edge and the host itself. The firewall alone is not enough:
      # tailscaled accepts all tailscale0 traffic before nixos-fw. This filters
      # both directions, so it also limits what the service can call to Authentik
      # (names are looked up through nscd's socket, outside this unit).
      IPAddressDeny = "any";
      IPAddressAllow = [
        "localhost"
        edgeAddress
        edgePublicAddress
      ];

      NoNewPrivileges = true;
      CapabilityBoundingSet = "";
      ProtectSystem = "strict";
      ProtectHome = true;
      ProtectProc = "invisible";
      PrivateTmp = true;
      PrivateDevices = true;
      ProtectClock = true;
      ProtectControlGroups = true;
      ProtectHostname = true;
      ProtectKernelLogs = true;
      ProtectKernelModules = true;
      ProtectKernelTunables = true;
      LockPersonality = true;
      RestrictNamespaces = true;
      RestrictRealtime = true;
      RestrictSUIDSGID = true;
      RestrictAddressFamilies = [ "AF_UNIX" "AF_INET" "AF_INET6" ];
      SystemCallArchitectures = "native";
      SystemCallFilter = [ "@system-service" "~@privileged" ];
      SystemCallErrorNumber = "EPERM";
      # No MemoryDenyWriteExecute: Node compiles JavaScript as it runs.
      MemoryMax = "1G";
    };
  };

  networking.firewall.interfaces.wg-edge.allowedTCPPorts = [ port ];

  # Players' accounts and progress, in the daily offsite backup as
  # /var/backup/offsite/sqlite/chords.db. The game's docs/restoring.md says how to
  # put a copy back.
  services.resticOffsite.sqliteDatabases.chords = "/var/lib/chords/game.sqlite";
}
