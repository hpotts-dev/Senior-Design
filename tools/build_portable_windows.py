"""Build an extract-and-run ZIP from a Windows x64 Python 3.12 environment."""
from hashlib import file_digest
from importlib.metadata import version
from pathlib import Path
import re
import shutil
import subprocess
import sys
import sysconfig
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
LAUNCHERS = {
    "run_simulation": "diagnostic_app.py --simulate",
    "run_basler": "diagnostic_app.py",
    "run_postprocess": "postprocess_app.py",
    "configure_cameras": "diagnostic_app.py --configure-cameras",
    "check_windows": "-m beamdiag.doctor",
}
IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", "codex-*.pem")


def main():
    if sysconfig.get_platform() != "win-amd64" or sys.version_info[:2] != (3, 12):
        raise SystemExit("Build with standard Windows x64 Python 3.12.")
    requirements = ROOT / "requirements-release.txt"
    for pin in requirements.read_text(encoding="utf-8").splitlines():
        name, expected = pin.split("==")
        if version(name) != expected:
            raise SystemExit(f"Install {pin} in the build environment.")
    release = (ROOT / "VERSION").read_text(encoding="ascii").strip()
    if not re.fullmatch(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}", release):
        raise SystemExit("VERSION must contain a stable version such as 1.1.0.")

    destination = ROOT / "dist" / "BeamDiagnostics-Windows-x64.zip"
    destination.parent.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as work:
        stage = Path(work) / "BeamDiagnostics"
        runtime = stage / ".runtime"
        runtime.mkdir(parents=True)
        base = Path(sys.base_prefix)
        for name in ("python.exe", "python3.dll", "python312.dll",
                     "vcruntime140.dll", "vcruntime140_1.dll", "LICENSE.txt"):
            shutil.copy2(base / name, runtime)
        shutil.copytree(base / "DLLs", runtime / "DLLs", ignore=IGNORE)
        shutil.copytree(base / "Lib", runtime / "Lib", ignore=shutil.ignore_patterns(
            "__pycache__", "*.pyc", "site-packages", "ensurepip", "test", "idle_test", "codex-*.pem"))
        packages = runtime / "Lib" / "site-packages"
        subprocess.run([sys.executable, "-m", "pip", "install", "--only-binary=:all:",
                        "--no-compile", "--target", str(packages), "-r", str(requirements)],
                       check=True)
        (runtime / "python312._pth").write_text(
            "Lib\nDLLs\nLib/site-packages\n..\n", encoding="ascii")
        shutil.copytree(ROOT / "beamdiag", stage / "beamdiag", ignore=IGNORE)
        for name in ("diagnostic_app.py", "postprocess_app.py", "pid_controller.py", "portable_launch.py", "updater.py",
                     "VERSION", "config.example.toml",
                     "README.md", "NETWORK_SETUP.md", "LIVE_CAPTURE_GUIDE.md",
                     "USER_GUIDE.md", "POST_PROCESSING.md", "THIRD_PARTY.md", "requirements-release.txt"):
            shutil.copy2(ROOT / name, stage)
        shutil.copytree(ROOT / "licenses", stage / "licenses")
        shutil.copy2(ROOT / "config.example.toml", stage / "config.toml")
        for name, args in LAUNCHERS.items():
            (stage / f"{name}.cmd").write_text(
                f'@echo off\nsetlocal\n"%~dp0.runtime\\python.exe" -X utf8 "%~dp0portable_launch.py" {args} %*\n',
                encoding="ascii")
        subprocess.run([str(runtime / "python.exe"), "-m", "compileall", "-q", "-f",
                        "--invalidation-mode", "checked-hash", str(stage)], check=True)
        archive_path = Path(work) / destination.name
        with ZipFile(archive_path, "w", ZIP_DEFLATED, compresslevel=3) as archive:
            for path in sorted(stage.rglob("*")):
                if path.is_file():
                    archive.write(path, path.relative_to(stage.parent).as_posix())
        checksum_path = Path(work) / (destination.name + ".sha256")
        with archive_path.open("rb") as stream:
            digest = file_digest(stream, "sha256").hexdigest()
        checksum_path.write_text(f"{digest}  {destination.name}\n", encoding="ascii")
        archive_path.replace(destination)
        checksum_path.replace(destination.with_suffix(".zip.sha256"))
    print(destination)


if __name__ == "__main__":
    main()


