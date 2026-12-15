#!/usr/bin/python3
# Complete a configuration seeded from an OpenNebula context with what only the
# VM itself can add. barerouter-seed.sh runs this before it installs the file.
#
# Usage: barerouter-seed-context.py <config.boot> <file of ETH<n>_MAC lines>
#        barerouter-seed-context.py --check
#
# Every step leaves alone a configuration that already has the setting, and a
# step that cannot be done is reported and skipped: a router that boots without
# one of them can be reached and fixed, one without a configuration cannot. What
# is printed goes to the console through the seed.
#
# The modules of the image are used rather than text edits, so that the file is
# parsed and written the way the router itself does it. They move with vyos-1x,
# which is why inject-appliance.sh runs --check in the image it has just built.
import base64
import datetime
import hashlib
import re
import sys
from pathlib import Path

TEMPLATES = Path("/opt/vyatta/share/vyatta-cfg/templates")
API_CERT = "barerouter-api"
MAC_LINE = re.compile(r"^ETH(\d+)_MAC='(.*)'$")
MAC = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")


def say(msg):
    print(msg, flush=True)


def console_kernel(config):
    """Keep the kernel console on the serial port.

    A console device without `kernel` moves the kernel console off the port at
    the next boot (vyos-1x T8375), and the serial console is the only way to
    read a boot that went wrong. A controller that also renders for images
    older than the node cannot write it.
    """
    device = ["system", "console", "device", "ttyS0"]
    if not config.exists(device) or config.exists(device + ["kernel"]):
        return
    if not (TEMPLATES / "system/console/device/node.tag/kernel/node.def").exists():
        say("W: this image has no `kernel` node for a console device; ttyS0 left as seeded")
        return
    config.set(device + ["kernel"])


def api_certificate(config):
    """Give the HTTPS API a certificate of this router's own.

    Without one nginx serves the certificate the ssl-cert package generated
    while the image was built, so every router booted from a release would
    present the same certificate, and its private key is in the published
    image. A key made here never leaves the VM: the controller is not handed
    it, it remembers the fingerprint printed below on its first connection.
    """
    https = ["service", "https"]
    if not config.exists(https) or config.exists(https + ["certificates", "certificate"]):
        return

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    host = "barerouter"
    if config.exists(["system", "host-name"]):
        host = config.return_value(["system", "host-name"])

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])
    # The clock of a VM on its first boot is whatever the host gave it; a day
    # back keeps a controller a little behind from seeing a future certificate.
    # Nothing renews the certificate, and it is trusted by its fingerprint.
    now = datetime.datetime.utcnow()
    builder = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False)
    )
    cert = builder.sign(key, hashes.SHA256())

    cert_der = cert.public_bytes(serialization.Encoding.DER)
    # PKCS#8 is the one form the router reads a private key in.
    key_der = key.private_bytes(
        serialization.Encoding.DER,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )

    base = ["pki", "certificate", API_CERT]
    config.set(base + ["certificate"], value=base64.b64encode(cert_der).decode())
    config.set(base + ["private", "key"], value=base64.b64encode(key_der).decode())
    config.set_tag(["pki", "certificate"])
    config.set(https + ["certificates", "certificate"], value=API_CERT)

    digest = hashlib.sha256(cert_der).hexdigest().upper()
    fingerprint = ":".join(digest[i:i + 2] for i in range(0, len(digest), 2))
    say(f"generated the certificate of the HTTPS API, SHA-256 fingerprint {fingerprint}")


def complete(path):
    from vyos.component_version import append_system_version
    from vyos.configtree import ConfigTree

    config = ConfigTree(Path(path).read_text())
    for step in (console_kernel, api_certificate):
        try:
            step(config)
        except Exception as e:
            say(f"W: {step.__name__} failed: {e}")
    text = config.to_string()
    Path(path).write_text(text)

    # The controller writes current syntax but cannot know the component
    # versions of this image, and a file without the footer is taken for
    # version 0 and migrated from scratch on every boot.
    if not re.search(r"^// vyos-config-version:", text, re.M):
        append_system_version(path)


