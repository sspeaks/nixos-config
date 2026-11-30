{ lib
, buildNpmPackage
, fetchurl
}:

buildNpmPackage rec {
  pname = "squad-cli";
  version = "2.0.0";

  src = fetchurl {
    url = "https://registry.npmjs.org/@bradygaster/squad-cli/-/squad-cli-${version}.tgz";
    hash = "sha512-0P2i1QTGeLl4VRCtqGFBZQPwKOba5cxT6B+sK+zTb7iSHSOtv6XKa8hAbhshgGN+Xt0i0y5J8XBTQqJ8EFmMEA==";
  };

  sourceRoot = "package";

  npmDepsHash = "sha256-GJ/0pdmVILTZh12HvsmQsK1VLvUPuuzFZ2v5Cj7AOjI=";
  npmInstallFlags = [ "--omit=dev" ];

  postPatch = ''
    cp ${./package-lock.json} package-lock.json
  '';

  buildPhase = ''
    runHook preBuild
    node scripts/patch-esm-imports.mjs
    node scripts/patch-ink-rendering.mjs
    runHook postBuild
  '';

  meta = {
    description = "Command-line interface for the Squad multi-agent runtime";
    homepage = "https://github.com/bradygaster/squad";
    license = lib.licenses.mit;
    mainProgram = "squad";
  };
}
