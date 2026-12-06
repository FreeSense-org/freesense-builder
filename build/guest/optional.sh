#!/bin/sh
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The FreeSense Project.
# Build the listed Optional Packages with the FreeBSD ports framework (build/optional). Their dependencies, among them the
# System packages, are only registered in a scratch root, as freesense-system-ports/build-packages.sh does for the System.
# Usage: optional.sh PORTSDIR OPTIONAL_PORTS SYSTEM_PORTS SYSTEM_PACKAGES DEPSDIR OUTDIR WORKDIR TRAIN ORIGIN...
set -eu
ports=$1 optional=$2 system=$3 systempkgs=$4 deps=$5 out=$6 work=$7 train=$8
shift 8
die() {
	echo "build/optional: $*" >&2
	exit 1
}
[ ! -d "$work" ] || chflags -R noschg "$work"
rm -rf "$work"
mkdir -p "$work/root" "$work/packages" "$out"
pkg=$(command -v pkg-static || command -v pkg) || die "pkg is required"
export IGNORE_OSVERSION=yes ASSUME_ALWAYS_YES=yes

# One file at a time from a directory of its own, without its dependencies: only the package database matters here.
register() {
	rm -rf "$work/add"
	mkdir "$work/add"
	cp "$1" "$work/add/"
	"$pkg" -r "$work/root" add -I -M "$work/add/${1##*/}" > "$work/register.log" 2>&1 ||
		{ cat "$work/register.log" >&2; die "cannot register $1"; }
}
for file in "$deps"/*.pkg "$systempkgs"/*.pkg; do
	name=$("$pkg" query -F "$file" %n)
	"$pkg" -r "$work/root" info -e "$name" || register "$file"
done
extension=$("$pkg" -r "$work/root" query %Fp php86-posix | grep '/posix\.so$') || die "php86-posix has no posix.so"
extension=${extension%/posix.so}

cat > "$work/pkg-bin" <<EOF
#!/bin/sh
case \$1 in
	info|query|which) exec $pkg -o PKG_DBDIR=$work/root/var/db/pkg "\$@" ;;
	*) exec $pkg "\$@" ;;
esac
EOF
chmod 0755 "$work/pkg-bin"

for origin in "$@"; do
	port_make() {
		make -C "$optional/$origin" PORTSDIR="$ports" OVERLAYS="$optional $system" BATCH=yes FREESENSE_PACKAGE_TRAIN="$train" \
			WRKDIRPREFIX="$work/obj" PACKAGES="$work/packages" DISTDIR="$work/distfiles" PORT_DBDIR="$work/portdb" \
			PHP_EXT_DIR="${extension##*/}" "$@"
	}
	ignore=$(port_make -V IGNORE)
	[ -z "$ignore" ] || die "$origin is ignored: $ignore"
	name=$(port_make -V PKGNAME)
	echo "build/optional: $origin -> $name"
	port_make NO_DEPENDS=yes PKG_BIN="$work/pkg-bin" package > "$work/$name.log" 2>&1 ||
		{ tail -30 "$work/$name.log" >&2; die "$origin failed (log: $work/$name.log)"; }
	file=$work/packages/All/$name.pkg
	[ -f "$file" ] || die "$origin made no $file"
	# The framework only warns about a dependency it cannot find and leaves it out; that must stop the build.
	have=$("$pkg" query -F "$file" %dn)
	for entry in $(port_make -V RUN_DEPENDS); do
		left=${entry%%:*}
		case $left in
			*[\<\>=]*) dependency=${left%%[<>=]*} ;;
			*) dependency=${entry##*/}; dependency=${dependency%%@*} ;;
		esac
		echo "$have" | grep -qxF "$dependency" || die "$name lacks the dependency $dependency"
	done
	cp "$file" "$out/"
	# Later packages may depend on this one (zabbix-agent7 on zabbix-agent): it must be known in the scratch root too.
	"$pkg" -r "$work/root" info -e "$("$pkg" query -F "$file" %n)" || register "$file"
done
