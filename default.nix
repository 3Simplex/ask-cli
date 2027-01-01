{ pkgs ? import <nixpkgs> {} }:

let
  pythonEnv = pkgs.python3.withPackages (ps: with ps; [ requests rich cryptography ]);
in
pkgs.stdenv.mkDerivation {
  name = "ask-cli-3.0";
  src = ./.;

  nativeBuildInputs = [ pkgs.makeWrapper ];

  buildInputs = [
    pythonEnv
  ];

  doCheck = true;
  checkPhase = ''
    runHook preCheck
    export HOME="$TMPDIR"
    unset ASK_ASSETS_DIR
    PYTHONPATH="$PWD" ${pythonEnv}/bin/python3 -m unittest discover -s tests -p 'test_*.py'
    ${pythonEnv}/bin/python3 generate_docs.py --check
    PYTHONPATH="$PWD" ${pythonEnv}/bin/python3 check_skills.py --check
    runHook postCheck
  '';

  installPhase = ''
    # 1. Setup standard directories
    mkdir -p $out/bin
    mkdir -p $out/share/ask

    # 2. Separate binary and static assets
    cp ask.py $out/bin/ask
    cp oobe.py $out/bin/oobe
    cp -r assets $out/share/ask/
    cp AGENTS.md $out/share/ask/
    cp -r docs $out/share/ask/
    chmod +x $out/bin/ask
    chmod +x $out/bin/oobe

    # 3. Fix Python shebang for the Nix store
    patchShebangs $out/bin/ask
    patchShebangs $out/bin/oobe

    # 4. Wrap the program securely
    wrapProgram $out/bin/ask \
      --set ASK_ASSETS_DIR "$out/share/ask/assets" \
      --prefix PYTHONPATH : "$out/share/ask" \
      --prefix PATH : ${pkgs.lib.makeBinPath [
        pkgs.ddgr         # For the 'search' tool
        pkgs.lynx         # For the 'read' tool
        pkgs.bubblewrap   # For the sandboxed 'run' tool
        pkgs.coreutils    # For cut, tr, groups (identity prompt)
        pkgs.gnugrep      # For grep (identity prompt)
        pkgs.bash         # Skill script dispatch (sh/bash) and the sandbox's sh -c wrapper
      ]}

    # 5. Wrap oobe (only needs python + assets path, no shell tools)
    wrapProgram $out/bin/oobe \
      --set ASK_ASSETS_DIR "$out/share/ask/assets" \
      --prefix PYTHONPATH : "$out/share/ask"
  '';
}
