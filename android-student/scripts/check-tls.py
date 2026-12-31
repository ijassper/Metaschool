"""Check the release trust policy and live Ingrid endpoints with Python 3.13+."""
import hashlib
import socket
import ssl
import xml.etree.ElementTree as ET
from pathlib import Path

main = Path(__file__).resolve().parents[1] / "app/src/main"
policy = ET.parse(main / "res/xml/network_security_config.xml")
base = policy.find("base-config")
domain = policy.find("domain-config")
assert base.get("cleartextTrafficPermitted") == "false"
assert [c.get("src") for c in base.iter("certificates")] == ["system"]
assert [c.get("src") for c in domain.iter("certificates")] == ["system", "@raw/sectigo_r46"]
assert [d.attrib for d in domain.iter("domain")] == [{"includeSubdomains": "false"}] * 2
hosts = [d.text for d in domain.iter("domain")]
assert hosts == ["schoolingrid.com", "www.schoolingrid.com"]
root = (main / "res/raw/sectigo_r46.pem").read_text()
assert root.count("BEGIN CERTIFICATE") == 1
assert hashlib.sha256(ssl.PEM_cert_to_DER_cert(root)).hexdigest() == (
    "7bb647a62aeeac88bf257aa522d01ffea395e0ab45c73f93f65654ec38f25a06"
)

ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
ctx.load_verify_locations(cadata=root)
for host in hosts:
    with socket.create_connection((host, 443), timeout=10) as sock:
        with ctx.wrap_socket(sock, server_hostname=host) as conn:
            print(host, conn.version(), conn.getpeercert()["notAfter"])
            conn.sendall(f"GET /accounts/student-app/version/ HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode())
            status = conn.recv(256).splitlines()[0]
            print(status)
            if host == hosts[0]:
                assert b" 200 " in status
