#!/usr/bin/python3
# Make the configuration a router boots with out of an OpenNebula context.
# barerouter-seed.sh runs this on the first boot and installs what it wrote.
#
# Usage: barerouter-seed-context.py <context.sh> <config.boot to write>
#        barerouter-seed-context.py --check
#
# USER_DATA, when there is one, is the whole configuration, and the variables
# a zone sets for ordinary guests are not read: a controller that wrote the
# configuration would otherwise get a login or an address it never asked for.
# Without USER_DATA those variables are applied to the image's default.
#
# Exits non-zero, with nothing to install, when the context has no usable
# configuration. A step after that which cannot be done is reported and
# skipped: a router that boots without one of them can be reached and fixed,
# one without a configuration cannot. What is printed goes to the console
# through the seed.
#
# The modules of the image are used rather than text edits, so that the file is
# parsed and written the way the router itself does it. They move with vyos-1x,
# which is why inject-appliance.sh runs --check in the image it has just built.
import base64
import binascii
import ipaddress
import re
import subprocess
import sys
from pathlib import Path

TEMPLATES = Path("/opt/vyatta/share/vyatta-cfg/templates")
DEFAULT_CONFIG = Path("/usr/share/vyos/config.boot.default")
# Written by inject-appliance.sh while the image is built. vyos-1x computes the
# footer from its whole CLI reference, which takes over 200 MB, and a router
# of 512 MB is killed for it on its first boot, when live-config is generating
# locales at the same time. The footer is the same for every VM of an image.
FOOTER = Path("/usr/local/share/barerouter/config-version")
# Both forms vyos-1x reads a version from.
HAS_FOOTER = re.compile(r"^(// vyos-config-version:|/\* === vyatta-config-version:)", re.M)
MAC = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")
# The login the image is debranded to; see debrand/chroot.
LOGIN = ["system", "login", "user", "admin", "authentication"]
SSH_KEY = re.compile(
    r"^(ssh-rsa|ssh-ed25519|ecdsa-sha2-nistp(?:256|384|521)"
    r"|sk-ssh-ed25519@openssh\.com|sk-ecdsa-sha2-nistp256@openssh\.com)"
    r"\s+([A-Za-z0-9+/]+={0,2})(?:\s|$)"
)
# What vyos-1x accepts as an encrypted password, less the traditional DES one.
CRYPTED = re.compile(r"^(\*|!|\$[156y]\$[A-Za-z0-9./$=]+)$")
TAG_NODES = {
    ("interfaces", "ethernet"),
    ("protocols", "static", "route"),
    ("protocols", "static", "route6"),
    ("system", "login", "user"),
    ("system", "login", "user", "admin", "authentication", "public-keys"),
}
NEXT_HOPS = {"next-hop"}


class NoSeed(Exception):
    """The context has no configuration to install."""


def say(msg):
    print(msg, flush=True)


def read_context(text):
    """The variables of a context.sh, without running it.

    OpenNebula writes NAME='value' and turns a quote in the value into '\\''.
    The value itself is written as it is, newlines included.
    """
    values = {}
    pos = 0
    start = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)='", re.M)
    while m := start.search(text, pos):
        value, pos = [], m.end()
        while True:
            end = text.find("'", pos)
            if end < 0:
                raise NoSeed(f"context.sh is cut short in {m.group(1)}")
            value.append(text[pos:end])
            if not text.startswith("'\\''", end):
                pos = end + 1
                break
            value.append("'")
            pos = end + 4
        values[m.group(1)] = "".join(value)
    return values


def decode(value, name):
    try:
        return base64.b64decode("".join(value.split()), validate=True).decode()
    except (binascii.Error, UnicodeDecodeError) as e:
        raise ValueError(f"{name} is not base64 of a text: {e}") from None


def user_data(ctx):
    """The configuration in USER_DATA, or None when the context has none."""
    name = "USER_DATA" if ctx.get("USER_DATA", "").strip() else "USERDATA"
    text = ctx.get(name, "")
    if not text.strip():
        return None
    encoding = ctx.get("USERDATA_ENCODING", "")
    if encoding == "base64":
        try:
            text = decode(text, name)
        except ValueError as e:
            raise NoSeed(str(e)) from None
    elif encoding:
        raise NoSeed(f"unsupported USERDATA_ENCODING '{encoding}'")
    text = text.replace("\r\n", "\n").strip("\n") + "\n"
    # A platform that wraps user-data into a cloud-init archive for its ordinary
    # instances must not do it for the router: installed here, the archive
    # leaves vyos-router with a file it cannot parse and the guest with no
    # network at all.
    if not re.search(r"^[a-z][a-z0-9-]* \{[ \t]*$", text, re.M) or re.match(
        r"#cloud-config|#!|Content-Type:|MIME-Version:", text, re.I
    ):
        raise NoSeed(f"{name} is not a router configuration (got {text[:40]!r})")
    return text


