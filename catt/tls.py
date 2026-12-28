"""A certificate for the addresses of a local network, where no authority gives them.

It is signed by an authority made just for it, whose key is thrown away: whoever
installs it in a phone only trusts this certificate, and it can't sign another.
"""

import ipaddress
import os
import shutil
import ssl
import subprocess
import tempfile
from pathlib import Path

from .error import CattUserError

# The most that iOS accepts.
DAYS = 825
RENEW_BEFORE = 30 * 24 * 3600
CONFIG = """
[req]
distinguished_name = dn
prompt = no
[dn]
CN = catt remote
[ca]
basicConstraints = critical, CA:TRUE, pathlen:0
keyUsage = critical, keyCertSign
subjectKeyIdentifier = hash
[server]
basicConstraints = critical, CA:FALSE
keyUsage = critical, digitalSignature
extendedKeyUsage = serverAuth
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
subjectAltName = {}
"""


def _openssl(*args):
    try:
        return subprocess.run(
            ["openssl", *map(str, args)], capture_output=True, text=True, timeout=30
        )
    except FileNotFoundError:
        raise CattUserError("openssl is not installed")
    except subprocess.TimeoutExpired:
        raise CattUserError("openssl does not answer")


def _addresses(address):
    """All those that the computer may be given in this network."""
    ip = ipaddress.ip_address(address)
    if ip.version == 4 and ip.is_private and not ip.is_loopback:
        return list(ipaddress.ip_network(address + "/24", strict=False).hosts())
    return [ip]


def _is_valid(server, address):
    if not server.exists():
        return False
    alive = _openssl("x509", "-in", server, "-noout", "-checkend", RENEW_BEFORE)
    covers = _openssl("x509", "-in", server, "-noout", "-checkip", address)
    return alive.returncode == 0 and "does match" in covers.stdout


def _make(folder, address):
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        config = tmp / "config"
        names = ",".join("IP:{}".format(ip) for ip in _addresses(address))
        config.write_text(CONFIG.format(names))
        key = ("-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-noenc")
        for args in (
            ("req", "-x509", *key, "-config", config, "-extensions", "ca",
             "-days", DAYS, "-keyout", tmp / "ca.key", "-out", tmp / "ca.crt"),
            # Another name than the one that signs it.
            ("req", *key, "-config", config, "-subj", "/CN=" + address,
             "-keyout", tmp / "server.key", "-out", tmp / "server.csr"),
            ("x509", "-req", "-in", tmp / "server.csr", "-CA", tmp / "ca.crt",
             "-CAkey", tmp / "ca.key", "-extfile", config, "-extensions", "server",
             "-days", DAYS, "-out", tmp / "server.crt"),
        ):  # fmt: skip
            result = _openssl(*args)
            if result.returncode:
                raise CattUserError(
                    "Could not make a certificate: " + result.stderr.strip()[-300:]
                )
        folder.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(tmp / "ca.crt", folder / "ca.crt")
        new = folder / "server.new"
        new.unlink(missing_ok=True)
        fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write((tmp / "server.crt").read_text() + (tmp / "server.key").read_text())
        new.replace(folder / "server.pem")


def get_context(folder, address):
    """How to serve at `address`. The certificate is kept in `folder`, along with
    the `ca.crt` to install."""
    server = folder / "server.pem"
    if not _is_valid(server, address):
        _make(folder, address)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(server)
    return context
