#!/bin/sh
# Install the per-instance router configuration from the seed disk before
# vyos-router loads it.
#
# This replaces cloud-init, which this appliance does not ship: its fork for
# this router is only in a repository that is not public, and the one thing a
# platform used it for was placing config.boot. Two kinds of seed disk are read,
# and which one is attached decides how the seed behaves.
#
# NoCloud, the disk labelled `cidata` that KubeVirt renders from
# `cloudInitNoCloud.secretRef`. Its `user-data` is the Secret's userdata
# verbatim, so that file IS the config.boot to install. It is installed again on
# every boot: the engine that drives a KubeVirt gateway keeps the desired state
# itself and counts on a reboot putting the gateway back on its seed.
#
# OpenNebula, the context disk labelled `CONTEXT`, whose context.sh carries the
# config.boot in USER_DATA. It is installed on the first boot only. There the
# controller configures the router over the API and saves it, and the saved
# configuration is the state: installing the seed again would undo every route
# and NAT rule applied since the VM was created.
#
# Either way the configuration carries the controller's API credentials and is
# therefore per-instance, which is why it cannot be baked into the image.
#
# Never fails the boot. A router that comes up on its baked default config is
# reachable over the serial console and can be diagnosed; one held in a failed
# unit is not, and it is unreachable either way.
set -u
log() { echo "barerouter-seed: $*" > /dev/console 2>&1; }

CONFIG_DIR=/opt/vyatta/etc/config
MNT=/run/barerouter-seed
# Next to the configuration it speaks for, so the two share a lifetime: a disk
# whose configuration is gone is a disk to seed again.
SEEDED_MARK=$CONFIG_DIR/.barerouter-seeded

# The key and certificate the HTTPS API presents unless the configuration names
# another. live-config generates them on the first boot and records that it
# did. A VM reset in that first minute comes back with the record and with both
# files empty, since nothing had flushed them: live-config then never tries
# again, nginx cannot start, and the API stays down for good. So an empty file
# is generated here, and what is there is flushed before anything relies on it.
ensure_api_key() {
    key=/etc/ssl/private/ssl-cert-snakeoil.key
    cert=/etc/ssl/certs/ssl-cert-snakeoil.pem
    if [ ! -s "$key" ] || [ ! -s "$cert" ]; then
        if make-ssl-cert generate-default-snakeoil --force-overwrite >/dev/null 2>&1; then
            log "the key of the HTTPS API was missing or empty; generated it"
        else
            log "E: the key of the HTTPS API is missing and could not be generated"
        fi
    fi
    sync "$key" "$cert" 2>/dev/null || true
}

# install_config <file> <device>
install_config() {
    mkdir -p "$CONFIG_DIR"
    if cp "$1" "$CONFIG_DIR/config.boot"; then
        chgrp vyattacfg "$CONFIG_DIR/config.boot" 2>/dev/null || true
        chmod 0660 "$CONFIG_DIR/config.boot"
        sync "$CONFIG_DIR/config.boot" 2>/dev/null || true
        log "installed config.boot from $2"
        return 0
    fi
    log "E: copy from $2 failed; config not seeded"
    return 1
}

seed_nocloud() {
    mkdir -p "$MNT"
    if ! mount -o ro "$1" "$MNT" 2>/dev/null; then
        log "E: found $1 but could not mount it; config not seeded"
        return
    fi
    if [ -s "$MNT/user-data" ]; then
        install_config "$MNT/user-data" "$1"
    else
        log "E: $1 carries no non-empty user-data; config not seeded"
    fi
    umount "$MNT" 2>/dev/null || true
}

