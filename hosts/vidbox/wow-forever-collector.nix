{ config, pkgs, ... }:
# Raw-data archiver for the WoW Forever auction house feasibility study
# (the fsd-wow-forever project; source of truth is collector/collect.py there,
# vendored here as ./wow-forever-collector/collect.py).
#
# - wow-forever-snapshot: every 15 min, saves the Blizzard commodities snapshot
#   and the full non-commodity auctions snapshot (gear, recipes; no item filter)
#   for each archived Market (US PvP Alliance 110, Blackwater 116) when its
#   Last-Modified changes (~hourly). ~36 MB/day gzipped for the non-commodities.
# - wow-forever-news: hourly, saves Wowhead Forever RSS and the Blizzard
#   staff-post tracker when they change (Wowhead keeps only ~5 days), plus the
#   full text of each Forever staff topic with a new post and of the current
#   hotfix thread, as a new timestamped copy whenever the text changed.
# - wow-forever-daily: 12:00 UTC, saves TSM CSVs.
#
# Data: /var/lib/wow-forever (raw gzipped responses, collector.log, state.json).
# Every missed hour is history lost for good, so it is also in restic-offsite.
# The secret is an env-style file: BLIZZARD_CLIENT_ID=... / BLIZZARD_CLIENT_SECRET=...
let
  collect = pkgs.writeShellScript "wow-forever-collect" ''
    exec ${pkgs.python3}/bin/python3 ${./wow-forever-collector/collect.py} "$@"
  '';

  mkService = mode: description: {
    inherit description;
    wants = [ "network-online.target" ];
    after = [ "network-online.target" ];
    environment.WOWF_DATA_DIR = "/var/lib/wow-forever";
    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${collect} ${mode}";
      DynamicUser = true;
      User = "wow-forever";
      StateDirectory = "wow-forever";
      StateDirectoryMode = "0750";
      LoadCredential = "blizzard:${config.sops.secrets.wow-forever-blizzard-credentials.path}";
      TimeoutStartSec = "10min";
      NoNewPrivileges = true;
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
      PrivateDevices = true;
      RestrictAddressFamilies = [ "AF_INET" "AF_INET6" ];
    };
  };
in
{
  sops.secrets.wow-forever-blizzard-credentials = {
    format = "yaml";
    sopsFile = ../../secrets/vidbox.yaml;
    owner = "root";
    mode = "0400";
  };

  systemd.services.wow-forever-snapshot =
    mkService "snapshot" "WoW Forever: archive commodities and auctions snapshots";
  systemd.services.wow-forever-news =
    mkService "news" "WoW Forever: archive Wowhead RSS, Blizzard tracker and staff topics";
  systemd.services.wow-forever-daily =
    mkService "daily" "WoW Forever: archive TSM CSVs";

  systemd.timers.wow-forever-snapshot = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "*:0/15";
      Persistent = true;
      RandomizedDelaySec = 60;
    };
  };

  systemd.timers.wow-forever-news = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "hourly";
      Persistent = true;
      RandomizedDelaySec = 300;
    };
  };

  systemd.timers.wow-forever-daily = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "*-*-* 12:00:00 UTC";
      Persistent = true;
      RandomizedDelaySec = 600;
    };
  };

  # DynamicUser keeps the real data under /var/lib/private/wow-forever.
  services.resticOffsite.paths = [ "/var/lib/private/wow-forever" ];
}
