"""Build and smoke-test a self-contained release for the current host."""
import hashlib
import json
import os
from importlib.metadata import distributions
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import sysconfig


ROOT = Path(__file__).resolve().parents[1]
TARGETS = {
    ("Darwin", "arm64"): "darwin-arm64",
    ("Windows", "arm64"): "win32-arm64",
    ("Windows", "amd64"): "win32-x64",
}


def third_party_notices() -> str:
    python_license = Path(sysconfig.get_path("stdlib")) / "LICENSE.txt"
    if not python_license.is_file():
        python_license = Path(sys.base_prefix) / "LICENSE.txt"
    notices = ["# Third-party notices", "## Python", python_license.read_text(encoding="utf-8")]
    for package in sorted(distributions(), key=lambda item: item.metadata["Name"].lower()):
        name = package.metadata["Name"]
        notices.extend([f"## {name} {package.version}", package.metadata.get("License-Expression") or package.metadata.get("License") or "See attached notices."])
        for path in sorted(package.files or ()):
            if "licenses" in path.parts or path.name.lower().startswith(("licens", "licenc", "copying", "notice", "authors")):
                file = package.locate_file(path)
                if file.is_file():
                    notices.extend([f"### {path.name}", file.read_text(encoding="utf-8", errors="replace")])
    return "\n\n".join(notices) + "\n"


def main() -> None:
    target = TARGETS[(platform.system(), platform.machine().lower())]
    expected_target = os.environ.get("NSSUD_BUILD_TARGET", target)
    if target != expected_target:
        raise RuntimeError(f"Interpreter platform {target} differs from requested target {expected_target}")
    source_manifest = json.loads((ROOT / "source-sha256.json").read_text(encoding="utf-8"))
    for path, digest in source_manifest.items():
        if hashlib.sha256((ROOT / path).read_bytes()).hexdigest() != digest:
            raise RuntimeError(f"Gravity source digest differs for {path}")
    folder = ROOT / "build"
    folder.mkdir(exist_ok=True)
    notice = folder / "THIRD_PARTY_NOTICES.md"
    notice.write_text(third_party_notices(), encoding="utf-8")
    subprocess.run(
        [
            sys.executable, "-m", "PyInstaller", "--log-level", "WARN",
            "--noconfirm", "--onefile", "--name", "nssud-mcp", "--paths", "src",
            "--collect-data", "fastmcp", "--recursive-copy-metadata", "fastmcp",
            "--add-data", "LICENSE:.", "--add-data", f"{notice}:.", "scripts/run_nssud.py",
        ],
        check=True,
        cwd=ROOT,
    )
    extension = ".exe" if platform.system() == "Windows" else ""
    build = ROOT / "dist" / f"nssud-mcp{extension}"
    subprocess.run([sys.executable, str(ROOT / "tests" / "smoke.py"), str(build)], check=True)
    release = ROOT / "dist" / target
    release.mkdir(exist_ok=True)
    binary = release / f"nssud-mcp-{target}{extension}"
    shutil.copy2(build, binary)
    shutil.copyfile(notice, release / f"THIRD_PARTY_NOTICES-{target}.md")
    with binary.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    (release / f"sha256-{target}.txt").write_text(f"{digest}  {binary.name}\n", encoding="ascii", newline="\n")
    print(f"{binary.name}  {binary.stat().st_size} bytes  {digest}")


if __name__ == "__main__":
    main()
