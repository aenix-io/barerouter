# OpenNebula disk

Each release carries a disk for an OpenNebula VM next to the KubeVirt one: the same ISO installed onto a disk and turned into the same appliance, with the configuration taken from the context disk OpenNebula attaches.

- `barerouter-<version>-opennebula-amd64.qcow2`, its `.sha256`, and its own `.sources.md`, which is the ISO's plus what the disk adds.

There is no container image of it: a zone downloads an image over HTTP, so the release asset is what a zone is pointed at. Only amd64 is built.

The disk is built by `hack/build-disk.sh` with `PLATFORM=opennebula` from the ISO and the vyos-build tree of the same run: `build-vyos-image --reuse-iso` with `opennebula/flavor.toml` makes a 10 GB raw disk with the serial console on `ttyS0` at 115200, and `appliance/inject-appliance.sh` adds the appliance to it. `hack/test-opennebula-disk.sh` boots the result under QEMU with a context disk and checks what this page promises, with a `USER_DATA` in base64, with one as text, and without one; `build.yml` and `release.yml` run it on every disk they build.

## What the VM needs

One CPU and 768 MB of memory at least. With 512 MB or 640 MB the router never comes up: the configuration daemons vyos-1x starts before it loads a configuration do not fit, the kernel is built without swap, so nothing can be added for them to fall back on, and the VM stays running with no address on any NIC. The boot test runs the disk at this minimum, so a vyos-1x that grows past it fails the build. The boot disk can be on virtio, virtio-scsi, an LSI SCSI controller or SATA, and the NICs can be virtio or an emulated model such as rtl8139.

## What the appliance adds

These are the interface a consumer builds on, so a change to any of them is a breaking change of the disk.

- **Configuration seed.** `barerouter-seed.service` runs before `vyos-router.service`, reads `context.sh` from the disk labelled `CONTEXT` and installs the configuration `vyos-router` loads. The file is parsed and never sourced. The configuration comes from one of two places:
  - `USER_DATA` (or `USERDATA`), when there is one, is the whole configuration: a complete `config.boot`, in base64 with `USERDATA_ENCODING='base64'` or as text with no encoding set. The variables below are then not read, so a router whose configuration a controller wrote never gets a login or an address the controller did not ask for. Something else in `USER_DATA`, a cloud-init document among it, is refused, and the variables are not used in its place.
  - Without `USER_DATA`, the image's default configuration with [the variables of the context](#without-user_data) applied to it.

  The seed never fails the boot: without a usable context the router comes up on the baked default configuration, and the next boot tries again.
- **Seeded once.** The context is installed on the first boot only, and the seed leaves `.barerouter-seeded` next to `config.boot` to remember it. From then on the saved configuration is the state, whoever keeps it: a controller over the API or a person on the command line. Nothing outside the VM is assumed to hold a copy, which is why the disk differs here from the KubeVirt one, whose engine applies everything again after a boot. Two things follow. A commit that was not saved (`/config-file` with `save`) is lost at a reboot, as on any router of this kind. And a changed context, a NIC attached later included, is not read again; a router is given a new seed by recreating its VM.
- **What the seed adds to the configuration.** Two things a controller cannot know when it renders the configuration, each left alone when the configuration already has it:
  - The version footer of the image, when there is none, so that the configuration is not migrated from scratch on every boot. A configuration without a footer is therefore taken to be in the syntax of this image. One written for an older image has to carry the footer it was written with, and vyos-1x then migrates it; a controller should always send its own.
  - `kernel` on `system console device ttyS0`, without which the kernel console leaves the serial port at the next boot.
- **NIC names by MAC.** With `NETWORK='YES'` OpenNebula puts the MAC of each NIC into the context as `ETH<n>_MAC`, counting the NICs in the order of the VM template. The seed binds `eth<n>` to the NIC with that MAC, whatever its position on the PCI bus, so a configuration written against `eth0`, `eth1` and so on in template order lands on the right NICs. A name that an earlier boot without a usable context gave by position yields to the context. The binding is kept in the router's interface map, `interface-mapping.json` next to `config.boot`, by the slot the NIC sits in. A NIC whose MAC is not in the context is named by its position, as the router does on its own.
- **API certificate.** A seed carries no key or certificate of the router. When `service https` names no certificate, the API presents the default one of the `ssl-cert` package, and its key is not in the image: live-config generates it on the first boot of each VM and keeps it on the disk, so it survives a reboot and changes only with the disk. That is upstream's behaviour, and the appliance only holds it in place: `appliance/inject-appliance.sh` fails the build when a key, a certificate or live-config's state file for them is found in the image, since a key that got there would be every router's key. A controller is therefore not handed the certificate; it remembers the key it sees on its first connection. A configuration that names its own certificate under `pki` uses that one instead.
- **A first boot that is cut short.** A VM reset in its first minute used to come back with the files that boot had just written at zero length, the API key among them, next to live-config's record that the key exists, and the API never came up again. The root filesystem therefore journals data as well as metadata, the seed generates the key again when it finds it missing or empty, and it takes a mark without a configuration next to it for a seed that did not finish. The boot test resets the VM as the seed starts and expects the next boot to come up.
- **Client certificates.** `service https certificates verify-client required` with `ca-certificate` makes the API refuse a request without a certificate that CA signed: nginx answers it with HTTP 400 before the API sees it. A request with such a certificate needs no API key, so the public certificate of the controller's CA is the only key material a seed has to carry. This too is the image's own feature, listed because a controller is built on it.
- **Root partition.** `barerouter-grow-root.service` grows the root partition into the boot disk on every boot, so a disk made larger at any time is used after the next reboot, or at once with `force root-partition-auto-resize`. It runs the script of vyos-1x's own `root-partition-auto-resize.service`, which is not used because loading a configuration without `system option root-partition-auto-resize` disables it.
- **Configuration report**, **guest agent** and **locked bootloader**, as on the KubeVirt disk ([`kubevirt.md`](./kubevirt.md)). There is no diagnostics disk.
- **Default configuration.** `opennebula/overlay/config.boot.default`: the image's own default with the kernel console on `ttyS0` and the `admin` login locked, and no address on any NIC, since a zone has no DHCP to ask. It is what the router runs when no context is usable, and it is reachable only on the serial console.

