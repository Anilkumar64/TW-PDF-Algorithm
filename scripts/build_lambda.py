"""Build a ZIP for the Python 3.12 x86_64 Lambda runtime using the locked wheels."""

import argparse
from pathlib import Path
import shutil
import subprocess
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ZIP = ROOT / "dist" / "TW-PDF-Lambda-py312-x86_64.zip"
# Gunicorn, Uvicorn and their exclusive dependencies belong to server.py.
SERVER_PACKAGES = {"gunicorn", "uvicorn", "click", "h11", "python-dotenv"}


def application_files(root):
    """Include only the entry points, service modules and approved resource types."""
    for name in ("lambda_handler.py", "main.py", "settings.py"):
        yield root / name
    for package in ("adapters", "api", "core", "models", "services"):
        for source in (root / package).glob("*.py"):
            if source.name not in {"health_supervisor.py", "health_listener.py"}:
                yield source
    yield from (root / "templates").rglob("*.pdf")
    for path in (root / "config").rglob("*"):
        if path.suffix in {".json", ".ttf"} or path.name in {"LICENSE", "LICENSE-Noto"}:
            yield path


def install_wheels(directory):
    """Select complete pinned entries with their hashes. Fail on missing dependencies."""
    lock = directory / "lambda.lock"
    include = True
    with lock.open("w") as output:
        for line in (ROOT / "requirements.lock").read_text().splitlines(keepends=True):
            if line and line[0].isalnum():
                include = line.partition("==")[0] not in SERVER_PACKAGES
            if include:
                output.write(line)
    dependencies = directory / "site"
    subprocess.run(
        [
            "uv",
            "pip",
            "install",
            "--target",
            str(dependencies),
            "--python-version",
            "3.12",
            "--python-platform",
            "x86_64-manylinux_2_28",
            "--only-binary",
            ":all:",
            "--require-hashes",
            "-r",
            str(lock),
            "-r",
            str(ROOT / "requirements-lambda.lock"),
        ],
        check=True,
    )
    return dependencies


def add_file(bundle, source, relative):
    """Give identical code and locked wheels stable ZIP metadata across checkouts."""
    entry = ZipInfo(relative.as_posix())
    entry.create_system = 3
    entry.external_attr = 0o100644 << 16
    bundle.writestr(entry, source.read_bytes(), compress_type=ZIP_DEFLATED, compresslevel=9)


def build(destination):
    """Prepare and verify an isolated package before replacing the destination ZIP."""
    if destination.suffix != ".zip":
        raise ValueError("Choose a .zip destination.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        directory = Path(temp)
        dependencies = install_wheels(directory)
        archive = directory / "package.zip"
        with ZipFile(archive, "w", ZIP_DEFLATED, compresslevel=9) as bundle:
            for source in sorted(application_files(ROOT)):
                if source.is_symlink() or not source.resolve().is_relative_to(ROOT):
                    raise ValueError(f"Unexpected resource link {source.name}")
                add_file(bundle, source, source.relative_to(ROOT))
            for source in sorted(dependencies.rglob("*")):
                relative = source.relative_to(dependencies)
                if any(
                    part.startswith(".")
                    or part in {"bin", "__pycache__", "mupdf-devel"}
                    for part in relative.parts
                ):
                    continue
                if source.is_file() and source.suffix != ".pyc":
                    add_file(bundle, source, relative)

        with ZipFile(archive) as bundle:
            if bundle.testzip() or len(set(bundle.namelist())) != len(
                bundle.namelist()
            ):
                raise ValueError("Corrupted ZIP or duplicate paths.")
            if sum(item.file_size for item in bundle.infolist()) > 250 * 1024**2:
                raise ValueError("Unpacked bundle exceeds the Lambda size limit.")
        archive.chmod(0o600)
        archive.replace(destination)
    size = destination.stat().st_size
    print(f"{destination} ({size / 1024**2:.2f} MiB)")
    if size > 50 * 1024**2:
        print("Upload this ZIP through S3.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_ZIP)
    args = parser.parse_args()
    if not shutil.which("uv"):
        parser.error("Install uv to resolve the Linux wheels.")
    build(args.output.resolve())
