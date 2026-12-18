#!/bin/sh
# Build the package farm with poudriere (build/farm-build), in the throwaway builder VM.
# Usage: farm.sh IN PORTS_URL COMMIT JOBS OUT
# IN holds base/ (the pinned base set, the jail's world), previous/ (the packages of the locked farm, given to poudriere so
# that only what changed is built again), make.conf, list (farm.json) and src ("URL COMMIT" of the pinned FreeBSD source:
# its sys/ is the jail's /usr/src, for the ports that build kernel modules). OUT receives farm/ (the unsigned repository) and
# logs/ (the logs of failed ports). Distfiles are fetched by the ports framework and checked against the pinned distinfo.
# With FREESENSE_STAGE (a virtio port), every package poudriere builds is written there as soon as it is done, as
# "FSSTAGE1 <sha256> <size> <name>" and its bytes (build/stage.py), so a run that stops keeps what it built.
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0
set -eu
in=$1 url=$2 commit=$3 jobs=$4 out=$5
farm=/work/farm
data=/work/poudriere/data
packages=$data/packages/farm-farm
logs=$data/logs/bulk/farm-farm/latest
stage=${FREESENSE_STAGE:-}
say() {
	echo "build/farm: $* ($(date -u +%H:%M:%S))"
}
# Send the packages poudriere reported built since the last call (.poudriere.ports.built: origin, package, time).
send_built() {
	[ -f "$logs/.poudriere.ports.built" ] || return 0
	awk '{print $2}' "$logs/.poudriere.ports.built" | while read -r name; do
		file=$packages/All/$name.pkg
		if [ ! -f "$file" ] || grep -qxF "$name" /work/stage.sent; then
			continue
		fi
		sum=$(sha256 -q "$file")
		size=$(stat -f %z "$file")
		if { printf 'FSSTAGE1 %s %s %s\n' "$sum" "$size" "$name.pkg" && cat "$file"; } >&3; then
			echo "$name" >> /work/stage.sent
		fi
	done
}
# Print the end of each failed port's log as soon as it fails, so the job log shows why while the run goes on.
show_errors() {
	[ -d "$logs/logs/errors" ] || return 0
	for file in "$logs"/logs/errors/*.log; do
		[ -f "$file" ] || continue
		if grep -qxF "$file" /work/errors.shown; then
			continue
		fi
		echo "$file" >> /work/errors.shown
		echo "build/farm: ===== failed: ${file##*/} (last 80 lines) ====="
		tail -n 80 "$file" | tr -cd '\11\12\40-\176'
		echo "build/farm: ===== end of ${file##*/} ====="
	done
}
watcher() {
	while [ ! -f /work/watch.stop ]; do
		show_errors || :
		[ -z "$stage" ] || send_built || :
		sleep 15
	done
	show_errors || :
	[ -z "$stage" ] || send_built || :
}

# poudriere builds on UFS: on ZFS, chmod -R in the ports' extract phase fails at random with "Bad file descriptor" under
# load (devel/muon, devel/gettext-runtime, devel/meson... a different set each run). A sparse ZFS volume of the work pool,
# formatted UFS, holds the builders and their work directories; the work disk is new for every run.
if ! mount -p | awk '$2 == "/work/poudriere" && $3 == "ufs" {found = 1} END {exit !found}'; then
	zfs destroy -r work/poudriere-ufs 2>/dev/null || :
	rm -rf /work/poudriere
	zfs create -s -V 140G -o volmode=geom work/poudriere-ufs
	waited=0
	while [ ! -e /dev/zvol/work/poudriere-ufs ] && [ "$waited" -lt 60 ]; do
		sleep 1
		waited=$((waited + 1))
	done
	newfs -U -t /dev/zvol/work/poudriere-ufs > /dev/null
	mkdir -p /work/poudriere
	mount /dev/zvol/work/poudriere-ufs /work/poudriere
fi
say "poudriere works on $(mount -p | awk '$2 == "/work/poudriere" {print $3}')"
say "jail from $(find "$in/base" -name '*.pkg' | wc -l | tr -d ' ') base packages"
if [ -d "$farm/jail" ]; then
	chflags -R noschg "$farm/jail"
	rm -rf "$farm/jail"