def is_true(value):
    return value.strip().lower() in ("1", "true", "yes", "y")


def address(ip, prefix):
    """<ip>/<prefix>, where prefix is a length or a dotted mask."""
    return ipaddress.ip_interface(f"{ip}/{prefix}").with_prefixlen


def addresses(ctx, nic):
    """The static addresses the variables of a NIC or of an alias give."""
    found = []
    ip = ctx.get(f"{nic}_IP", "")
    if ip:
        # The zone leaves the mask out of a network that has none set.
        found.append(address(ip, ctx.get(f"{nic}_MASK") or "255.255.255.0"))
    ip6 = ctx.get(f"{nic}_IP6") or ctx.get(f"{nic}_IPV6", "")
    if ip6:
        found.append(address(ip6, ctx.get(f"{nic}_IP6_PREFIX_LENGTH") or "64"))
    ula = ctx.get(f"{nic}_IP6_ULA", "")
    if ula:
        found.append(address(ula, "64"))
    return found


def methods(ctx, nic):
    """(IPv4 method, IPv6 method); IPv6 follows IPv4 when it has none."""
    method = ctx.get(f"{nic}_METHOD", "").lower() or "static"
    method6 = ctx.get(f"{nic}_IP6_METHOD", "").lower() or method
    if method not in ("static", "dhcp", "skip"):
        raise ValueError(f"unknown {nic}_METHOD '{method}'")
    if method6 not in ("static", "dhcp", "auto", "disable", "skip"):
        raise ValueError(f"unknown {nic}_IP6_METHOD '{method6}'")
    return method, method6


def nic_addresses(ctx, index):
    nic, name = f"ETH{index}", f"eth{index}"
    base = ["interfaces", "ethernet", name]
    method, method6 = methods(ctx, nic)
    if method == method6 == "skip":
        return []
    static = addresses(ctx, nic)
    out = []
    if method == "static":
        out += [(base + ["address"], a) for a in static if ":" not in a]
    if method6 == "static":
        out += [(base + ["address"], a) for a in static if ":" in a]
    if method == "dhcp":
        out.append((base + ["address"], "dhcp"))
        out.append((["system", "name-server"], name))
    if method6 == "dhcp":
        out.append((base + ["address"], "dhcpv6"))
    if method6 in ("auto", "dhcp"):
        out.append((base + ["ipv6", "address", "autoconf"], None))
    aliases = (re.fullmatch(rf"({nic}_ALIAS\d+)_MAC", k) for k in ctx)
    for alias in sorted(m.group(1) for m in aliases if m):
        if not is_true(ctx.get(f"{alias}_EXTERNAL", "")) and not ctx.get(f"{alias}_DETACH"):
            out += [(base + ["address"], a) for a in addresses(ctx, alias)]
    return out


def nic_gateways(ctx, index):
    """[(IP version, metric, NIC, gateway)]; DHCP and autoconf bring their own."""
    nic = f"ETH{index}"
    method, method6 = methods(ctx, nic)
    metric = int(ctx.get(f"{nic}_METRIC") or 0)
    out = []
    if method == "static" and ctx.get(f"{nic}_GATEWAY"):
        out.append((4, metric, index, str(ipaddress.IPv4Address(ctx[f"{nic}_GATEWAY"]))))
    gateway6 = ctx.get(f"{nic}_IP6_GATEWAY") or ctx.get(f"{nic}_GATEWAY6")
    if method6 == "static" and gateway6:
        metric6 = int(ctx.get(f"{nic}_IP6_METRIC") or metric)
        out.append((6, metric6, index, str(ipaddress.IPv6Address(gateway6))))
    return out


def nic_mtu(ctx, index):
    mtu = ctx.get(f"ETH{index}_MTU")
    if not mtu or methods(ctx, f"ETH{index}") == ("skip", "skip"):
        return []
    return [(["interfaces", "ethernet", f"eth{index}", "mtu"], str(int(mtu)))]


