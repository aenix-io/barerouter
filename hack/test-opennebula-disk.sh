#!/usr/bin/env bash
# Boot the OpenNebula disk under QEMU with a context disk, the way a zone does,
# and check what docs/opennebula.md promises. There are three scenarios.
#
# controller: USER_DATA in base64, as a controller sends it.
# - the configuration in USER_DATA is the one the router runs;
# - each NIC has the name the context gives its MAC, although the NICs sit on
#   the PCI bus in the opposite order;
# - with verify-client required the HTTPS API answers a client certificate the
#   CA in the seed signed, with no API key, and refuses a request without one;
# - a change made over the API and saved survives a reboot: the seed is
#   installed once;
# - the certificate the API presents is the same after the reboot, since a
#   controller that is not handed it trusts the key it saw first;
# - the root partition follows a disk that grew after the first boot.
# The VM is reset once in the middle of its first boot, as a zone does to a VM
# it restarts or migrates at the wrong moment. What that boot left half
# written, the key of the API among it, must not keep the next one from coming
# up.
#
# plain: USER_DATA as text, on a VM that first booted without a context. That
# boot named the NICs by position, and the names must yield to the context.
#
# variables: no USER_DATA, only what a zone sets for any guest. The router has
# the address and lets the SSH key in, and nothing but the key.
#
# With a USER_DATA everything is read over the API, as a controller would: the
# login is locked and the bootloader is too. The console is kept in a log for when a check
# fails.
#
# The VM is the smallest the image runs on (docs/opennebula.md): one CPU and
# 768 MB, or MEM. DISK_BUS is
# how the boot disk is attached: virtio, or what a zone uses for a disk named
# sda, which is scsi (virtio-scsi), lsi (the LSI controller libvirt falls back
# to) or sata. NIC_MODEL is the model of the NICs; a zone that names none gets
# libvirt's default, rtl8139.
#
# Usage: test-opennebula-disk.sh <qcow2> [controller|plain|variables]
# Without a scenario all three run, at the same time.
# KEEP=1 leaves the work directory, with the console log, in place.
set -euo pipefail