## Without USER_DATA

The variables a zone sets for any guest are enough for a router with addresses and an SSH login, to be configured from there. A template needs `NETWORK = "YES"` and `SSH_PUBLIC_KEY = "$USER[SSH_PUBLIC_KEY]"` in its `CONTEXT`, and the login is `admin`.

| Variable | Setting |
|---|---|
| `ETH<n>_IP`, `ETH<n>_MASK` | Address of `eth<n>`; a missing mask is `255.255.255.0` |
| `ETH<n>_IP6`, `ETH<n>_IP6_PREFIX_LENGTH`, `ETH<n>_IP6_ULA` | IPv6 addresses; a missing prefix length is 64 |
| `ETH<n>_ALIAS<m>_*` | Further addresses of `eth<n>`, unless the alias is external or detached |
| `ETH<n>_METHOD`, `ETH<n>_IP6_METHOD` | `static`, `dhcp` or `skip`, and for IPv6 also `auto` and `disable` |
| `ETH<n>_GATEWAY`, `ETH<n>_IP6_GATEWAY` | Default route. With several, the lowest `ETH<n>_METRIC` wins, then the first NIC; the others are not used |
| `ETH<n>_ROUTES` | Static routes, `<network> via <gateway>` separated by commas |
| `ETH<n>_MTU` | MTU |
| `DNS`, `ETH<n>_DNS`, `SEARCH_DOMAIN`, `ETH<n>_SEARCH_DOMAIN` | Name servers and search domains |
| `SET_HOSTNAME` | Host name, and the domain after its first dot |
| `SSH_PUBLIC_KEY`, `EC2_PUBLIC_KEY` | Keys of `admin`, one on each line. SSH runs only when there is a key and takes nothing but keys. A key with options in front of it is skipped |
| `PASSWORD`, `CRYPTED_PASSWORD`, and both with `_BASE64` | Password of `admin`, for the console only |

A value that makes no sense is reported on the console and left out, and the rest is applied. Everything else a contextualized guest may read is ignored, `START_SCRIPT` and `USERNAME` among it. No firewall and no NAT is set up.

## What a controller sends

Base64, always: OpenNebula substitutes `$` in the `CONTEXT` of a template and needs its quotes escaped, and a configuration has both. A `USER_DATA` that relies on all of the above needs no MAC, no API key and no key of the router. This one leaves out the version footer too, and so has to be in the syntax of the image:

```
interfaces {
    ethernet eth0 {
        address "203.0.113.10/24"
    }
    ethernet eth1 {
        address "10.0.0.1/24"
    }
}
pki {
    ca controller {
        certificate "<base64 of the DER of the controller's CA certificate>"
    }
}
service {
    https {
        api {
            rest {
            }
        }
        certificates {
            ca-certificate "controller"
            verify-client "required"
        }
    }
}
system {
    console {
        device ttyS0 {
            speed "115200"
        }
    }
    host-name "router-1"
}
```

The `host-name` has to be two characters or more, for the reason [`kubevirt.md`](./kubevirt.md) gives.

## Moving the pin

`opennebula/overlay/config.boot.default` follows the syntax of the vyos-1x the pin installs, as the KubeVirt one does, and is replaced the same way when the pin moves.

What the seed adds to a configuration, and the NIC binding, go through vyos-1x's own modules: `vyos.configtree`, `vyos.component_version` and `vyos.ifconfig.ifname_store`. `appliance/inject-appliance.sh` runs the seed's `--check` inside the image it has just built, so a module that moved fails the build, and the boot test fails when the modules are there and behave differently. The interface map replaced the `hw-id` node of an interface in vyos-1x in October 2026; a pin older than that has no map to bind names in.
