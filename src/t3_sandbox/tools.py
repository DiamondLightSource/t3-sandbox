"""Private Node wheel and the pinned, standalone devcontainer CLI bundle."""

import hashlib
import io
import os
import ssl
import tarfile
import urllib.request
from http.client import HTTPException
from importlib.metadata import distribution
from pathlib import Path
from tempfile import NamedTemporaryFile

from .config import RefusalError

CLI = "0.92.0"
SHA256 = "377d0455fd852e5b0055a27ea7e0067c9ca3dac726e0e36506cd5a69d54998fb"


def _archive() -> bytes:
    cache = Path.home() / ".cache/t3-sandbox"
    archive = cache / f"cli-{CLI}.tgz"
    cached = archive.is_file()
    if cached:
        data = archive.read_bytes()
    else:
        rhel = Path("/etc/pki/tls/certs/ca-bundle.crt")
        try:
            context = ssl.create_default_context(
                cafile=rhel
                if rhel.is_file() and not os.getenv("SSL_CERT_FILE")
                else None
            )
            url = f"https://registry.npmjs.org/@devcontainers/cli/-/cli-{CLI}.tgz"
            with urllib.request.urlopen(url, timeout=60, context=context) as response:
                data = response.read(8 << 20)
        except (OSError, HTTPException, ValueError):
            raise RefusalError(
                f"Cannot download devcontainer CLI {CLI} from npm. "
                "Check network access, proxy settings and trusted certificates."
            ) from None
    if hashlib.sha256(data).hexdigest() != SHA256:
        raise RefusalError(
            "Invalid devcontainer CLI checksum. Clear ~/.cache/t3-sandbox"
        )
    if not cached:
        cache.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=cache, delete=False) as temp:
            temp.write(data)
        Path(temp.name).replace(archive)
    return data


def devcontainer(directory: Path) -> list[str]:
    node = distribution("nodejs-wheel-binaries").locate_file("nodejs_wheel/bin/node")
    bundle = directory / "devcontainer.js"
    with tarfile.open(fileobj=io.BytesIO(_archive())) as archive:
        script = archive.extractfile("package/dist/spec-node/devContainersSpecCLI.js")
        if script is None:
            raise RefusalError("Missing devcontainer CLI bundle")
        bundle.write_bytes(script.read())
    return [str(node), str(bundle)]