DISK="${1:?usage: test-opennebula-disk.sh <qcow2> [controller|plain|variables]}"
SCENARIO="${2:-all}"
DISK="$(cd "$(dirname "$DISK")" && pwd)/$(basename "$DISK")"
PORT="${PORT:-8443}"
if [ "$SCENARIO" = all ]; then
  pids=()
  for one in controller plain variables; do
    PORT=$((PORT + 2 * ${#pids[@]})) "$0" "$DISK" "$one" > >(sed "s/^/${one}: /") 2>&1 &
    pids+=($!)
  done
  status=0
  for pid in "${pids[@]}"; do wait "$pid" || status=1; done
  exit "$status"
fi
case "$SCENARIO" in
  controller|plain|variables) ;;
  *) echo "E: the scenario is controller, plain or variables" >&2; exit 1 ;;
esac
SSH_PORT=$((PORT + 1))
DISK_BUS="${DISK_BUS:-scsi}"
NIC_MODEL="${NIC_MODEL:-virtio-net-pci}"
MEM="${MEM:-768}"
HOST="one-router"
# ETH0 is the uplink the API is reached on; it is given the higher PCI address.
MAC0=02:00:0a:00:02:0f
MAC1=02:00:c0:00:02:01

for tool in qemu-system-x86_64 qemu-img openssl curl python3 ssh ssh-keygen; do
  command -v "$tool" >/dev/null || { echo "E: ${tool} is needed" >&2; exit 1; }
done
MKISO=""
for tool in xorriso genisoimage mkisofs; do
  if command -v "$tool" >/dev/null; then MKISO="$tool"; break; fi
done
[ -n "$MKISO" ] || { echo "E: one of xorriso, genisoimage or mkisofs is needed" >&2; exit 1; }

WORK="$(mktemp -d)"
QEMU_PID=""
CONSOLE="${WORK}/console.log"
cleanup() {
  if [ -n "$QEMU_PID" ]; then kill "$QEMU_PID" 2>/dev/null || true; fi
  if [ -n "${KEEP:-}" ]; then echo "I: work directory kept at ${WORK}"; else rm -rf "$WORK"; fi
}
trap cleanup EXIT

fail() {
  echo "FAIL: $*" >&2
  echo "--- last lines of the console ---" >&2
  tail -n 60 "$CONSOLE" >&2 || true
  exit 1
}
ok() { echo "ok: $*"; }

# The controller's CA and a client certificate it signed. The router is given
# the CA certificate only.
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 2 \
  -subj "/CN=seed-test-ca" -addext "basicConstraints=critical,CA:TRUE" \
  -keyout "${WORK}/ca.key" -out "${WORK}/ca.crt" 2>/dev/null
openssl req -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
  -subj "/CN=seed-test-controller" -keyout "${WORK}/client.key" -out "${WORK}/client.csr" 2>/dev/null
openssl x509 -req -in "${WORK}/client.csr" -CA "${WORK}/ca.crt" -CAkey "${WORK}/ca.key" \
  -CAcreateserial -days 2 -out "${WORK}/client.crt" 2>/dev/null
CA_DER="$(openssl x509 -in "${WORK}/ca.crt" -outform DER | base64 | tr -d '\n')"

# A configuration as a controller renders it: no MACs, no key or certificate of
# the router, no API key, no version footer, and a console device without
# `kernel`.
cat > "${WORK}/config.boot" <<EOF
interfaces {
    ethernet eth0 {
        address "10.0.2.15/24"
    }
    ethernet eth1 {
        address "192.0.2.1/24"
        description "the zone's own network"
    }
    loopback lo {
    }
}
pki {
    ca controller {
        certificate "${CA_DER}"
    }
}
protocols {
    static {
        route 0.0.0.0/0 {
            next-hop 10.0.2.2 {
            }
        }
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
        listen-address "0.0.0.0"
    }
}
system {
    console {
        device ttyS0 {
            speed "115200"
        }
    }
    host-name "${HOST}"
    login {
        user admin {
            authentication {
                encrypted-password "*"
            }
        }
    }
}
EOF

ssh-keygen -q -t ed25519 -N "" -C "seed test" -f "${WORK}/id"

mkdir "${WORK}/ctx"
{
  echo "# Context variables generated by OpenNebula"
  echo "DISK_ID='1'"
  echo "ETH0_DNS='10.0.2.3'"
  echo "ETH0_EXTERNAL=''"
  echo "ETH0_GATEWAY='10.0.2.2'"
  echo "ETH0_IP='10.0.2.15'"
  echo "ETH0_IP6=''"
  echo "ETH0_MAC='${MAC0}'"
  echo "ETH0_MASK='255.255.255.0'"
  echo "ETH0_METHOD=''"
  echo "ETH0_MTU=''"
  echo "ETH0_VLAN_ID=''"
  echo "ETH1_IP='192.0.2.1'"
  echo "ETH1_MAC='${MAC1}'"
  echo "ETH1_MTU=''"
  echo "NETWORK='YES'"
  echo "TARGET='hda'"
  case "$SCENARIO" in
    controller)
      echo "USERDATA_ENCODING='base64'"
      echo "USER_DATA='$(base64 < "${WORK}/config.boot" | tr -d '\n')'"
      ;;
    # A quote in a value is written the way OpenNebula writes it.
    plain) echo "USER_DATA='$(sed "s/'/'\\\\''/g" "${WORK}/config.boot")'" ;;
    variables)
      echo "SET_HOSTNAME='${HOST}'"
      echo "SSH_PUBLIC_KEY='$(cat "${WORK}/id.pub")'"
      echo "PASSWORD='seed-test'"
      ;;
  esac
} > "${WORK}/ctx/context.sh"
case "$MKISO" in
  xorriso) xorriso -as mkisofs -quiet -o "${WORK}/context.iso" -V CONTEXT -J -R "${WORK}/ctx" ;;
  *) "$MKISO" -quiet -o "${WORK}/context.iso" -V CONTEXT -J -R "${WORK}/ctx" ;;
