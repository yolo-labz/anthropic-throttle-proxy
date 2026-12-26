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
  platform = if pkgs.stdenv.hostPlatform.isx86_64
    then "linux_amd64" else "linux_arm64";
  httpfs = pkgs.stdenvNoCC.mkDerivation {
    pname = "duckdb-httpfs";
    version = locked.version;
    src = pkgs.fetchurl {
      # The exact httpfs build for the locked DuckDB wheel, decompressed at build
      # time: the closure never depends on ~/.duckdb or the network at run time.
      url = "https://extensions.duckdb.org/v${locked.version}/${platform}/httpfs.duckdb_extension.gz";
      sha256 = if pkgs.stdenv.hostPlatform.isx86_64
        then "sha256-yIqWhjNrk9LN4+9XStcQHxx75TlqKvim61PJytHbLcI="
        else "sha256-jsWrymU2hVGXQ+u2vEgLaTsUhgxJvxvKlgMQiug3qt0=";
    };
    nativeBuildInputs = [ pkgs.gzip ];
    dontUnpack = true;
    installPhase = ''
      mkdir -p "$out/v${locked.version}/${platform}"
      gzip -dc "$src" > "$out/v${locked.version}/${platform}/httpfs.duckdb_extension"
    '';
  };
in pkgs.stdenvNoCC.mkDerivation {
  pname = "token-marts-publisher";
  version = "1";
  src = pkgs.lib.cleanSourceWith {
    src = ./.;
    filter = path: type:
      type == "directory" || builtins.elem (builtins.baseNameOf path) [
        "publish_live.py" "publish_snapshot.py" "marts.py" "objectstore.py"
        "snapshots.py" "s3client.py" "publish_retention.py"
      ];
  };
  nativeBuildInputs = [ pkgs.makeWrapper ];
  inherit python;
  dontBuild = true;
  doInstallCheck = true;
  installPhase = ''
    mkdir -p "$out/libexec" "$out/bin" "$out/share/token-marts-publisher"
    cp *.py "$out/libexec/"
    makeWrapper "$python/bin/python" "$out/bin/token-marts-publish" \
      --add-flags "$out/libexec/publish_live.py" \
      --set TMPDIR /tmp \
      --set DUCKDB_EXTENSION_DIRECTORY "${httpfs}" \
      --prefix PATH : "${pkgs.lib.makeBinPath [ pkgs.openssh pkgs.lsof ]}"
    cat > "$out/share/token-marts-publisher/60-immutable-publisher.conf" <<EOF
    [Service]
    WorkingDirectory=$out/libexec
    ExecStart=
    ExecStart=$out/bin/token-marts-publish
    Environment=PY=$python/bin/python
    Environment=DUCKDB_EXTENSION_DIRECTORY=${httpfs}
    EOF
  '';
  installCheckPhase = ''
    runHook preInstallCheck
    # The pinned httpfs loads with no INSTALL, no network and no writable ~/.duckdb.
    work="$(mktemp -d)"
    cp "$out"/libexec/*.py "$work"/
    mkdir "$work/home"
    ( cd "$work" && \
      DUCKDB_EXTENSION_DIRECTORY="${httpfs}" HOME="$work/home" \
      "$python/bin/python" -B -s -c 'import duckdb, objectstore; objectstore.configure(duckdb.connect(":memory:"), settings={"endpoint": "minio:9000", "access_key": "a", "secret_key": "s", "use_ssl": "false"}); print("pinned httpfs loaded without INSTALL")' )
    rm -rf "$work"
    runHook postInstallCheck
  '';
}
