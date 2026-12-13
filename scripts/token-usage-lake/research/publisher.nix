{ pkgs }:
let
  pythonBase = pkgs.python314;
  lock = builtins.fromTOML (builtins.readFile ../../../uv.lock);
  locked = pkgs.lib.findFirst (p: p.name == "duckdb")
    (throw "duckdb is absent from uv.lock") lock.package;
  suffix = if pkgs.stdenv.hostPlatform.isx86_64
    then "manylinux_2_28_x86_64.whl" else "manylinux_2_28_aarch64.whl";
  wheel = pkgs.lib.findFirst
    (w: pkgs.lib.hasInfix "-cp312-abi3-" w.url && pkgs.lib.hasSuffix suffix w.url)
    (throw "locked DuckDB ABI3 wheel is unavailable for this platform") locked.wheels;
  duckdb = pythonBase.pkgs.buildPythonPackage {
    pname = "duckdb";
    version = locked.version;
    format = "wheel";
    src = pkgs.fetchurl {
      url = wheel.url;
      sha256 = pkgs.lib.replaceStrings [ "sha256:" ] [ "" ] wheel.hash;
    };
    nativeBuildInputs = [ pkgs.autoPatchelfHook ];
    buildInputs = [ pkgs.stdenv.cc.cc.lib ];
    pythonImportsCheck = [ "duckdb" ];
  };
  python = pythonBase.withPackages (_: [ duckdb ]);
in pkgs.stdenvNoCC.mkDerivation {
  pname = "token-marts-publisher";
  version = "1";
  src = pkgs.lib.cleanSourceWith {
    src = ./.;
    filter = path: type:
      type == "directory" || builtins.elem (builtins.baseNameOf path) [
        "publish_live.py" "publish_snapshot.py" "marts.py" "objectstore.py"
        "snapshots.py" "s3client.py"
      ];
  };
  nativeBuildInputs = [ pkgs.makeWrapper ];
  inherit python;
  openssh = pkgs.openssh;
  dontBuild = true;
  installPhase = ''
    mkdir -p "$out/libexec" "$out/bin" "$out/share/token-marts-publisher"
    cp *.py "$out/libexec/"
    makeWrapper "$python/bin/python" "$out/bin/token-marts-publish" \
      --add-flags "$out/libexec/publish_live.py" \
      --set TMPDIR /tmp \
      --prefix PATH : "$openssh/bin"
    cat > "$out/share/token-marts-publisher/60-immutable-publisher.conf" <<EOF
    [Service]
    WorkingDirectory=$out/libexec
    ExecStart=
    ExecStart=$out/bin/token-marts-publish
    Environment=PY=$python/bin/python
    EOF
  '';
}