esac

# The published disk is not written to.
qemu-img create -q -f qcow2 -b "$DISK" -F qcow2 "${WORK}/boot.qcow2"

if [ -w /dev/kvm ]; then
  ACCEL=(-accel kvm -cpu host)
  BOOT_TIMEOUT="${BOOT_TIMEOUT:-600}"
else
  echo "I: no KVM here; the boot is emulated and takes several times longer"
  ACCEL=(-accel tcg -cpu max)
  BOOT_TIMEOUT="${BOOT_TIMEOUT:-2400}"
fi

case "$DISK_BUS" in
  virtio) BOOT=(-drive "file=${WORK}/boot.qcow2,format=qcow2,if=virtio,id=boot") ;;
  scsi)   BOOT=(-device "virtio-scsi-pci,id=scsi0" -drive "file=${WORK}/boot.qcow2,format=qcow2,if=none,id=boot" -device "scsi-hd,drive=boot,bus=scsi0.0") ;;
  lsi)    BOOT=(-device "lsi53c895a,id=scsi0" -drive "file=${WORK}/boot.qcow2,format=qcow2,if=none,id=boot" -device "scsi-hd,drive=boot,bus=scsi0.0") ;;
  sata)   BOOT=(-device "ahci,id=ahci0" -drive "file=${WORK}/boot.qcow2,format=qcow2,if=none,id=boot" -device "ide-hd,drive=boot,bus=ahci0.0") ;;
  *) echo "E: DISK_BUS is virtio, scsi, lsi or sata" >&2; exit 1 ;;
esac

# start_vm [context]: with the context disk or without one.
start_vm() {
  local cdrom=()
  if [ "${1:-}" = context ]; then
    cdrom=(-drive "file=${WORK}/context.iso,format=raw,media=cdrom,readonly=on")
  fi
  rm -f "${WORK}/monitor"
  qemu-system-x86_64 "${ACCEL[@]}" -m "$MEM" -smp 1 \
    "${BOOT[@]}" ${cdrom[@]+"${cdrom[@]}"} \
    -netdev "user,id=wan,hostfwd=tcp:127.0.0.1:${PORT}-:443,hostfwd=tcp:127.0.0.1:${SSH_PORT}-:22" \
    -device "${NIC_MODEL},netdev=wan,mac=${MAC0},addr=0x9" \
    -netdev "user,id=lan,net=192.0.2.0/24,restrict=on" \
    -device "${NIC_MODEL},netdev=lan,mac=${MAC1},addr=0x8" \
    -display none -monitor "unix:${WORK}/monitor,server,nowait" -serial "file:${CONSOLE}" &
  QEMU_PID=$!
}
monitor() {
  python3 -c '
import socket, sys
s = socket.socket(socket.AF_UNIX)
s.connect(sys.argv[1])
s.recv(4096)
s.sendall(sys.argv[2].encode() + b"\n")
s.recv(4096)' "${WORK}/monitor" "$1"
}
# wait_console <pattern> <what did not happen>
wait_console() {
  local deadline=$((SECONDS + BOOT_TIMEOUT))
  until grep -a -q "$1" "$CONSOLE" 2>/dev/null; do
    kill -0 "$QEMU_PID" 2>/dev/null || fail "QEMU exited: $2"
    [ "$SECONDS" -lt "$deadline" ] || fail "$2 within ${BOOT_TIMEOUT}s"
    sleep 0.2
  done
}

if [ "$SCENARIO" = plain ]; then
  echo "I: first boot, without a context"
  start_vm
  wait_console "login:" "the router did not boot without a context"
  monitor system_powerdown || fail "could not shut the VM down"
  deadline=$((SECONDS + BOOT_TIMEOUT))
  while kill -0 "$QEMU_PID" 2>/dev/null; do
    [ "$SECONDS" -lt "$deadline" ] || fail "the VM did not shut down"
    sleep 1
  done
  wait "$QEMU_PID" || fail "QEMU failed on the first boot"
  CONSOLE="${WORK}/console2.log"
