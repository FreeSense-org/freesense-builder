#!/bin/sh
# Stage cloud: install the appliance and the cloud packages into an empty root exactly as the installer does, clear
# everything that belongs to one machine, and write it to a BIOS and UEFI disk, UFS and ZFS, as raw, qcow2 and VMDK,
# each compressed. The boot files and the disk commands come from the installed System (Installer\CloudImage).
# Usage: cloud.sh REPO OUT WORK PKG_STATIC ABI PREFIX PUBLIC_KEY TRUST_DIR UFS_GIB ZFS_GIB PACKAGE...
#   REPO has the three layer repositories base/, system/ and optional/, each with its packages in All/ (their catalogues
#   are made here). PUBLIC_KEY is the key a signed build verifies later repositories with, "-" for none. TRUST_DIR holds root.pub, root.json and
#   root.json.sig (the trust root of the update channels), installed beside the key. UFS_GIB and ZFS_GIB are the virtual disk sizes; the raw files stay sparse. The images
#   are PREFIX-<ufs|zfs>.<raw|qcow2|vmdk>.xz in OUT.
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0
set -eu
repo=$1 out=$2 work=$3 pkg=$4 abi=$5 prefix=$6 key=$7 trust=$8 ufs_gib=$9 zfs_gib=${10}
shift 10
export ASSUME_ALWAYS_YES=yes
root=$work/root mnt=$work/mnt images=$work/images
keypath=/usr/share/keys/freesense/pkg.pub
md=
die() {
	echo "ERROR: $*" >&2
	exit 1
}
# Only what this script mounted or attached; the host's own file systems and pools are never touched.
cleanup() {
	status=$?
	trap - EXIT HUP INT TERM
	umount "$mnt-esp" 2>/dev/null || :
	if [ "$(zpool get -H -o value altroot zroot 2>/dev/null || :)" = "$mnt" ]; then
		zpool export -f zroot || :
	fi
	umount "$mnt" 2>/dev/null || :
	[ -z "$md" ] || mdconfig -d -u "$md" || :
	umount "$root/dev" 2>/dev/null || :
	exit "$status"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
! zpool list -H zroot >/dev/null 2>&1 || die "this host already has a pool named zroot"
command -v qemu-img >/dev/null || die "qemu-img is missing"

mkdir -p "$root/dev" "$root/tmp" "$work/repos" "$images" "$out"
chmod 1777 "$root/tmp"
# One repository per layer, named and ranked as on a device: Base, System, Optional.
for entry in base:30 system:20 optional:10; do
	layer=${entry%:*}
	"$pkg" repo -q "$repo/$layer"
	printf 'FreeSense-%s: { url: "file://%s/%s", signature_type: "none", enabled: yes, priority: %s }\n' "$layer" "$repo" "$layer" "${entry#*:}" \
		> "$work/repos/FreeSense-$layer.conf"
done

echo "build/cloud: installing the image root"
mount -t devfs devfs "$root/dev"
into() { "$pkg" --rootdir "$root" --repo-conf-dir "$work/repos" -o IGNORE_OSVERSION=yes -o ABI="$abi" "$@"; }
into update -f
into install -y "$@"

for file in sbin/fsck sbin/fsck_ufs etc/rc.d/fsck \
	boot/loader.efi boot/pmbr boot/gptboot boot/gptzfsboot boot/kernel/kernel boot/kernel/zfs.ko sbin/growfs etc/rc.d/growfs \
	usr/local/bin/cloud-init usr/local/etc/rc.d/cloudinitlocal usr/local/etc/rc.d/freesense_cloud usr/local/sbin/freesense-cloud \
	usr/local/etc/rc.d/freesense_cloud_media usr/local/etc/rc.d/freesense_cloud_late etc/rc.initial \
	usr/local/FreeSense/lib/Installer/CloudImage.php usr/local/bin/qemu-ga usr/local/etc/rc.d/qemu-guest-agent \
	usr/local/etc/rc.conf.d/qemu_guest_agent/50-freesense.conf usr/local/etc/rc.d/vmware-guestd etc/ttys etc/master.passwd; do
	[ -f "$root/$file" ] || die "the installed packages have no /$file"
done
[ -f "$root/etc/spwd.db" ] || pwd_mkdb -p -d "$root/etc" "$root/etc/master.passwd"
[ -f "$root/etc/login.conf.db" ] || cap_mkdb "$root/etc/login.conf"
[ -f "$root/boot/kernel/linker.hints" ] || kldxref "$root/boot/kernel"
# This root has never booted: without the search list a library of the packages does not find another one.
chroot "$root" /sbin/ldconfig /lib /usr/lib /usr/local/lib
chroot "$root" /usr/local/bin/python3.12 -c 'import yaml, cloudinit.sources, cloudinit.stages' ||
	die "cloud-init does not load on the image's Python"
pw -R "$root" lock root
mkdir -p "$root${keypath%/*}"
for name in root.pub root.json root.json.sig; do
	[ -s "$trust/$name" ] || die "the trust root has no $name"
	install -m 0644 "$trust/$name" "$root${keypath%/*}/$name"
	[ -s "$root${keypath%/*}/$name" ] || die "the image has no ${keypath%/*}/$name"
done
if [ "$key" != - ]; then
	install -m 0644 "$key" "$root$keypath"
fi
if [ -n "${FREESENSE_PKG2_SNAPSHOT:-}" ]; then
	[ -s "$root$keypath" ] || die "pkg2 snapshot requires the signing key"
	mkdir -p "$root/usr/local/etc/pkg/repos"
	# shellcheck disable=SC2016 # PHP inside the installed root renders the same profile the installer writes.
	chroot "$root" /usr/local/bin/php -r 'require "/usr/local/FreeSense/autoload.php"; echo \FreeSense\Installer\PackageInstaller::optionalRepositoryConfiguration($argv[1]);' \
		"$FREESENSE_PKG2_SNAPSHOT" > "$root/usr/local/etc/pkg/repos/FreeSense-optional.conf"
fi
pkg_list=$out/packages.txt
into query '%n %v' | sort > "$pkg_list"
umount "$root/dev"

echo "build/cloud: clearing what belongs to one machine"
mkdir -p "$root/var/cache/pkg" "$root/var/tmp" "$root/var/db/entropy"
chflags -R noschg "$root/var/cache/pkg" "$root/tmp" "$root/var/tmp"
rm -rf "$root"/var/cache/pkg/* "$root/var/db/pkg/repos" "$root"/tmp/* "$root/var/lib/cloud" \
	"$root/var/db/cloud-init" "$root"/var/db/dhclient* "$root/root/.ssh" "$root/root/.history"
# Files only: packages own directories below these, and nginx does not start without its /var/tmp/nginx.
find "$root/var/tmp" "$root/var/db/entropy" ! -type d -delete
# shellcheck disable=SC2016 # pkg's format, not shell
missing=$(into query '%D' | while read -r directory; do [ -z "$directory" ] || [ -d "$root$directory" ] || echo "$directory"; done)
[ -z "$missing" ] || die "the image root has lost package directories: $missing"
rm -f "$root/etc/hostid" "$root/etc/machine-id" "$root/var/db/hostid" "$root/boot/entropy" "$root/entropy" "$root"/etc/ssh/ssh_host_*
[ ! -d "$root/var/log" ] || find "$root/var/log" -type f -delete
for path in etc/hostid etc/machine-id var/db/hostid boot/entropy var/lib/cloud root/.ssh cf/conf/freesense/config.xml; do
	[ ! -e "$root/$path" ] || die "/$path is still in the image root"
done
for path in "$root"/etc/ssh/ssh_host_*; do
	[ ! -e "$path" ] || die "an SSH host key is in the image root"
done
open=$(awk -F: '!/^#/ && NF > 1 && $2 == "" { print $1 }' "$root/etc/master.passwd")
[ -z "$open" ] || die "accounts without a password: $open"
grep -q '^root:\*LOCKED\*' "$root/etc/master.passwd" || die "the root account is not locked"

# image_php CODE ARGS...: PHP of the image, inside the image root.
image_php() {
	code=$1
	shift
	chroot "$root" /usr/local/bin/php -r "require '/usr/local/FreeSense/autoload.php'; $code" -- "$@"
}
for filesystem in ufs zfs; do
	echo "build/cloud: writing the $filesystem disk"
	disk=$images/$prefix-$filesystem.raw
	case $filesystem in
		ufs) size=$ufs_gib ;;
		zfs) size=$zfs_gib ;;
	esac
	# shellcheck disable=SC2016 # PHP, not shell
	image_php '\FreeSense\Installer\CloudImage::write("", $argv[1]);' "$filesystem"
	truncate -s "${size}g" "$disk"
	md=$(mdconfig -a -t vnode -f "$disk")
	for part in prepare finalize teardown; do
		# shellcheck disable=SC2016 # PHP, not shell
		image_php 'echo \FreeSense\Installer\CloudImage::script(\FreeSense\Installer\CloudImage::plan($argv[1], $argv[2], $argv[3])->{$argv[4]});' \
			"$filesystem" "$md" "$mnt" "$part" > "$work/$part.sh"
		[ -s "$work/$part.sh" ] || die "no $part steps for $filesystem"
	done
	sh -eux "$work/prepare.sh"
	rm -f "$work/copy.failed"
	{ tar -cf - -C "$root" --exclude './dev/*' . || : > "$work/copy.failed"; } | tar -xpf - -C "$mnt"
	[ ! -e "$work/copy.failed" ] || die "copying the root to the $filesystem disk failed"
	# The pattern above drops the directory itself too, and a root without /dev cannot be booted: the kernel moves
	# devfs there. It is made here, and the other directories a boot needs are checked while the disk is mounted.
	mkdir -p "$mnt/dev"
	chmod 0555 "$mnt/dev"
	for directory in dev etc tmp var; do
		[ -d "$mnt/$directory" ] || die "the $filesystem disk has no /$directory"
	done
	# As in 1.2: the temporary directories are open to every account, and the main log exists before syslog starts.
	mkdir -p "$mnt/var/tmp" "$mnt/var/log"
	chmod 1777 "$mnt/tmp" "$mnt/var/tmp"
	: > "$mnt/var/log/messages"
	sh -eux "$work/finalize.sh"
	sync
	sh -eux "$work/teardown.sh"
	mdconfig -d -u "$md"
	md=

	echo "build/cloud: converting and compressing the $filesystem disk"
	qemu-img convert -f raw -O qcow2 -o compat=1.1 "$disk" "$images/$prefix-$filesystem.qcow2"
	# The descriptor inside a VMDK names its own file: it is made under the name it is delivered with.
	qemu-img convert -f raw -O vmdk -o subformat=monolithicSparse,adapter_type=lsilogic "$disk" "$images/$prefix-$filesystem.vmdk"
	for format in raw qcow2 vmdk; do
		file=$prefix-$filesystem.$format
		xz -T0 -6 -c "$images/$file" > "$out/$file.xz"
		rm -f "$images/$file"
		echo "build/cloud: $file.xz $(du -h "$out/$file.xz" | cut -f1)"
	done
done
echo CLOUD-READY