def nic_routes(ctx, index):
    """ETH<n>_ROUTES is "<network> via <gateway>, ..."."""
    if methods(ctx, f"ETH{index}")[0] != "static":
        return []
    out = []
    for route in filter(None, (r.split() for r in ctx.get(f"ETH{index}_ROUTES", "").split(","))):
        if len(route) != 3 or route[1] != "via":
            raise ValueError(f"'{' '.join(route)}' is not '<network> via <gateway>'")
        out.append(route_to(route[0], route[2], index))
    return out


def route_to(network, gateway, index):
    network = ipaddress.ip_network(network, strict=False)
    gateway = ipaddress.ip_address(gateway)
    node = "route" if network.version == 4 else "route6"
    hop = ["protocols", "static", node, str(network), "next-hop", str(gateway)]
    # A link-local gateway says nothing without its interface.
    if gateway.is_link_local:
        hop += ["interface"]
        return hop, f"eth{index}"
    return hop, None


def key_settings(ctx):
    """A key opens SSH, and only to keys. A password is for the console: a
    guessable one must not be what stands between the network and a router."""
    out = []
    keys = 0
    lines = (ctx.get("SSH_PUBLIC_KEY", "") + "\n" + ctx.get("EC2_PUBLIC_KEY", "")).splitlines()
    for line in dict.fromkeys(filter(None, (raw.strip() for raw in lines))):
        if line.startswith("#"):
            continue
        m = SSH_KEY.match(line)
        if not m:
            # Among them a key with options: installed without them it would
            # allow more than its owner wrote.
            say(f"W: an SSH key of the context is not '<type> <key>'; skipped ({line[:24]!r}...)")
            continue
        keys += 1
        node = LOGIN + ["public-keys", f"context{keys}"]
        out += [(node + ["type"], m.group(1)), (node + ["key"], m.group(2))]
    if keys:
        out.append((["service", "ssh", "disable-password-authentication"], None))
    return out


def password_settings(ctx):
    password = encrypted_password(ctx)
    return [(LOGIN + ["encrypted-password"], password)] if password else []


def encrypted_password(ctx):
    """The first of the four the zone's own guests read, in their order."""
    for name in ("CRYPTED_PASSWORD_BASE64", "PASSWORD_BASE64", "CRYPTED_PASSWORD", "PASSWORD"):
        value = ctx.get(name, "")
        if not value:
            continue
        if name.endswith("_BASE64"):
            value = decode(value, name)
        value = value.strip("\r\n")
        if name.startswith("CRYPTED"):
            if not CRYPTED.match(value):
                raise ValueError(f"{name} is not a crypt(5) hash")
            return value
        # On standard input: the arguments of a process are not private.
        return subprocess.run(
            ["openssl", "passwd", "-6", "-stdin"],
            input=value + "\n", capture_output=True, text=True, check=True,
        ).stdout.strip()
    return ""


def name_settings(ctx):
    out = []
    # The characters and the split the zone's own guests use.
    name = re.sub(r"[^-a-zA-Z0-9.]", "-", ctx.get("SET_HOSTNAME", "")).strip("-.")
    host, _, domain = name.partition(".")
    if len(host) > 1:
        out.append((["system", "host-name"], host[:63]))
    elif host:
        say("W: SET_HOSTNAME is shorter than two characters; host name left as it is")
    if domain:
        out.append((["system", "domain-name"], domain))
    return out


def dns_settings(ctx):
    nics = [f"ETH{i}_" for i in nic_indexes(ctx)]
    out = []
    for name, node in (("DNS", "name-server"), ("SEARCH_DOMAIN", "domain-search")):
        values = " ".join(ctx.get(f"{nic}{name}", "") for nic in ["", *nics])
        for value in dict.fromkeys(re.split(r"[\s,]+", values.strip())):
            if value and node == "name-server":
                value = str(ipaddress.ip_address(value))
            if value:
                out.append((["system", node], value))
    return out


def nic_indexes(ctx):
    return sorted(int(m.group(1)) for m in (re.fullmatch(r"ETH(\d+)_MAC", k) for k in ctx) if m)