fi
start_vm context

if [ "$SCENARIO" = controller ]; then
  # The reset lands where the seed starts: live-config has just written the key
  # of the API and nothing has flushed it yet.
  echo "I: waiting to reset the VM in the middle of its first boot"
  wait_console "Starting.*Seed the router" "the seed did not start"
  monitor system_reset || fail "could not reset the VM"
fi

if [ "$SCENARIO" = variables ]; then
  echo "I: waiting for SSH"
  on_router() {
    ssh -i "${WORK}/id" -p "$SSH_PORT" -o IdentitiesOnly=yes -o IdentityAgent=none -o BatchMode=yes \
      -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -o ConnectTimeout=10 \
      "$@" admin@127.0.0.1 "$COMMAND" </dev/null
  }
  deadline=$((SECONDS + BOOT_TIMEOUT))
  until COMMAND=true on_router 2>/dev/null; do
    kill -0 "$QEMU_PID" 2>/dev/null || fail "QEMU exited before SSH answered"
    [ "$SECONDS" -lt "$deadline" ] || fail "SSH did not let the key of the context in within ${BOOT_TIMEOUT}s"
    sleep 5
  done
  ok "the SSH key of the context is let in, on the address of the context"
  got="$(COMMAND=hostname on_router)"
  [ "$got" = "$HOST" ] || fail "the host name is ${got}, the context says ${HOST}"
  got="$(COMMAND='ip -o addr show dev eth0; ip -o link show dev eth0; ip -o addr show dev eth1; ip route show default' on_router)"
  for want in "10.0.2.15/24" "$MAC0" "192.0.2.1/24" "via 10.0.2.2"; do
    grep -qF "$want" <<<"$got" || fail "${want} of the context is not on the router: ${got}"
  done
  ok "the host name, the addresses and the default route are the context's"
  # The refusal names what the server would accept.
  got="$(COMMAND=true on_router -o PubkeyAuthentication=no 2>&1 || true)"
  case "$got" in
    *"Permission denied (publickey)"*) ;;
    *) fail "SSH offers more than keys, or did not refuse: ${got}" ;;
  esac
  ok "SSH takes nothing but a key"
  echo "I: the OpenNebula disk passed"
  exit 0
fi

# api <endpoint> <data> [timeout], as the controller: a client certificate and
# no key. A commit on the smallest VM takes minutes, not seconds.
api() {
  curl -sk --max-time "${3:-60}" --cert "${WORK}/client.crt" --key "${WORK}/client.key" \
    --data-urlencode "data=$2" "https://127.0.0.1:${PORT}/$1"
}
# value <json of an API answer>: its data, or nothing when it did not succeed.
value() {
  python3 -c '
import json, sys
try:
    doc = json.load(sys.stdin)
except ValueError:
    sys.exit(1)
if not doc.get("success"):
    sys.exit(1)
data = doc.get("data")
print(data if isinstance(data, str) else json.dumps(data))'
}
api_up() { api retrieve '{"op":"showConfig","path":["system","host-name"]}' 2>/dev/null | value >/dev/null 2>&1; }
wait_api() {
  local deadline=$((SECONDS + BOOT_TIMEOUT))
  until api_up; do
    kill -0 "$QEMU_PID" 2>/dev/null || fail "QEMU exited before the API answered"
    [ "$SECONDS" -lt "$deadline" ] || fail "the API did not answer within ${BOOT_TIMEOUT}s"
    sleep 5
  done
}
fingerprint() {
  openssl s_client -connect "127.0.0.1:${PORT}" </dev/null 2>/dev/null \
    | openssl x509 -noout -fingerprint -sha256 | sed 's/^.*=//'
}

echo "I: waiting for the API"
wait_api