fi
mkdir -p "$farm/jail" "$out/logs" /usr/local/etc/poudriere.d /work/distfiles
# Owners by name, not number: FreeBSD builds the base packages unprivileged, so their numeric owner is 65534 while the
# name is root/wheel. The builder VM runs the same base set, so every name of the set is known here.
for package in "$in"/base/*.pkg; do
	tar -xpf "$package" -C "$farm/jail" --exclude '+*'
done
for path in "$farm/jail" "$farm/jail/bin/sh" "$farm/jail/etc" "$farm/jail/usr/lib"; do
	owner=$(stat -f %u:%g "$path")
	[ "$owner" = 0:0 ] || { echo "build/farm: $path is owned by $owner, not root" >&2; exit 1; }
done
# What the packages' install scripts would do.
pwd_mkdb -p -d "$farm/jail/etc" "$farm/jail/etc/master.passwd"
cap_mkdb "$farm/jail/etc/login.conf"
services_mkdb -q -o "$farm/jail/var/db/services.db" "$farm/jail/etc/services"
# The packages are unpacked, not installed, so FreeBSD-caroot's install script (certctl rehash) never ran: without
# /etc/ssl/certs and cert.pem, TLS in the jail trusts nothing (the Go module fetches of textproc/go-md2man...).
certctl -D "$farm/jail" rehash
[ -s "$farm/jail/etc/ssl/cert.pem" ] || { echo "build/farm: the jail has no /etc/ssl/cert.pem after certctl rehash" >&2; exit 1; }
version=$("$farm/jail/bin/freebsd-version" -u)

say "ports tree $commit"
rm -rf "$farm/ports"
git init -q "$farm/ports"
git -C "$farm/ports" fetch -q --depth 1 "$url" "$commit"
git -C "$farm/ports" checkout -q FETCH_HEAD

# Kernel modules (emulators/open-vm-kmod...) need the kernel source of the pinned base: only sys/, mounted read-only at
# /usr/src in every builder (poudriere jail -S).
read -r src_url src_commit < "$in/src"
say "kernel source $src_commit (sys/)"
rm -rf "$farm/src"
git init -q "$farm/src"
git -C "$farm/src" config core.sparseCheckout true
echo '/sys/' > "$farm/src/.git/info/sparse-checkout"
git -C "$farm/src" fetch -q --depth 1 --filter=blob:none "$src_url" "$src_commit"
git -C "$farm/src" checkout -q FETCH_HEAD
[ -f "$farm/src/sys/conf/newvers.sh" ] || { echo "build/farm: the kernel source has no sys/conf/newvers.sh" >&2; exit 1; }

builders=$((jobs / 2))
[ "$builders" -ge 2 ] || builders=2
cat > /usr/local/etc/poudriere.conf <<EOF
NO_ZFS=yes
BASEFS=/work/poudriere
POUDRIERE_DATA=$data
DISTFILES_CACHE=/work/distfiles
FREEBSD_HOST=https://download.FreeBSD.org
USE_TMPFS=no
NOLINUX=yes
PARALLEL_JOBS=$builders
ALLOW_MAKE_JOBS=yes
CHECK_CHANGED_OPTIONS=verbose
CHECK_CHANGED_DEPS=yes
ATOMIC_PACKAGE_REPOSITORY=no
KEEP_OLD_PACKAGES=no
BUILDER_HOSTNAME=freesense-farm
EOF
{
	cat "$in/make.conf"
	echo "MAKE_JOBS_NUMBER_LIMIT=4"
} > /usr/local/etc/poudriere.d/farm-make.conf

poudriere jail -d -j farm -y > /dev/null 2>&1 || :
poudriere ports -d -p farm -y > /dev/null 2>&1 || :
poudriere jail -c -j farm -v "$version" -a amd64 -m null -M "$farm/jail" -S "$farm/src"
poudriere ports -c -p farm -m null -M "$farm/ports"

rm -rf "$packages"
mkdir -p "$packages/All"
given=$(find "$in/previous" -name '*.pkg' | wc -l | tr -d ' ')
[ "$given" = 0 ] || find "$in/previous" -name '*.pkg' -exec sh -c 'cp "$@" "$0"' "$packages/All/" {} +
# poudriere looks for pkg at Latest/pkg.pkg (a link it makes when it builds pkg); without it, it deletes every package it
# was given ("pkg bootstrap missing"). Point it at the pkg among them.
pkgfile=$(find "$packages/All" -name 'pkg-[0-9]*.pkg' | sort | tail -n 1)
if [ -n "$pkgfile" ]; then
	mkdir -p "$packages/Latest"
	ln -sf "../All/${pkgfile##*/}" "$packages/Latest/pkg.pkg"
fi
say "$given packages given to poudriere (locked farm and earlier runs); $(wc -l < "$in/list" | tr -d ' ') ports, $builders builders"
# Packages that nothing on the list needs any more go first; poudriere decides what to build again.
poudriere pkgclean -j farm -p farm -f "$in/list" -y > /dev/null 2>&1 || :

[ -n "$stage" ] && [ -c "$stage" ] || stage=
# The port is a tty (/dev/ttyV*): raw, or it turns every \n of a package into \r\n. Kept open on fd 3 for the whole
# run, so the setting holds (a tty may reset it when the last descriptor closes).
if [ -n "$stage" ]; then
	exec 3<>"$stage"
	stty raw -echo -opost <&3 || stage=
fi
rm -f /work/watch.stop
: > /work/stage.sent
: > /work/errors.shown
watcher &
watching=$!
[ -z "$stage" ] || say "every package built is staged as soon as it is done"
status=0
poudriere bulk -j farm -p farm -f "$in/list" || status=$?
touch /work/watch.stop
wait "$watching" || :
[ -z "$stage" ] || say "$(wc -l < /work/stage.sent | tr -d ' ') packages staged"
[ -z "$stage" ] || exec 3>&-
if [ -d "$logs/logs/errors" ]; then
	cp "$logs"/logs/errors/*.log "$out/logs/" 2>/dev/null || :
fi
# The origins that failed, for the record of a partial run (build/farm-build).
[ ! -f "$logs/.poudriere.ports.failed" ] || awk '{print $1}' "$logs/.poudriere.ports.failed" > "$out/failed.txt"
for kind in failed skipped ignored; do
	[ ! -s "$logs/.poudriere.ports.$kind" ] || { echo "build/farm: $kind:"; cat "$logs/.poudriere.ports.$kind"; }
done
# Also after a failure: the driver keeps what was built, and the next run starts from there.
mkdir -p "$out/farm"
cp -RL "$packages"/. "$out/farm/"
say "$(find "$out/farm/All" -name '*.pkg' | wc -l | tr -d ' ') packages"
if [ "$status" != 0 ]; then
	say "poudriere bulk failed ($status); the logs of the failed ports are in logs/"
	exit "$status"
fi