seed_context() {
    # The mark alone is not enough: a reset right after the first seed can
    # leave it next to a configuration that never reached the disk.
    if [ -e "$SEEDED_MARK" ] && [ -s "$CONFIG_DIR/config.boot" ]; then
        log "already seeded; keeping the saved config"
        return
    fi

    mkdir -p "$MNT"
    if ! mount -o ro "$1" "$MNT" 2>/dev/null; then
        log "E: found $1 but could not mount it; config not seeded"
        return
    fi
    ctx="$MNT/context.sh"
    if [ ! -s "$ctx" ]; then
        log "E: $1 carries no context.sh; config not seeded"
        umount "$MNT" 2>/dev/null || true
        return
    fi

    # The values are read, the file is never sourced. one-context sources it,
    # which runs whatever the context happens to contain, and nothing here needs
    # the rest of it. OpenNebula writes each value single-quoted on one line, and
    # a base64 payload has no quote to end the match early.
    encoding=$(sed -n "s/^USERDATA_ENCODING='\(.*\)'\$/\1/p" "$ctx")
    payload=$(sed -n "s/^USER_DATA='\(.*\)'\$/\1/p" "$ctx")
    nics=/run/barerouter-seed.nics
    grep '^ETH[0-9][0-9]*_MAC=' "$ctx" > "$nics" 2>/dev/null || : > "$nics"
    umount "$MNT" 2>/dev/null || true

    if [ -z "$payload" ]; then
        log "E: context.sh carries no USER_DATA; config not seeded"
        return
    fi
    seeded=/run/barerouter-seed.config
    umask 077
    case "$encoding" in
        base64) printf '%s' "$payload" | base64 -d > "$seeded" 2>/dev/null ;;
        '')     printf '%s\n' "$payload" > "$seeded" ;;
        *)      log "E: unsupported USERDATA_ENCODING '$encoding'; config not seeded"
                return ;;
    esac
    if [ ! -s "$seeded" ]; then
        log "E: USER_DATA decoded to nothing; config not seeded"
        return
    fi

    # USER_DATA has to be a config.boot. A platform that wraps user-data into a
    # cloud-init MIME archive for its ordinary instances must not do it for the
    # router: installed here, the archive leaves vyos-router with a file it
    # cannot parse and the guest with no network at all.
    if ! head -c 512 "$seeded" | grep -qE '^[a-z-]+ \{'; then
        log "E: USER_DATA is not a router configuration (got $(head -c 40 "$seeded" | tr -d '\n')); config not seeded"
        return
    fi

    # What only the VM can add: see barerouter-seed-context.py. When it fails
    # the configuration is installed as the controller rendered it.
    if /usr/local/sbin/barerouter-seed-context.py "$seeded" "$nics" > /run/barerouter-seed.report 2>&1; then
        :
    else
        log "W: could not complete the configuration; installing it as rendered"
    fi
    while IFS= read -r line; do
        log "$line"
    done < /run/barerouter-seed.report

    if install_config "$seeded" "$1"; then
        touch "$SEEDED_MARK"
        sync "$CONFIG_DIR" 2>/dev/null || true
    fi
    # It can hold an API key.
    rm -f "$seeded"
}

ensure_api_key

NOCLOUD=$(blkid -L cidata 2>/dev/null) || NOCLOUD=""
CONTEXT=""
if [ -z "$NOCLOUD" ]; then
    CONTEXT=$(blkid -L CONTEXT 2>/dev/null) || CONTEXT=""
fi

if [ -n "$NOCLOUD" ]; then
    seed_nocloud "$NOCLOUD"
elif [ -n "$CONTEXT" ]; then
    seed_context "$CONTEXT"
    # The diagnostics disk below is KubeVirt's; saying it is absent on every
    # boot of an OpenNebula VM would only be noise on its console.
    exit 0
else
    log "no disk labelled cidata or CONTEXT; leaving the baked default config in place"
fi

# Optional diagnostics, on their own disk so that a broken payload here cannot
# touch the configuration above. The chart attaches it only when the platform or
# the e2e suite asked for the serial console; a tenant cannot.
DIAG=$(blkid -L cozydiag 2>/dev/null) || DIAG=""
if [ -z "$DIAG" ]; then
    # Say so. This branch used to be silent, and the label was empty for every
    # run because the chart set no volumeLabel on the Secret volume — KubeVirt
    # takes the iso9660 label from Secret.VolumeLabel, not from the volume name.
    # The result was a guest with no diagnostics and no hint that it had none,
    # on exactly the runs where the diagnostics were the thing being looked for.
    log "no disk labelled cozydiag; guest diagnostics not installed"
fi
if [ -n "$DIAG" ] && mount -o ro "$DIAG" "$MNT" 2>/dev/null; then
    if [ -s "$MNT/guest-diag.sh" ] && [ -s "$MNT/guest-diag.cron" ]; then
        # NOT under /config. This unit is ordered Before=vyos-router.service, and
        # vyos-router mounts the persistent configuration over /config during its
        # own start — so a file written there beforehand is shadowed the moment
        # that mount lands, and by the time cron first fires the path is empty.
        # That is what every run of this feature has hit: the console reported
        # the install, /etc/cron.d still held the entry, and the script was gone.
        # Both survivors sit in the root filesystem, so the emitter goes there.
        # Persistence is not wanted anyway — the seed reinstalls it from this
        # disk on every boot, which is what keeps a stale copy from outliving
        # the image it came with.
        #
        # No dot in the cron.d name: Debian cron silently skips /etc/cron.d
        # entries containing anything but letters, digits, underscore and hyphen.
        if install -m 0755 "$MNT/guest-diag.sh" /usr/local/sbin/cozy-guest-diag.sh &&
           install -m 0644 "$MNT/guest-diag.cron" /etc/cron.d/cozy-guest-diag; then
            log "installed guest diagnostics from $DIAG"
        else
            # The old unconditional line is what let a failed install read as a
            # working one for every run this feature has had: the console said
            # installed, cron had nothing to run, and the silence was blamed on
            # the emitter.
            log "E: $DIAG mounted but installing the diagnostics failed"
        fi
    else
        log "E: $DIAG carries no usable diagnostics payload"
    fi
    umount "$MNT" 2>/dev/null || true
fi

exit 0