got="$(api retrieve '{"op":"showConfig","path":["system","host-name"]}' | value)"
[ "$got" = "{\"host-name\": \"${HOST}\"}" ] || fail "the router does not run the seeded configuration: host-name is ${got}"
grep -q "barerouter-seed: installed config.boot from" "$CONSOLE" || fail "the seed did not report installing the configuration"
ok "the configuration in USER_DATA is the one the router runs"

detail="$(api show '{"op":"show","path":["interfaces","detail"]}' | value)"
mac_of() {
  python3 -c '
import re, sys
name, text = sys.argv[1], sys.stdin.read()
m = re.search(r"^(?:\d+: )?" + name + r"(?:@\S+)?: .*?\n\s+link/ether (\S+)", text, re.M | re.S)
print(m.group(1).lower() if m else "")' "$1" <<<"$detail"
}
[ "$(mac_of eth0)" = "$MAC0" ] || fail "eth0 has the MAC $(mac_of eth0), the context gives it ${MAC0}"
[ "$(mac_of eth1)" = "$MAC1" ] || fail "eth1 has the MAC $(mac_of eth1), the context gives it ${MAC1}"
ok "each NIC has the name the context gives its MAC"

if [ "$SCENARIO" = plain ]; then
  echo "I: the OpenNebula disk passed"
  exit 0
fi

# nginx answers a missing client certificate with 400 before the API sees the
# request; a failed handshake is as good. What must not happen is an answer.
code="$(curl -sk --max-time 60 -o "${WORK}/noclient.out" -w '%{http_code}' \
  --data-urlencode 'data={"op":"showConfig","path":["system","host-name"]}' \
  "https://127.0.0.1:${PORT}/retrieve" || true)"
case "$code" in
  000) ;;
  400) grep -q "SSL certificate" "${WORK}/noclient.out" || fail "HTTP 400 without a client certificate, but not nginx's: $(head -c 200 "${WORK}/noclient.out")" ;;
  *) fail "a request without a client certificate was answered with HTTP ${code}" ;;
esac
ok "a request without a client certificate is refused (HTTP ${code})"

first="$(fingerprint)"
[ -n "$first" ] || fail "the API presented no certificate"

api configure '[{"op":"set","path":["protocols","static","route","198.51.100.0/24","blackhole"]}]' 600 | value >/dev/null \
  || fail "the API refused a configuration change"
api config-file '{"op":"save"}' 600 | value >/dev/null || fail "the API refused to save the configuration"
root_size() {
  api show '{"op":"show","path":["system","storage"]}' | value | awk '$1 == "Size:" { print $2; exit }'
}
before="$(root_size)"
[ -n "$before" ] || fail "the router did not report the size of its root partition"
monitor "block_resize boot 14G" || fail "could not grow the disk"
api reboot '{"op":"reboot","path":["now"]}' >/dev/null || true

echo "I: waiting for the reboot"
deadline=$((SECONDS + 300))
while api_up; do
  [ "$SECONDS" -lt "$deadline" ] || fail "the router did not go down for the reboot"
  sleep 2
done
wait_api

grep -q "barerouter-seed: already seeded; keeping the saved config" "$CONSOLE" \
  || fail "the seed did not report keeping the saved configuration on the second boot"
got="$(api retrieve '{"op":"showConfig","path":["protocols","static","route","198.51.100.0/24"]}' | value || true)"
case "$got" in
  *blackhole*) ;;
  *) fail "the route set over the API is gone after the reboot: ${got:-no such path}" ;;
esac
ok "a change saved over the API survives a reboot"

second="$(fingerprint)"
[ "$second" = "$first" ] || fail "the API certificate changed over the reboot: ${first} then ${second}"
ok "the API certificate is the same after the reboot, ${first}"

# The partition is grown once the router is up, so the API can be ahead of it.
deadline=$((SECONDS + 300))
until after="$(root_size)" && [ -n "$after" ] && [ "$after" != "$before" ]; do
  [ "$SECONDS" -lt "$deadline" ] || fail "the root partition is still ${before} after the disk grew"
  sleep 5
done
ok "the root partition grew with the disk, ${before} to ${after}"

echo "I: the OpenNebula disk passed"
