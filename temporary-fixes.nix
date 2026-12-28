let
  # Precise obsolescence checks may fail evaluation; heuristics always warn
  # so routine input updates are not blocked by uncertain matches.
  breakOnObsolete = false;

  # Build from the repo root against locked nixpkgs without this overlay.
  # A clean build makes the workaround obsolete; failures must reproduce the
  # original issue. For another architecture, use legacyPackages.<system>.<attr>
  # with a matching builder or emulation.
  verifyBuild = attr:
    ''nix build -L --no-link --inputs-from . "nixpkgs#${attr}"'';

  # Heuristic notices should supply a verification command.
  mkNotice = lib: { obsolete, what, evidence, verify ? null, precise ? false }:
    let
      msg = "temporary-fixes.nix: '${what}' may be obsolete — ${evidence}."
        + lib.optionalString (verify != null)
        "\n  Confirm before removing by running (from the repo root):\n    ${verify}";
    in
    (if breakOnObsolete && precise then lib.throwIf else lib.warnIf) obsolete msg;

  # Force these packages' notices during flake checks without building them.
  noticeTargets = [ ];

  # Isolated upstream builds used by the `check-temporary-fixes` command.
  verifyTargets = noticeTargets;
  manualChecks = [ ];
in
{
  overlays = [
    # nixpkgs' new pythonMetadataCheckPhase requires pname to match the Python
    # project name, but waagent's metadata says "WALinuxAgent". Drop once
    # nixpkgs renames the package or skips the check itself.
    (_: prev: {
      waagent = prev.waagent.overrideAttrs { dontCheckPythonMetadata = true; };
    })
  ];

  hostModules = { };

  inherit noticeTargets verifyTargets manualChecks;
}
