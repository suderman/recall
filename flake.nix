{
  description = "Recall Python development environment";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    flake-utils.url = "github:numtide/flake-utils";
  };

  outputs = { self, nixpkgs, flake-utils }:
    flake-utils.lib.eachDefaultSystem (system:
      let
        pkgs = import nixpkgs { inherit system; };
        python = pkgs.python312;
        pythonPackages = pkgs.python312Packages;
        runtimeDeps = with pythonPackages; [
          fastapi
          httpx
          pillow
          python-dotenv
          sqlalchemy
          typer
          uvicorn
        ];
        devDeps = with pythonPackages; [
          pytest
          ruff
        ];
        pythonEnv = python.withPackages (_: runtimeDeps ++ devDeps);
        # The dev shell runs checkout source; the package can lag uncommitted files.
        devRecall = pkgs.writeShellScriptBin "recall" ''
          if [ ! -d "''${PYTHONPATH%%:*}/recall" ]; then
            echo "recall: start the dev shell from the Recall checkout" >&2
            exit 1
          fi
          exec ${pythonEnv}/bin/python -m recall.cli.main "$@"
        '';
      in {
        packages.default = pythonPackages.buildPythonApplication {
          pname = "recall";
          version = "0.1.0";
          pyproject = true;
          src = ./.;
          nativeBuildInputs = [ pkgs.makeWrapper ];
          build-system = with pythonPackages; [
            setuptools
            wheel
          ];
          dependencies = runtimeDeps;
          postFixup = ''
            wrapProgram "$out/bin/recall" \
              --set-default PYTHONTZPATH "/etc/zoneinfo:${pkgs.tzdata}/share/zoneinfo" \
              --set-default TELEGRAM_TDLIB_LIBRARY_PATH "${pkgs.tdlib}/lib/libtdjson.so" \
              --set-default RECALL_PLACES_DIR "${pkgs.immich.geodata}" \
              --prefix LD_LIBRARY_PATH : "${pkgs.lib.makeLibraryPath [ pkgs.tdlib ]}"
            # notmuch and khal come from the caller's PATH, matching the user's own config.
            install -Dm755 ${./examples/nightly.sh} "$out/bin/recall-nightly"
            # Nix coreutils needs TZDIR; without it TZ=America/Edmonton silently means UTC.
            # The host's zone data comes first, here and in PYTHONTZPATH: this flake's copy
            # goes stale, and in 2026 it missed Alberta's move to permanent UTC-6.
            wrapProgram "$out/bin/recall-nightly" \
              --prefix PATH : "$out/bin:${pkgs.lib.makeBinPath [ pkgs.coreutils pkgs.util-linux ]}" \
              --run '[ -n "''${TZDIR-}" ] || [ ! -d /etc/zoneinfo ] || export TZDIR=/etc/zoneinfo' \
              --set-default TZDIR "${pkgs.tzdata}/share/zoneinfo"
            install -Dm755 ${./examples/refresh.sh} "$out/bin/recall-refresh"
            wrapProgram "$out/bin/recall-refresh" \
              --prefix PATH : "$out/bin:${pkgs.lib.makeBinPath [ pkgs.coreutils pkgs.util-linux ]}" \
              --run '[ -n "''${TZDIR-}" ] || [ ! -d /etc/zoneinfo ] || export TZDIR=/etc/zoneinfo' \
              --set-default TZDIR "${pkgs.tzdata}/share/zoneinfo"
          '';
          meta = {
            description = "Recall command-line interface";
            mainProgram = "recall";
          };
        };

        # Google Messages (RCS/SMS) archiver on mautrix's libgm, read by `recall capture gmessages`.
        # AGPL-3.0; built separately and only run as its own program.
        packages.gmcli = pkgs.buildGoModule {
          pname = "gmcli";
          version = "0-unstable-2026-11-16-libgm-0.2611";
          src = pkgs.fetchFromGitHub {
            owner = "fdsouvenir";
            repo = "gmcli";
            rev = "3de1b225bee0e1eff3962a2d128a7729bb59fa39";
            hash = "sha256-0bH56OhHkvj6eEiagzgO+aOdLlf6HHlp8N6C8CO0eao=";
          };
          # Google pairing fails with "unknown error pairing: 3/32" on libgm before
          # v0.2611.0 (mautrix/gmessages#91). Build against it until gmcli updates.
          patches = [ ./nix/gmcli-libgm-v0.2611.patch ];
          vendorHash = "sha256-CFlEDJgnAL6UFxVyYs+/TfVUPLqmE0fVpClLkbDy/Uk=";
          subPackages = [ "." ];
          doCheck = false;
          meta = {
            description = "Google Messages archiver";
            license = pkgs.lib.licenses.agpl3Plus;
            mainProgram = "gmcli";
          };
        };

        apps.default = {
          type = "app";
          program = "${self.packages.${system}.default}/bin/recall";
          meta = self.packages.${system}.default.meta;
        };

        devShells.default = pkgs.mkShell {
          packages = [
            pythonEnv
            devRecall
            pkgs.khal
            pkgs.notmuch
            pkgs.sqlite
            pkgs.tdlib
            pkgs.uv
          ];

          shellHook = ''
            # Only checkout source; inherited setup-hook paths include other Python versions.
            export PYTHONPATH="$PWD/src"
            # Use the same local-day boundaries as the installed commands.
            export PYTHONTZPATH="''${PYTHONTZPATH:-/etc/zoneinfo:${pkgs.tzdata}/share/zoneinfo}"
            if [ -z "''${TZDIR-}" ]; then
              if [ -d /etc/zoneinfo ]; then
                export TZDIR=/etc/zoneinfo
              else
                export TZDIR=${pkgs.tzdata}/share/zoneinfo
              fi
            fi
            export RECALL_ROOT="''${RECALL_ROOT:-''${XDG_DATA_HOME:-$HOME/.local/share}/recall/archive}"
            export TELEGRAM_TDLIB_LIBRARY_PATH="${pkgs.tdlib}/lib/libtdjson.so"
            export LD_LIBRARY_PATH="${pkgs.lib.makeLibraryPath [ pkgs.tdlib ]}''${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
          '';
        };
      });
}
