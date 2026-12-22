# The chord learning game (~/Projects/chord-learning-game), a static site, on the
# tailnet at https://vidbox.tail813a62.ts.net:8444/. HTTPS is needed: the game
# uses crypto.randomUUID and a service worker. Player data stays in the browser.
{ config, pkgs, ... }:
let
  site = "/srv/chord-learning-game";
in
{
  # The files come from the game's repo: scripts/deploy-vidbox.sh rsyncs them here.
  systemd.tmpfiles.rules = [ "d ${site} 0755 sspeaks users -" ];

  systemd.services.chord-learning-game-serve = {
    description = "Chord learning game: tailscale serve on :8444 (tailnet only)";
    wantedBy = [ "multi-user.target" ];
    wants = [ "tailscaled.service" "network-online.target" ];
    after = [ "tailscaled.service" "tailscaled-autoconnect.service" "network-online.target" ];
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
      tailscale serve --bg --https=8444 ${site} </dev/null
    '';
  };
}
