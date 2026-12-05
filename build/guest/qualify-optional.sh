#!/bin/sh
# Install and remove the canary inside the disposable qualification VM. The
# guest receives the signed Base, System and Optional repositories and only the appliance public key.
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0
set -eu
export ASSUME_ALWAYS_YES=yes IGNORE_OSVERSION=yes
cd /work
root=/work/root
mkdir -p repos "$root/dev" "$root/tmp"
chmod 1777 "$root/tmp"
mount -t devfs devfs "$root/dev"
# The Base layer carries pkg; the System layer needs the Base layer.
set -- base/All/pkg-[0-9]*.pkg
[ "$#" -eq 1 ]
tar -xf "$1" -s ',.*/,,' /usr/local/sbin/pkg-static
into() { /work/pkg-static --rootdir "$root" --repo-conf-dir /work/repos -o ABI="${FREESENSE_ABI:?}" "$@"; }
catalogue() {
    printf '%s: {url: "%s", signature_type: "pubkey", pubkey: "/work/given/key.pub", enabled: yes}\n' "$1" "$2" > "repos/$1.conf"
}
catalogue FreeSense-base file:///work/base
catalogue FreeSense-system file:///work/system
into update -f
into rquery -r FreeSense-base '%n' > base-names
into rquery -r FreeSense-system '%n' > system-names
[ "$(wc -w < base-names)" -gt 0 ]
[ "$(wc -w < system-names)" -gt 0 ]
# The medium contains precisely the package closure of the installer.
{ into rquery -r FreeSense-base '%sb'; into rquery -r FreeSense-system '%sb'; } > system-sizes
required_kib=$(awk '{total += $1} END {printf "%.0f", total / 1024 + 524288}' system-sizes)
available_kib=$(df -k /work | awk 'END {print $4}')
echo "Qualification filesystem: ${available_kib} KiB free, ${required_kib} KiB required for System and canary"
[ "$available_kib" -ge "$required_kib" ]
# pkg names contain no whitespace or shell patterns.
set -f
# shellcheck disable=SC2046 # one package name per word
into install -y -r FreeSense-base $(cat base-names)
# shellcheck disable=SC2046 # one package name per word
into install -y -r FreeSense-system $(cat system-names)
chroot "$root" /sbin/ldconfig /lib /usr/lib /usr/local/lib
mv /work/optional "$root/optional"
chroot "$root" /usr/local/bin/php -n -S 127.0.0.1:8080 -t /optional >/work/http.log 2>&1 &
server=$!
trap 'kill "$server" 2>/dev/null || true' EXIT
tries=0
until fetch -qo /dev/null http://127.0.0.1:8080/packagesite.pkg; do
    kill -0 "$server"
    tries=$((tries + 1))
    [ "$tries" -lt 20 ]
    sleep 1
done
rm -f repos/*.conf
catalogue FreeSense-optional http://127.0.0.1:8080
into update -f
into rquery -r FreeSense-optional '%o %n' > optional-names
name=$(awk '$1 == "net/FreeSense-pkg-Status_Traffic_Totals" { print $2 }' optional-names)
[ "$(printf '%s' "$name" | wc -w)" -eq 1 ]
manifest="$root/usr/local/share/FreeSense/web-packages/traffic-totals.json"
[ ! -e "$manifest" ]
into install -y -r FreeSense-optional "$name"
[ "$(into query %R "$name")" = FreeSense-optional ]
into check -d "$name"
into check -s "$name"
[ -s "$manifest" ]
into delete -y "$name"
if into info -e "$name" || [ -e "$manifest" ]; then
    echo "Status Traffic Totals remained installed after removal" >&2
    exit 1
fi
echo "Qualified signed Optional repository over HTTP with a clean System and a Status Traffic Totals install/remove."
