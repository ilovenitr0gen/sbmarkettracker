{
  description = "Hypixel SkyBlock Bazaar data collector";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" "x86_64-darwin" "aarch64-darwin" ];
      forAllSystems = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
    in
    {
      packages = forAllSystems (pkgs: {
        default = pkgs.python3Packages.buildPythonApplication {
          pname = "bazaar-tracker";
          version = "0.1.0";
          pyproject = true;
          # Only the source files, so a large bazaar.db in this folder never gets
          # copied into the Nix store.
          src = nixpkgs.lib.fileset.toSource {
            root = ./.;
            fileset = nixpkgs.lib.fileset.unions [
              ./pyproject.toml
              ./README.md
              ./bazaar_tracker
              ./tests
            ];
          };
          build-system = [ pkgs.python3Packages.setuptools ];
          # Stdlib only; tests run offline against fixture payloads.
          nativeCheckInputs = [ pkgs.python3Packages.unittestCheckHook ];
          pythonImportsCheck = [ "bazaar_tracker" ];
          meta = {
            description = "Collect and aggregate Hypixel SkyBlock Bazaar data";
            mainProgram = "bazaar-tracker";
          };
        };
      });

      apps = forAllSystems (pkgs: {
        default = {
          type = "app";
          program = nixpkgs.lib.getExe self.packages.${pkgs.stdenv.hostPlatform.system}.default;
          meta.description = "Collect and aggregate Hypixel SkyBlock Bazaar data";
        };
      });

      devShells = forAllSystems (pkgs: {
        default = pkgs.mkShell {
          packages = [ pkgs.python3 pkgs.sqlite ];
        };
      });

      checks = forAllSystems (pkgs: {
        default = self.packages.${pkgs.stdenv.hostPlatform.system}.default;
      });

      formatter = forAllSystems (pkgs: pkgs.nixfmt);
    };
}
