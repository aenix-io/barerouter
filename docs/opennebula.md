# OpenNebula disk

Each release carries a disk for an OpenNebula VM next to the KubeVirt one: the same ISO installed onto a disk and turned into the same appliance, with the configuration taken from the context disk OpenNebula attaches.

- `barerouter-<version>-opennebula-amd64.qcow2`, its `.sha256`, and its own `.sources.md`, which is the ISO's plus what the disk adds.

There is no container image of it: a zone downloads an image over HTTP, so the release asset is what a zone is pointed at. Only amd64 is built.

The disk is built by `hack/build-disk.sh` with `PLATFORM=opennebula` from the ISO and the vyos-build tree of the same run: `build-vyos-image --reuse-iso` with `opennebula/flavor.toml` makes a 10 GB raw disk with the serial console on `ttyS0` at 115200, and `appliance/inject-appliance.sh` adds the appliance to it. `hack/test-opennebula-disk.sh` boots the result under QEMU with a context disk and checks everything this page promises a controller; `build.yml` and `release.yml` run it on every disk they build.

## What the VM needs

One CPU and 768 MB of memory at least. With 512 MB or 640 MB the router never comes up: the configuration daemons vyos-1x starts before it loads a configuration do not fit, the kernel is built without swap, so nothing can be added for them to fall back on, and the VM stays running with no address on any NIC. The boot test runs the disk at this minimum, so a vyos-1x that grows past it fails the build. The boot disk can be on virtio, virtio-scsi, an LSI SCSI controller or SATA, and the NICs can be virtio or an emulated model such as rtl8139.

## What the appliance adds

These are the interface a consumer builds on, so a change to any of them is a breaking change of the disk.

- **Configuration seed.** `barerouter-seed.service` runs before `vyos-router.service`. It reads `context.sh` from the disk labelled `CONTEXT` and installs `USER_DATA` as the configuration `vyos-router` loads, so `USER_DATA` has to be a complete `config.boot`, on one line: base64 with `USERDATA_ENCODING='base64'`, which is what a controller should send, or plain with no encoding set. A cloud-init MIME archive is refused. `context.sh` is read for these values and the MACs below and is never sourced. The seed never fails the boot: without a usable context the router comes up on the baked default configuration.
- **Seeded once.** The context is installed on the first boot only, and the seed leaves `.barerouter-seeded` next to `config.boot` to remember it. From then on the saved configuration is the state: a controller configures the router over the API and saves it, and a reboot keeps it. This is where the disk differs from the KubeVirt one, which installs its seed on every boot. Two things follow. A commit that was not saved (`/config-file` with `save`) is lost at a reboot, as on any router of this kind. And a changed `USER_DATA` is not read again; a router is given a new seed by recreating its VM.
- **What the seed adds to the configuration.** Two things a controller cannot know when it renders the configuration, each left alone when the configuration already has it:
  - The version footer of the image, when there is none, so that the configuration is not migrated from scratch on every boot.
  - `kernel` on `system console device ttyS0`, without which the kernel console leaves the serial port at the next boot.
- **NIC names by MAC.** With `NETWORK='YES'` OpenNebula puts the MAC of each NIC into the context as `ETH<n>_MAC`, counting the NICs in the order of the VM template. The seed binds `eth<n>` to the NIC with that MAC, whatever its position on the PCI bus, so a configuration written against `eth0`, `eth1` and so on in template order lands on the right NICs. The binding is kept in the router's interface map, `interface-mapping.json` next to `config.boot`, by the slot the NIC sits in. A NIC whose MAC is not in the context is named by its position, as the router does on its own.
- **API certificate.** A seed carries no key or certificate of the router. When `service https` names no certificate, the API presents the default one of the `ssl-cert` package, and its key is not in the image: live-config generates it on the first boot of each VM and keeps it on the disk, so it survives a reboot and changes only with the disk. That is upstream's behaviour, and the appliance only holds it in place: `appliance/inject-appliance.sh` fails the build when a key, a certificate or live-config's state file for them is found in the image, since a key that got there would be every router's key. A controller is therefore not handed the certificate; it remembers the key it sees on its first connection. A configuration that names its own certificate under `pki` uses that one instead.
- **A first boot that is cut short.** A VM reset in its first minute used to come back with the files that boot had just written at zero length, the API key among them, next to live-config's record that the key exists, and the API never came up again. The root filesystem therefore journals data as well as metadata, the seed generates the key again when it finds it missing or empty, and it takes a mark without a configuration next to it for a seed that did not finish. The boot test resets the VM as the seed starts and expects the next boot to come up.
- **Client certificates.** `service https certificates verify-client required` with `ca-certificate` makes the API refuse a request without a certificate that CA signed: nginx answers it with HTTP 400 before the API sees it. A request with such a certificate needs no API key, so the public certificate of the controller's CA is the only key material a seed has to carry. This too is the image's own feature, listed because a controller is built on it.
- **Root partition.** `root-partition-auto-resize.service` is enabled, so the root partition grows into a boot volume larger than the image.
- **Configuration report**, **guest agent** and **locked bootloader**, as on the KubeVirt disk ([`kubevirt.md`](./kubevirt.md)). There is no diagnostics disk.
- **Default configuration.** `opennebula/overlay/config.boot.default`: the image's own default with the kernel console on `ttyS0` and the `admin` login locked, and no address on any NIC, since a zone has no DHCP to ask. It is what the router runs when no context is usable, and it is reachable only on the serial console.

## What a controller sends

A `USER_DATA` that relies on all of the above needs no MAC, no footer, no API key and no key of the router:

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