def read_macs(path):
    macs = {}
    for line in Path(path).read_text().splitlines():
        m = MAC_LINE.match(line)
        if m:
            macs[int(m.group(1))] = m.group(2).lower()
    return macs


def bind_nics(macs):
    """Give each NIC the name the context gives its MAC: ETH<n>_MAC is eth<n>.

    The controller writes the configuration against eth0, eth1 and so on in the
    order of the NICs in the VM template, and OpenNebula numbers ETH<n>_MAC the
    same way, but it assigns the MACs only when it allocates the VM, after the
    configuration is rendered. Left alone, the router names new NICs by their
    PCI position, which is the hypervisor's choice and not the template's.

    The names are kept in the interface map, by the slot a NIC sits in. This
    fills the map the way the migration of the old `hw-id` node does
    (interfaces 34-to-35), before vyos-router resolves the names for the first
    time.
    """
    from vyos.ifconfig.ifname_store import discover_devices
    from vyos.ifconfig.ifname_store import load_store
    from vyos.ifconfig.ifname_store import save_store

    devices = {device["mac"]: device for device in discover_devices()}
    store = load_store()
    entries = store["interfaces"]
    taken = set(entries.values())
    bound = []

    for index in sorted(macs):
        name, mac = f"eth{index}", macs[index]
        if not MAC.match(mac):
            say(f'W: context MAC "{mac}" for {name} is not a MAC address; {name} not bound')
            continue
        device = devices.get(mac)
        if device is None or not device["key"]:
            say(f"W: no NIC with the MAC {mac} of {name} in this VM; {name} not bound")
            continue
        if name in entries or device["key"] in taken:
            continue
        entries[name] = device["key"]
        taken.add(device["key"])
        bound.append(f"{name}={mac}")

    if not bound:
        return
    if save_store(store):
        say("bound " + " ".join(bound))
    else:
        say("W: the interface map could not be saved; NICs are named by position")


CHECK_CONFIG = """\
service {
    https {
        api {
            keys {
                id check {
                    key "check"
                }
            }
            rest {
            }
        }
    }
}
system {
    console {
        device ttyS0 {
            speed "115200"
        }
    }
    host-name "seed-check"
}
"""


def check():
    """Run every step against the image this file is installed in.

    A step that fails at boot is only a warning on a console nobody may be
    reading, so what the steps need from vyos-1x is proven while the image is
    built, where a failure stops the build.
    """
    import tempfile

    from vyos.configtree import ConfigTree

    with tempfile.NamedTemporaryFile("w", suffix=".boot", delete=False) as f:
        f.write(CHECK_CONFIG)
    complete(f.name)
    text = Path(f.name).read_text()
    Path(f.name).unlink()

    config = ConfigTree(text)
    wanted = (
        ["system", "console", "device", "ttyS0", "kernel"],
        ["pki", "certificate", API_CERT, "certificate"],
        ["pki", "certificate", API_CERT, "private", "key"],
        ["service", "https", "certificates", "certificate"],
    )
    missing = [" ".join(p) for p in wanted if not config.exists(p)]
    if missing:
        sys.exit("E: the seed did not set: " + "; ".join(missing))
    if not re.search(r"^// vyos-config-version:", text, re.M):
        sys.exit("E: the seed left the configuration without a version footer")

    # bind_nics writes the interface map, which a build must not do; what it
    # calls has to be there all the same.
    bind_nics({})
    print("I: the context seed works against this image")


def main():
    if sys.argv[1:] == ["--check"]:
        check()
        return
    if len(sys.argv) != 3:
        sys.exit("usage: barerouter-seed-context.py <config.boot> <nics> | --check")
    path, nics = sys.argv[1:3]
    try:
        complete(path)
    except Exception as e:
        sys.exit(f"W: the configuration could not be read or written back: {e}")
    try:
        bind_nics(read_macs(nics))
    except Exception as e:
        say(f"W: NICs not bound to the MACs of the context: {e}")


if __name__ == "__main__":
    main()
