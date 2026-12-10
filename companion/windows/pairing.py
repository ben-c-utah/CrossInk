"""Create one persistent LAN pairing under the Windows user's local app data."""
import datetime as dt
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import secrets
import socket
import tempfile

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

PORT = 8765


def default_host():
    # UDP connect selects a route without sending application data.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))
            return probe.getsockname()[0]
        except OSError:
            return "127.0.0.1"


def local_ip(host):
    address = ipaddress.IPv4Address(host)
    if address.is_loopback or any(address in ipaddress.ip_network(net) for net in
                                  ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
        return address
    raise ValueError("Choose your PC's private Wi-Fi IPv4 address.")


def issue_pairing(folder, address):
    # The CA key is only needed while issuing the server cert. Never persist it.
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    server_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "CrossInk personal pairing")])
    server_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, str(address))])
    start = dt.datetime(2020, 1, 1, tzinfo=dt.timezone.utc)
    end = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=3650)

    def builder(subject, key):
        return (x509.CertificateBuilder().subject_name(subject).issuer_name(ca_name)
                .public_key(key.public_key()).serial_number(x509.random_serial_number())
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), False)
                .not_valid_before(start).not_valid_after(end))

    ca = (builder(ca_name, ca_key).add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
          .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
          .sign(ca_key, hashes.SHA256()))
    leaf = (builder(server_name, server_key).add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(address)]), False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
            .sign(ca_key, hashes.SHA256()))
    phone_token = secrets.token_urlsafe(32)
    reader_token = secrets.token_urlsafe(32)
    pem = serialization.Encoding.PEM
    (folder / "server.key").write_bytes(server_key.private_bytes(
        pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    (folder / "server.pem").write_bytes(leaf.public_bytes(pem))
    (folder / "codex-reader.cfg").write_bytes(
        f"{address}\n{reader_token}\n".encode("ascii") + ca.public_bytes(pem))
    (folder / "codex-phone.json").write_text(json.dumps({
        "host": str(address), "port": PORT, "token": phone_token,
        "fingerprint": hashlib.sha256(leaf.public_bytes(serialization.Encoding.DER)).hexdigest()
    }, indent=2), encoding="utf-8")


def pairing(host, root=None):
    address = local_ip(host)
    if root is None:
        root = Path(os.environ["LOCALAPPDATA"]) / "CrossInk" / "CodexBridge"
    root.mkdir(parents=True, exist_ok=True)
    folder = root / str(address)
    if not folder.exists():
        import shutil
        temporary = Path(tempfile.mkdtemp(dir=root))
        try:
            issue_pairing(temporary, address)
            try:
                temporary.rename(folder)
            except FileExistsError:
                pass
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)
    reader = (folder / "codex-reader.cfg").read_text(encoding="ascii").splitlines()
    phone = json.loads((folder / "codex-phone.json").read_text(encoding="utf-8"))
    if reader[0] != str(address) or phone["host"] != str(address):
        raise ValueError("Pairing address mismatch")
    return folder, reader[1], phone["token"]
