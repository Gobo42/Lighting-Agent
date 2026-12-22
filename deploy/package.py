#!/usr/bin/env python3
"""Build the Linux diagnostic and controller distribution archive."""
import argparse
import hashlib
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tarfile
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
BUILD = Path("/build")
WORK = BUILD / "lighting-agent"
DIST = ROOT / "dist"


def run(*args):
    subprocess.run(args, cwd=ROOT, check=True)


def public_metadata(member):
    # Keep build host account names and IDs out of the archive.
    member.uid = member.gid = 0
    member.uname = member.gname = "root"
    return member


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", action="store_true", help="Use the release name without a build timestamp")
    args = parser.parse_args()
    version = (ROOT / "VERSION").read_text().strip()
    if not re.fullmatch(r"[0-9]+\.[0-9]+(?:\.[0-9]+)?", version):
        raise SystemExit("VERSION must contain major.minor or major.minor.patch")
    suffix = "" if args.release else time.strftime("-%Y%m%dT%H%M%SZ", time.gmtime())
    filename = f"lighting-agent-v{version}-linux-x86_64{suffix}.tar.gz"
    os.umask(0o027)
    if (platform.system(), platform.machine()) != ("Linux", "x86_64"):
        raise SystemExit("Use a Linux x86_64 build host compatible with the destination.")
    if not BUILD.is_mount() or not os.access(BUILD, os.W_OK) or shutil.disk_usage(BUILD).free < 1024**3:
        raise SystemExit("Mount a writable /build with at least 1 GiB free.")
    for directory in (BUILD / "tmp", WORK, DIST):
        if directory.is_symlink():
            raise SystemExit(f"Refusing symlink {directory}")
        directory.mkdir(mode=0o750, exist_ok=True)
        if not directory.is_dir() or not os.access(directory, os.W_OK):
            raise SystemExit(f"Not a writable directory {directory}")
    for output in (DIST / filename, DIST / (filename + ".sha256")):
        if output.exists() or output.is_symlink():
            raise SystemExit(f"Refusing to overwrite {output}")
    if WORK.stat().st_uid != os.geteuid() or WORK.stat().st_mode & 0o022:
        raise SystemExit("Use a private, owner-controlled /build/lighting-agent.")
    for name in ("uv-cache", "cache", "pyinstaller-cache", "pip-cache"):
        if (WORK / name).is_symlink():
            raise SystemExit("Refusing symlinked build cache.")
    os.environ.update(TMPDIR="/build/tmp", PYTHONDONTWRITEBYTECODE="1",
                      UV_CACHE_DIR=str(WORK / "uv-cache"), UV_PYTHON_DOWNLOADS="never",
                      UV_PYTHON_INSTALL_DIR=str(WORK / "python"), XDG_CACHE_HOME=str(WORK / "cache"),
                      PYINSTALLER_CONFIG_DIR=str(WORK / "pyinstaller-cache"),
                      PIP_CACHE_DIR=str(WORK / "pip-cache"))
    tree = Path(tempfile.mkdtemp(dir=WORK, prefix="build-"))
    tree.chmod(0o750)
    venv = tree / "venv"
    python = venv / "bin/python"
    run("uv", "venv", "--python", "/usr/bin/python3", venv)
    run("uv", "pip", "install", "--python", python, "-r", "requirements-build.txt")
    run(python, "-B", "-m", "unittest", "discover", "-v")
    for name, source in (("lighting-diagnostic", "lighting_diagnostic.py"),
                         ("lighting-controller", "lighting_service.py")):
        assets = ["--add-data", f"{ROOT / 'VERSION'}:."]
        if name == "lighting-controller":
            for asset in ("index.html", "editor.js", "devices.html", "devices.js"):
                assets.extend(("--add-data", f"{ROOT / 'web_assets' / asset}:web_assets"))
        run(python, "-B", "-m", "PyInstaller", "--log-level", "WARN", "--onedir",
            "--name", name, "--hidden-import", "encodings.cp437",
            "--specpath", tree, "--workpath", tree / "work", "--distpath", tree / "out",
            *assets, ROOT / source)
    app = tree / "lighting-agent"
    app.mkdir(mode=0o750)
    (app / "bin").mkdir(mode=0o750)
    for name in ("lighting-diagnostic", "lighting-controller"):
        (tree / "out" / name).rename(app / "bin" / name)
        run(app / "bin" / name / name, "--help")
        reported = subprocess.check_output([app / "bin" / name / name, "--version"], text=True)
        if reported.strip() != f"{name} v{version}":
            raise SystemExit(f"Unexpected version from {name}")
    for name in ("VERSION", "README.md", "LICENSE"):
        shutil.copyfile(ROOT / name, app / name)
    (app / "config/credentials").mkdir(mode=0o700, parents=True)
    (app / "config/mcp/apps.d").mkdir(mode=0o750, parents=True)
    (app / "config/mcp/connections").mkdir(mode=0o750, parents=True)
    (app / "config/mcp/credentials").mkdir(mode=0o700, parents=True)
    for name in ("controller.example.json", "credentials.example.json", "schema.sql",
                 "upgrade-solar.sql", "upgrade-script-mode.sql", "upgrade-device-settings.sql",
                 "upgrade-device-mac.sql", "upgrade-randomization.sql",
                 "solar-script.example.json", "clock-script.example.json",
                 "p135-daylight.example.json", "provision-accounts.sql.template"):
        shutil.copyfile(ROOT / "config" / name, app / "config" / name)
    for name in ("database", "web", "skylora", "tplink"):
        shutil.copyfile(ROOT / f"config/credentials/{name}.example.json",
                        app / f"config/credentials/{name}.example.json")
    for name in ("apps.d/lighting.json", "connections/lighting.json",
                 "credentials/lighting.example.json"):
        shutil.copyfile(ROOT / "config/mcp" / name, app / "config/mcp" / name)
    # Git ignores do not protect release archives. Include only public files.
    for name in ("docs/installation.md", "docs/configuration.md", "docs/scripts.md",
                 "docs/authentik-sso.md", "deploy/install.sh", "deploy/package.py",
                 "deploy/lighting-agent.service", "deploy/nginx/lighting-agent.example.conf"):
        (app / name).parent.mkdir(mode=0o750, parents=True, exist_ok=True)
        shutil.copy(ROOT / name, app / name)
    shutil.copyfile(ROOT / "requirements-build.txt", app / "requirements-build.txt")
    for path in app.rglob("*"):
        if path.is_symlink():
            if not path.resolve(strict=True).is_relative_to(app):
                raise SystemExit("Runtime contains an external symlink.")
        elif path.is_dir():
            path.chmod(0o700 if path.name == "credentials" else 0o750)
        elif path.stat().st_mode & 0o111:
            path.chmod(0o750)
        else:
            path.chmod(0o640)
    archive = tree / filename
    with tarfile.open(archive, "x:gz") as out:
        out.add(app, arcname=app.name, filter=public_metadata)
    with tarfile.open(archive) as check:
        members = check.getmembers()
        if not members or any(Path(m.name).parts[0] != app.name or ".." in Path(m.name).parts for m in members):
            raise SystemExit("Unexpected archive layout.")
        for member in members:
            tarfile.data_filter(member, tree / "check")
    with archive.open("rb") as f:
        digest = hashlib.file_digest(f, "sha256").hexdigest()
    with archive.open("rb") as source, (DIST / filename).open("xb") as target:
        shutil.copyfileobj(source, target)
    with (DIST / (filename + ".sha256")).open("x") as out:
        out.write(f"{digest}  {filename}\n")
    print(f"Archive {DIST / filename}\nController {app / 'bin/lighting-controller/lighting-controller'}")


if __name__ == "__main__":
    main()
