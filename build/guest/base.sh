#!/bin/sh
# Stage base, the parts we compile: the patched kernel with its modules, packaged, and the few base programs our
# patches change. Everything else comes from the official pkgbase repository of the same revision.
# Usage: base.sh SRC OBJ REPODIR JOBS KERNCONF NASM_SH KERNEL_VERSION PROGRAMDIR [SOURCE_DIRECTORY...]
# On a kept OBJ a finished kernel is not built again.
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0
set -eu
src=$1 obj=$2 repo=$3 jobs=$4 kernconf=$5 nasm=$6 version=$7 programs=$8
shift 8
export MAKEOBJDIRPREFIX="$obj"
mkdir -p "$obj" "$repo" "$programs"
cd "$src"
tree=$(cat "$src/.freesense-tree")
say() { echo "build/base: $* ($(date -u +%H:%M:%S))"; }
conf() {
	make "$@" SRCCONF="$src/release/conf/FreeSense_build_src.conf" __MAKE_CONF="$src/release/conf/FreeSense_make.conf" \
		KERNCONF="$kernconf"
}
# The build host is the same revision as the source, so make takes its compiler and linker (WITH_SYSTEM_COMPILER and
# WITH_SYSTEM_LINKER). It still builds all of libllvm for llvm-ar, nm and objcopy unless every one of these binutils
# is given as a full path.
tools=
# system WHAT VARIABLE: make's own decision; only Makefile.inc1 knows it. The build is native: target is the host.
system() {
	conf -f Makefile.inc1 TARGET="$(uname -m)" TARGET_ARCH="$(uname -p)" "test-system-$1" -V "$2" 2>/dev/null
}
if [ "$(system compiler USING_SYSTEM_COMPILER)" = yes ] && [ "$(system linker USING_SYSTEM_LINKER)" = yes ]; then
	tools="XAR=/usr/bin/ar XNM=/usr/bin/nm XOBJCOPY=/usr/bin/objcopy XSIZE=/usr/bin/size XSTRINGS=/usr/bin/strings XSTRIPBIN=/usr/bin/strip"
	say "compiler, linker and binutils of the build host: no bootstrap toolchain"
else
	say "WARNING: the host compiler or linker differs from the source: building a bootstrap toolchain (slow)"
fi
# Only the kernel is built: with the world's LLVM options off, make builds no TableGen and nothing of lib/clang.
build() {
	# shellcheck disable=SC2086 # a list of assignments
	conf -j"$jobs" "$@" WITHOUT_CLANG=yes WITHOUT_LLD=yes WITHOUT_LLDB=yes WITHOUT_LLVM_BINUTILS=yes $tools
}

say "nasm for the ipsecmb module"
sh "$nasm" "$src"
if [ -f "$obj/.kernel-done" ] && [ "$(cat "$obj/.kernel-done")" = "$tree" ]; then
	say "kernel kept from the earlier run"
else
	say "kernel-toolchain -j$jobs"
	build kernel-toolchain
	say "buildkernel $kernconf"
	build buildkernel
	echo "$tree" > "$obj/.kernel-done"
fi
module=$(find "$obj" -name ipsecmb.ko | head -1)
[ -n "$module" ] || { echo "ERROR: the kernel build made no ipsecmb.ko" >&2; exit 1; }

say "kernel package $version"
rm -rf "$obj$src"/*/kernelstage
# Two runs: with -j the packaging would start beside the staging, find no staged kernel and silently make nothing.
for target in stage-packages-kernel create-packages-kernel; do
	build "$target" PKG_NAME_PREFIX=FreeBSD PKG_VERSION="$version" PKG_ABI_FILE=/usr/bin/uname REPODIR="$repo"
done

# The host's headers and libraries are those of the official packages the programs go into.
one() {
	directory=$1
	shift
	make -C "$src/$directory" "$@" SRCCONF="$src/release/conf/FreeSense_build_src.conf" __MAKE_CONF="$src/release/conf/FreeSense_make.conf"
}
for directory in "$@"; do
	say "compiling $directory"
	one "$directory" obj
	one "$directory" -j"$jobs" all
	name=${directory##*/}
	cp "$(one "$directory" -V .OBJDIR)/$name" "$programs/$name"
	strip "$programs/$name"
done
say "done, obj uses $(du -sh "$obj" | cut -f1)"
