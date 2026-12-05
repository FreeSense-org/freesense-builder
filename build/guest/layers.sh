#!/bin/sh
# Stage repo: prove that the Base and System layers work as two repositories. Base alone resolves its own set; Base and
# System together resolve the System set and the installer's list; no package name is in both.
# Usage: layers.sh PKG_STATIC BASE SYSTEM SCRATCH ABI BASE_SET SYSTEM_SET PACKAGE...
#   BASE and SYSTEM are catalogued repositories (All/ and packagesite.pkg), unsigned or signed: pkg is told not to verify.
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0
set -eu
pkg=$1 base=$2 system=$3 scratch=$4 abi=$5 base_set=$6 system_set=$7
shift 7
export ASSUME_ALWAYS_YES=yes

# setup NAME [system]: an empty root and the repositories as a device configures them: distinct names and priorities
# (Base first), nothing else. Without "system" only the Base repository is configured.
setup() {
	dir=$scratch/$1
	rm -rf "$dir"
	mkdir -p "$dir/repos" "$dir/root"
	printf 'FreeSense-base: { url: "file://%s", signature_type: "none", enabled: yes, priority: 30 }\n' "$base" \
		> "$dir/repos/FreeSense-base.conf"
	if [ "${2:-}" = system ]; then
		printf 'FreeSense-system: { url: "file://%s", signature_type: "none", enabled: yes, priority: 20 }\n' "$system" \
			> "$dir/repos/FreeSense-system.conf"
	fi
}

# dry NAME ARGS...: a dry run exits non-zero when there is something to do; the listing is the proof.
dry() {
	name=$1
	shift
	dir=$scratch/$name
	"$pkg" --rootdir "$dir/root" --repo-conf-dir "$dir/repos" -o IGNORE_OSVERSION=yes -o ABI="$abi" update -f > "$dir/update.log" 2>&1 || true
	"$pkg" --rootdir "$dir/root" --repo-conf-dir "$dir/repos" -o IGNORE_OSVERSION=yes -o ABI="$abi" "$@" > "$dir/dry.log" 2>&1 || true
	if ! grep -q 'to be INSTALLED' "$dir/dry.log" || grep -i 'missing\|no packages available' "$dir/dry.log"; then
		tail -30 "$dir/dry.log"
		return 1
	fi
}

echo "build/layers: Base alone resolves $base_set"
setup base-only
dry base-only install -n "$base_set" || { echo "ERROR: the Base layer does not resolve on its own" >&2; exit 1; }

echo "build/layers: Base and System resolve $system_set and the installer's list"
setup both system
dry both install -n "$system_set" "$@" || { echo "ERROR: the layers together do not resolve the System" >&2; exit 1; }

echo "build/layers: no package name is in both layers"
same=$("$pkg" --rootdir "$scratch/both/root" --repo-conf-dir "$scratch/both/repos" -o IGNORE_OSVERSION=yes -o ABI="$abi" \
	rquery '%n' 2> /dev/null | sort | uniq -d)
[ -z "$same" ] || { echo "ERROR: in both layers: $same" >&2; exit 1; }
echo LAYERS-READY
