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
# - wow-forever-datamining: 13:00 UTC, crawls the Blizzard static item/recipe data
#   (items >= 240000, all profession recipes, hidden recipe outputs, data build;
#   ~7.5k requests, ~2.5 min) and saves a diff to datamining/diffs/ only when
#   something changed, so the 07:00 PT digest can report it.
# - wow-forever-digest: hourly at :10, runs digest.py. It writes a news digest with
#   `claude -p` (Claude subscription token) when one is due: daily at the first run
#   after 07:00 Pacific, plus whenever the collector saved a new copy of the hotfix
#   thread. Digests go to digests/ in the archive; a short summary is pushed to the
#   player's ntfy.sh topic.
# - wow-forever-review: 06:45 Pacific daily, runs review.py: Claude reviews the last 24h of
#   the trade automation (the inventory job's journal, plans, Positions) and pushes one line,
#   flagged when something needs the player, linking to the report on the inventory site.
# - wow-forever-remind: 08:00 Pacific daily, runs remind.py: pushes each dated reminder
#   in reminders.txt (Dec 9 buys, deadlines, Wayfinder tickets opening) once, on its date.
# - wow-forever-inventory: every minute, runs dashboard.py: asks wowpc for the save file's
#   modification time and, only when it changed or a new price snapshot arrived, pulls ForeverScribe.lua
#   (SavedVariables) from the player's Windows PC (wowpc, WSL sshd, over Tailscale),
#   prices every character's bags from the archive and writes the inventory dashboard
#   to inventory/site/. PC off: keeps the last copy and succeeds. The key is
#   authorized on wowpc only from vidbox's tailnet IP (from=..., restrict).
# - wow-forever-inventory-serve: `tailscale serve` puts that directory at
#   https://vidbox.<tailnet>.ts.net:8443/ (tailnet only; :443 is todo-tui's).
# - wow-forever-alert@<job>: runs when any job above fails and pushes
#   "<job> FAILED" to the same ntfy topic, at most once an hour per job.
#
# Data: /var/lib/wow-forever (raw gzipped responses, collector.log, state.json).
# Every missed hour is history lost for good, so it is also in restic-offsite.
# The secrets are env-style files: BLIZZARD_CLIENT_ID=... / BLIZZARD_CLIENT_SECRET=...,
# and for the digest CLAUDE_CODE_OAUTH_TOKEN=... (from `claude setup-token`) / NTFY_TOPIC=...
let
  collect = pkgs.writeShellScript "wow-forever-collect" ''
    exec ${pkgs.python3}/bin/python3 ${./wow-forever-collector/collect.py} "$@"
  '';

  # The whole directory, so digest.py finds digest_prompt.md beside it.
  digest = pkgs.writeShellScript "wow-forever-digest" ''
    exec ${pkgs.python3}/bin/python3 ${./wow-forever-collector}/digest.py "$@"
  '';

  dashboard = pkgs.writeShellScript "wow-forever-dashboard" ''
    exec ${pkgs.python3}/bin/python3 ${./wow-forever-collector}/dashboard.py "$@"
  '';

  # wowpc's tailnet IP, and its WSL sshd host key, pinned (StrictHostKeyChecking=yes).
  wowpcIp = "100.102.228.117";
  wowpc = "sspeaks@${wowpcIp}";
  wowpcKnownHosts = pkgs.writeText "wowpc-known-hosts" ''
    ${wowpcIp} ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHX6Sop6RfKiKKxHiqk86+MVEEy6mQmCQpqtPh0u68cH
  '';
  inventorySite = "/var/lib/private/wow-forever/inventory/site";

  review = pkgs.writeShellScript "wow-forever-review" ''
    exec ${pkgs.python3}/bin/python3 ${./wow-forever-collector}/review.py "$@"
  '';

  remind = pkgs.writeShellScript "wow-forever-remind" ''
    exec ${pkgs.python3}/bin/python3 ${./wow-forever-collector}/remind.py "$@"
  '';

  # A failed run of any job pushes an alert to the digest's ntfy topic (NTFY_TOPIC in the
  # digest secret), so a broken job shows up within the hour, not as a gap found later.
  alert = pkgs.writeShellScript "wow-forever-alert" ''
    topic=$(${pkgs.gnugrep}/bin/grep '^NTFY_TOPIC=' "$CREDENTIALS_DIRECTORY/digest" | ${pkgs.coreutils}/bin/cut -d= -f2-)
    exec ${pkgs.curl}/bin/curl -fsS -m 30 -H "Title: $1 FAILED" -H "Tags: warning" \
      -d "$1 failed on vidbox at $(${pkgs.coreutils}/bin/date -u +%FT%TZ). See: journalctl -u $1" \
      "https://ntfy.sh/$topic"
  '';
  onFailure = [ "wow-forever-alert@%N.service" ];

  mkService = mode: description: {
    inherit description;
    # A deploy must not kill a run in progress (that fires OnFailure and a false alert);
    # the next timer tick picks up the new code.
    restartIfChanged = false;
    wants = [ "network-online.target" ];
    after = [ "network-online.target" ];
    unitConfig.OnFailure = onFailure;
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

  sops.secrets.wow-forever-digest-env = {
    format = "yaml";
    sopsFile = ../../secrets/vidbox.yaml;
    owner = "root";
    mode = "0400";
  };

  # Private key (OpenSSH format) that wowpc's ~/.ssh/authorized_keys accepts from vidbox only.
  sops.secrets.wow-forever-wowpc-ssh-key = {
    format = "yaml";
    sopsFile = ../../secrets/vidbox.yaml;
    owner = "root";
    mode = "0400";
  };

  systemd.services."wow-forever-alert@" = {
    description = "WoW Forever: push a failure alert for %i";
    restartIfChanged = false; # see mkService
    wants = [ "network-online.target" ];
    after = [ "network-online.target" ];
    # At most one alert per job an hour: the inventory job retries every minute, and a broken
    # key shouldn't page 60 times an hour. Later failures in the hour show in the journal only.
    startLimitIntervalSec = 3600;
    startLimitBurst = 1;
    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${alert} %i";
      DynamicUser = true;
      LoadCredential = "digest:${config.sops.secrets.wow-forever-digest-env.path}";
      NoNewPrivileges = true;
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
      RestrictAddressFamilies = [ "AF_INET" "AF_INET6" ];
    };
  };

  systemd.services.wow-forever-digest = {
    description = "WoW Forever: write the news digest with Claude when one is due";
    restartIfChanged = false; # see mkService
    wants = [ "network-online.target" ];
    after = [ "network-online.target" ];
    unitConfig.OnFailure = onFailure;
    environment = {
      WOWF_DATA_DIR = "/var/lib/wow-forever";
      WOWF_CLAUDE = "${pkgs.claude-code}/bin/claude";
      HOME = "/var/cache/wow-forever-digest"; # claude keeps its config under $HOME
      DISABLE_AUTOUPDATER = "1";
    };
    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${digest}";
      DynamicUser = true;
      User = "wow-forever"; # same dynamic user as the collector, so it can read the archive
      StateDirectory = "wow-forever";
      StateDirectoryMode = "0750";
      CacheDirectory = "wow-forever-digest";
      LoadCredential = "digest:${config.sops.secrets.wow-forever-digest-env.path}";
      TimeoutStartSec = "20min";
      NoNewPrivileges = true;
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
      PrivateDevices = true;
      RestrictAddressFamilies = [ "AF_UNIX" "AF_INET" "AF_INET6" ];
    };
  };

  systemd.timers.wow-forever-digest = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "*:10";
      Persistent = true;
      RandomizedDelaySec = 60;
    };
  };

  # The trade automation's daily review (trade-plan ticket 10): reads the inventory job's journal,
  # the plans and the Positions, asks Claude (no tools) for a short note, saves it under reviews/
  # and on the inventory site, and pushes one line to the digest's ntfy topic.
  systemd.services.wow-forever-review = {
    description = "WoW Forever: Claude's daily review of the trade automation";
    restartIfChanged = false; # see mkService
    wants = [ "network-online.target" ];
    after = [ "network-online.target" ];
    unitConfig.OnFailure = onFailure;
    environment = {
      WOWF_DATA_DIR = "/var/lib/wow-forever";
      WOWF_CLAUDE = "${pkgs.claude-code}/bin/claude";
      WOWF_JOURNALCTL = "${config.systemd.package}/bin/journalctl";
      HOME = "/var/cache/wow-forever-review"; # claude keeps its config under $HOME
      DISABLE_AUTOUPDATER = "1";
    };
    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${review}";
      DynamicUser = true;
      User = "wow-forever"; # same dynamic user as the collector, so it can read the archive
      SupplementaryGroups = [ "systemd-journal" ]; # reads wow-forever-inventory's journal
      StateDirectory = "wow-forever";
      StateDirectoryMode = "0750";
      CacheDirectory = "wow-forever-review";
      LoadCredential = "digest:${config.sops.secrets.wow-forever-digest-env.path}";
      TimeoutStartSec = "20min";
      NoNewPrivileges = true;
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
      PrivateDevices = true;
      RestrictAddressFamilies = [ "AF_UNIX" "AF_INET" "AF_INET6" ];
    };
  };

  systemd.timers.wow-forever-review = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "*-*-* 06:45:00 America/Los_Angeles";
      Persistent = true;
    };
  };

  systemd.services.wow-forever-remind = {
    description = "WoW Forever: push today's dated reminders";
    restartIfChanged = false; # see mkService
    wants = [ "network-online.target" ];
    after = [ "network-online.target" ];
    unitConfig.OnFailure = onFailure;
    environment.WOWF_DATA_DIR = "/var/lib/wow-forever";
    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${remind}";
      DynamicUser = true;
      User = "wow-forever";
      StateDirectory = "wow-forever";
      StateDirectoryMode = "0750";
      LoadCredential = "digest:${config.sops.secrets.wow-forever-digest-env.path}";
      TimeoutStartSec = "2min";
      NoNewPrivileges = true;
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
      PrivateDevices = true;
      RestrictAddressFamilies = [ "AF_INET" "AF_INET6" ];
    };
  };

  systemd.timers.wow-forever-remind = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "*-*-* 08:00:00 America/Los_Angeles";
      Persistent = true;
    };
  };

  systemd.services.wow-forever-inventory = {
    description = "WoW Forever: pull the player's bags from the PC and write the inventory dashboard";
    restartIfChanged = false; # see mkService
    wants = [ "network-online.target" ];
    after = [ "network-online.target" ];
    unitConfig.OnFailure = onFailure;
    environment = {
      WOWF_DATA_DIR = "/var/lib/wow-forever";
      WOWF_SSH = "${pkgs.openssh}/bin/ssh";
      WOWF_WOWPC = wowpc;
      WOWF_WOWPC_KNOWN_HOSTS = "${wowpcKnownHosts}";
    };
    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${dashboard}";
      DynamicUser = true;
      User = "wow-forever";
      StateDirectory = "wow-forever";
      StateDirectoryMode = "0750";
      LoadCredential = "wowpc:${config.sops.secrets.wow-forever-wowpc-ssh-key.path}";
      TimeoutStartSec = "10min";
      NoNewPrivileges = true;
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
      PrivateDevices = true;
      RestrictAddressFamilies = [ "AF_UNIX" "AF_INET" "AF_INET6" ];
    };
  };

  systemd.timers.wow-forever-inventory = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "minutely"; # a save shows on the dashboard within about a minute
      AccuracySec = "1s";
    };
  };

  # tailscale serve needs the directory to exist, so the first dashboard run comes first.
  systemd.services.wow-forever-inventory-serve = {
    description = "WoW Forever: tailscale serve the inventory dashboard on :8443 (tailnet only)";
    wantedBy = [ "multi-user.target" ];
    wants = [ "tailscaled.service" "network-online.target" "wow-forever-inventory.service" ];
    after = [
      "tailscaled.service"
      "tailscaled-autoconnect.service"
      "network-online.target"
      "wow-forever-inventory.service"
    ];
    path = [ config.services.tailscale.package pkgs.jq ];
    unitConfig.StartLimitIntervalSec = 0;
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      Restart = "on-failure";
      RestartSec = 30;
      TimeoutStartSec = "15min";
    };
    script = ''
      until tailscale status --json | jq -e '.BackendState == "Running" and .Self.DNSName != ""' >/dev/null; do
        sleep 2
      done
      until [ -d ${inventorySite} ]; do sleep 10; done
      tailscale serve --bg --https=8443 ${inventorySite} </dev/null
    '';
  };

  systemd.services.wow-forever-snapshot =
    mkService "snapshot" "WoW Forever: archive commodities and auctions snapshots";
  systemd.services.wow-forever-news =
    mkService "news" "WoW Forever: archive Wowhead RSS, Blizzard tracker and staff topics";
  systemd.services.wow-forever-daily =
    mkService "daily" "WoW Forever: archive TSM CSVs";
  systemd.services.wow-forever-datamining =
    mkService "datamining" "WoW Forever: diff the Forever item and recipe data";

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

  systemd.timers.wow-forever-datamining = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "*-*-* 13:00:00 UTC";
      Persistent = true;
      RandomizedDelaySec = 600;
    };
  };

  # DynamicUser keeps the real data under /var/lib/private/wow-forever.
  services.resticOffsite.paths = [ "/var/lib/private/wow-forever" ];
}