def settings(ctx):
    """[(path, value)] for everything the variables of the context ask for.

    A variable that makes no sense costs its own group and no more: a typo in
    the routes of a NIC must not take away the address and the SSH key that
    would let somebody fix it.
    """
    out, gateways = [], []

    def add(what, fn, *args):
        try:
            return fn(*args)
        except (ValueError, OSError, subprocess.CalledProcessError) as e:
            say(f"W: the {what} of the context not applied: {e}")
            return []

    for index in nic_indexes(ctx):
        out += add(f"addresses of ETH{index}", nic_addresses, ctx, index)
        out += add(f"MTU of ETH{index}", nic_mtu, ctx, index)
        out += add(f"routes of ETH{index}", nic_routes, ctx, index)
        gateways += add(f"gateway of ETH{index}", nic_gateways, ctx, index)
    # One default route for each family. Two uplinks at once would balance
    # traffic between them, which nobody asks for by filling in a gateway.
    for version, everything in ((4, "0.0.0.0/0"), (6, "::/0")):
        candidates = sorted(g for g in gateways if g[0] == version)
        if candidates:
            _, _, index, gateway = candidates[0]
            out.append(route_to(everything, gateway, index))
            for other in candidates[1:]:
                say(f"I: default route by eth{index}; the gateway of eth{other[2]} is not used")
    out += add("DNS", dns_settings, ctx)
    out += add("host name", name_settings, ctx)
    out += add("SSH keys", key_settings, ctx)
    out += add("password", password_settings, ctx)
    return out


def usable(wanted):
    """Whether somebody can reach or log in to a router with these settings."""
    return any("address" in path or path[:3] == LOGIN[:3] for path, _ in wanted)


def set_path(config, path, value):
    if value is None:
        config.set(path)
    else:
        multi = path[-1] in ("address", "name-server", "domain-search")
        config.set(path, value=value, replace=not multi)
    # The names under a tag node are data, and to_string writes them as such
    # only once the node is marked.
    for i in range(1, len(path)):
        head = tuple(path[:i])
        if head in TAG_NODES or path[i - 1] in NEXT_HOPS:
            config.set_tag(path[:i])


def template(path):
    """The node of the image's command tree a path is an instance of."""
    node = TEMPLATES
    for i, name in enumerate(path):
        parent = tuple(path[:i])
        node = node / ("node.tag" if parent in TAG_NODES or path[i - 1 : i] == ["next-hop"] else name)
    return node


def from_variables(ctx):
    from vyos.configtree import ConfigTree

    wanted = settings(ctx)
    if not usable(wanted):
        raise NoSeed("the context has neither USER_DATA nor variables a router can use")
    config = ConfigTree(DEFAULT_CONFIG.read_text())
    for path, value in wanted:
        set_path(config, path, value)
    say("I: no USER_DATA; configuration made from the variables of the context")
    return config.to_string()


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


def complete(path):
    from vyos.configtree import ConfigTree

    config = ConfigTree(Path(path).read_text())
    try:
        console_kernel(config)
    except Exception as e:
        say(f"W: the console device was left as seeded: {e}")
    text = config.to_string()

    # Without a footer the file is taken for version 0 and migrated from
    # scratch on every boot. Current syntax is assumed; whoever writes an older
    # one says so with a footer of their own, which is kept and migrated from.
    if not HAS_FOOTER.search(text):
        try:
            text = text.rstrip("\n") + "\n" + FOOTER.read_text()
        except OSError as e:
            say(f"W: no version footer added: {e}")
    Path(path).write_text(text)


def read_macs(ctx):
    return {i: ctx[f"ETH{i}_MAC"].lower() for i in nic_indexes(ctx)}


def assign(store, devices, macs):
    """Name the NICs of the context in the map; what was bound, for the log.

    The seed runs until one is installed and never after, so a name already in
    the map is not somebody's choice: a boot that found no context gave it by
    position. It yields to the context, and a NIC the context does not have
    loses a name taken from it and is named again by the router.
    """
    by_mac = {device["mac"]: device["key"] for device in devices}
    wanted = {}
    for index in sorted(macs):
        name, mac = f"eth{index}", macs[index]
        if not MAC.match(mac):
            say(f'W: context MAC "{mac}" for {name} is not a MAC address; {name} not bound')
        elif not by_mac.get(mac):
            say(f"W: no NIC with the MAC {mac} of {name} in this VM; {name} not bound")
        elif by_mac[mac] in wanted.values():
            say(f"W: the MAC {mac} of {name} is given to another NIC as well; {name} not bound")
        else:
            wanted[name] = by_mac[mac]

    entries = store["interfaces"]
    changed = {n: k for n, k in wanted.items() if entries.get(n) != k}
    if not changed:
        return []
    keys = set(wanted.values())
    for name in [n for n, k in entries.items() if n in wanted or k in keys]:
        del entries[name]
        # The MAC last seen under the name; kept, it would be reported as a
        # card replaced in its slot.
        store.get("hardware", {}).pop(name, None)
    entries.update(wanted)
    return [f"{name}={macs[int(name[3:])]}" for name in wanted]


