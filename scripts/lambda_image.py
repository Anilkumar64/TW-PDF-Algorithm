"""Fetch a pinned public AWS Lambda image and run its entry point in rootless Linux namespaces."""

import hashlib
import json
import os
from pathlib import Path
import posixpath
import shutil
import tarfile
from tempfile import TemporaryDirectory
from urllib.request import Request, urlopen

# public.ecr.aws/lambda/python:3.12 for Linux x86_64. Update only after review.
DIGEST = "f79051a4f78251e1954c4687bf8baa8314fae6e258077c2cd3c8afc1bba09fe9"
CACHE = Path(__file__).resolve().parents[1] / "dist" / ".lambda-local" / "blobs"


def image_file(digest, *, manifest=False):
    """Verify every cached or downloaded public layer before trusting its contents."""
    root = "https://public.ecr.aws"
    path = CACHE / ("manifest.json" if manifest else digest)
    if path.is_file():
        with path.open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() == digest:
                return path
    CACHE.mkdir(parents=True, exist_ok=True)
    with urlopen(
        root + "/token/?service=public.ecr.aws&scope=repository:lambda/python:pull",
        timeout=30,
    ) as response:
        token = json.load(response)["token"]
    endpoint = "manifests" if manifest else "blobs"
    req = Request(
        f"{root}/v2/lambda/python/{endpoint}/sha256:{digest}",
        headers={
            "Authorization": "Bearer " + token,
            "Accept": "application/vnd.docker.distribution.manifest.v2+json, application/vnd.oci.image.manifest.v1+json"
            if manifest
            else "*/*",
        },
    )
    with TemporaryDirectory(dir=CACHE) as temp:
        target = Path(temp) / "layer"
        with urlopen(req, timeout=120) as data, target.open("wb") as out:
            shutil.copyfileobj(data, out)
        with target.open("rb") as tmp:
            if hashlib.file_digest(tmp, "sha256").hexdigest() != digest:
                raise ValueError("Incorrect AWS image digest")
        os.replace(target, path)
    return path


def safe_member(item, destination):
    """Keep AL2023 links inside the rootfs and let Python reject unsafe tar entries."""
    if not item.name or item.isdev():
        return None
    if Path(item.name).name.startswith(".wh."):
        raise ValueError("Unexpected overlay deletion in pinned image")
    if item.issym() and item.linkname.startswith("/"):
        relative = posixpath.relpath(item.linkname, "/" + posixpath.dirname(item.name))
        item = item.replace(linkname=relative)
    return tarfile.data_filter(item, destination)


def unpack(root):
    """Unpack the pinned OCI manifest in order, into a fresh private directory."""
    manifest = json.loads(image_file(DIGEST, manifest=True).read_bytes())
    config = json.loads(image_file(manifest["config"]["digest"][7:]).read_bytes())
    if (config["os"], config["architecture"]) != ("linux", "amd64"):
        raise ValueError("Wrong image platform")
    root.mkdir(mode=0o700)
    for layer in manifest["layers"]:
        with tarfile.open(image_file(layer["digest"][7:])) as tar:
            tar.extractall(root, filter=safe_member)
    return dict(entry.split("=", 1) for entry in config["config"]["Env"])


def console():
    """Inside the isolated namespace, forward one event at a time to the real RIE endpoint."""
    import http.client
    import socket
    import subprocess
    import sys
    import time

    config = json.loads(sys.stdin.readline())
    os.environ.update(config)
    runtime = subprocess.Popen(
        ["/lambda-entrypoint.sh", "lambda_handler.handler"],
        stdin=subprocess.DEVNULL,
        stdout=sys.stderr,
    )
    try:
        for _ in range(250):
            if runtime.poll() is not None:
                raise RuntimeError("Lambda emulator exited during startup")
            try:
                with socket.create_connection(("127.0.0.1", 8080), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.04)
        else:
            raise TimeoutError("Lambda runtime did not start")
        print(
            json.dumps(
                {
                    "python": sys.version.split()[0],
                    "system": Path("/etc/os-release").read_text().splitlines()[:2],
                }
            ),
            flush=True,
        )
        for line in sys.stdin.buffer:
            connection = http.client.HTTPConnection("127.0.0.1", 8080, timeout=45)
            try:
                connection.request(
                    "POST",
                    "/2015-03-31/functions/function/invocations",
                    line,
                    {"Content-Type": "application/json"},
                )
                response = connection.getresponse()
                try:
                    body = json.loads(response.read())
                except json.JSONDecodeError:
                    # A hard runtime reset may have no proxy response at all.
                    body = {"errorType": "EmptyRuntimeResponse"}
                if response.status != 200 or "statusCode" not in body:
                    body = {"runtime_error": body.get("errorType", "EmulatorError")}
                print(json.dumps(body, separators=(",", ":")), flush=True)
            finally:
                connection.close()
    finally:
        runtime.terminate()
        runtime.wait(timeout=5)


class Worker:
    """One warm Lambda environment, isolated from host credentials and external networking."""

    def __init__(self, root, bundle, scratch, env, *, mounts=()):
        import subprocess

        scratch.mkdir(mode=0o700)
        self.scratch = scratch
        self.log = (scratch.parent / (scratch.name + ".log")).open("wb")
        args = [
            "bwrap",
            "--unshare-all",
            "--die-with-parent",
            "--new-session",
            "--clearenv",
            "--ro-bind",
            str(root),
            "/",
            "--dev",
            "/dev",
            "--proc",
            "/proc",
            "--bind",
            str(scratch),
            "/tmp",
            "--ro-bind",
            str(bundle),
            "/var/task",
            "--tmpfs",
            "/opt",
            "--ro-bind",
            str(Path(__file__).resolve()),
            "/opt/console.py",
            "--chdir",
            "/var/task",
            "--setenv",
            "LD_LIBRARY_PATH",
            env["LD_LIBRARY_PATH"],
        ]
        for path, target in mounts:
            args.extend(["--ro-bind", str(path), target])
        self.process = subprocess.Popen(
            [*args, "/var/lang/bin/python3.12", "-BIS", "/opt/console.py"],
            env={"PATH": "/usr/bin:/bin"},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.log,
        )
        try:
            self.info = self.send(env)
        except BaseException:
            self.close()
            raise

    def send(self, event):
        """Bound response waits and pass secrets through a private pipe, never an argument."""
        from select import select

        self.process.stdin.write(
            json.dumps(event, separators=(",", ":")).encode() + b"\n"
        )
        self.process.stdin.flush()
        if not select([self.process.stdout], [], [], 55)[0]:
            raise TimeoutError("Local emulator response deadline")
        response = self.process.stdout.readline()
        if not response:
            raise RuntimeError("Emulator terminated unexpectedly")
        return json.loads(response)

    def close(self):
        """Close the emulator and its private process namespace after the test."""
        import subprocess

        try:
            self.process.stdin.close()
            self.process.wait(timeout=8)
        except (BrokenPipeError, subprocess.TimeoutExpired):
            self.process.kill()
            self.process.wait()
        finally:
            self.process.stdout.close()
            self.log.close()


if __name__ == "__main__":
    console()