def bind_nics(macs):
    """Give each NIC the name the context gives its MAC: ETH<n>_MAC is eth<n>.

    A configuration is written against eth0, eth1 and so on in the order of the
    NICs in the VM template, and OpenNebula numbers ETH<n>_MAC the same way.
    Left alone, the router names new NICs by their PCI position, which is the
    hypervisor's choice and not the template's.

    The names are kept in the interface map, by the slot a NIC sits in. This
    fills the map the way the migration of the old `hw-id` node does
    (interfaces 34-to-35), before vyos-router resolves the names.
    """
    from vyos.ifconfig.ifname_store import discover_devices
    from vyos.ifconfig.ifname_store import load_store
    from vyos.ifconfig.ifname_store import save_store

    store = load_store()
    bound = assign(store, discover_devices(), macs)
    if not bound:
        return
    if save_store(store):
        say("bound " + " ".join(bound))
    else:
        say("W: the interface map could not be saved; NICs are named by position")


CHECK_CONFIG = """\
system {
    console {
        device ttyS0 {
            speed "115200"
        }
    }
    host-name "seed-check"
}
"""

# Every variable that ends in a setting of its own.
CHECK_CONTEXT = {
    "ETH0_MAC": "02:00:00:00:00:01",
    "ETH0_IP": "192.0.2.10",
    "ETH0_MASK": "255.255.255.0",
    "ETH0_GATEWAY": "192.0.2.1",
    "ETH0_IP6": "2001:db8::10",
    "ETH0_IP6_GATEWAY": "fe80::1",
    "ETH0_DNS": "192.0.2.53",
    "ETH0_SEARCH_DOMAIN": "example.org",
    "ETH0_MTU": "1450",
    "ETH0_ROUTES": "198.51.100.0/24 via 192.0.2.2",
    "ETH1_MAC": "02:00:00:00:00:02",
    "ETH1_METHOD": "dhcp",
    "ETH1_IP6_METHOD": "auto",
    "SET_HOSTNAME": "seed-check.example.org",
    "SSH_PUBLIC_KEY": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA check",
    "PASSWORD": "check",
}


def check():
    """Run every step against the image this file is installed in.

    A step that fails at boot is only a warning on a console nobody may be
    reading, so what the steps need from vyos-1x is proven while the image is
    built, where a failure stops the build.
    """
    import tempfile

    from vyos.configtree import ConfigTree

    for source in (CHECK_CONFIG, from_variables(CHECK_CONTEXT)):
        with tempfile.NamedTemporaryFile("w", suffix=".boot", delete=False) as f:
            f.write(source)
        complete(f.name)
        text = Path(f.name).read_text()
        Path(f.name).unlink()

        config = ConfigTree(text)
        if not config.exists(["system", "console", "device", "ttyS0", "kernel"]):
            sys.exit("E: the seed did not set `kernel` on the console device")
        if not HAS_FOOTER.search(text):
            sys.exit("E: the seed left the configuration without a version footer")

    wanted = settings(CHECK_CONTEXT)
    if not any(path == LOGIN + ["encrypted-password"] for path, _ in wanted):
        sys.exit("E: the seed made no hash of a password")
    for path, value in wanted:
        if not config.exists(path):
            sys.exit(f"E: the seed lost `{' '.join(path)}` of the context")
        # A password gets a new salt each time.
        if value is not None and path[-1] != "encrypted-password" and value not in config.return_values(path):
            sys.exit(f"E: the seed did not set `{' '.join(path)}` to {value}")
        if not template(path).exists():
            sys.exit(f"E: this image has no node `{' '.join(path)}`, which the seed sets")

    # bind_nics writes the interface map, which a build must not do; what it
    # calls has to be there all the same.
    bind_nics({})
    print("I: the context seed works against this image")


def main():
    if sys.argv[1:] == ["--check"]:
        check()
        return
    if len(sys.argv) != 3:
        sys.exit("usage: barerouter-seed-context.py <context.sh> <config.boot> | --check")
    source, path = sys.argv[1:3]
    try:
        ctx = read_context(Path(source).read_text(errors="replace"))
        text = user_data(ctx)
        if text is None:
            text = from_variables(ctx)
    except NoSeed as e:
        sys.exit(f"E: {e}; config not seeded")
    Path(path).write_text(text)
    try:
        complete(path)
    except Exception as e:
        say(f"W: could not complete the configuration; installing it as it is: {e}")
        Path(path).write_text(text)
    try:
        bind_nics(read_macs(ctx))
    except Exception as e:
        say(f"W: NICs not bound to the MACs of the context: {e}")


if __name__ == "__main__":
    main()
