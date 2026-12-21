#!/usr/bin/env bash
# Build the three NextSync dot commands with SDCC and GNU binutils.
set -euo pipefail

if (( $# > 1 )); then
    echo "Usage: $0 [sync-source-directory]" >&2
    exit 2
fi
cd -- "${1:-$(dirname -- "$0")}"

flags=(-mz80 --no-std-crt0 --opt-code-speed)
cflags=(--peep-asm --peep-return)
sdcc_help=$(sdcc -mz80 --help)
if [[ $sdcc_help == *--sdcccall* ]]; then
    # The assembly routines expect arguments on the stack. SDCC 4.2 also
    # warns about the guarded filehandle read, so keep warnings nonfatal.
    flags+=(--sdcccall 0)
else
    cflags+=(--Werror)
fi

# The v1.2 release used gfx.c before the switch to misc.c.
support=misc
if [[ ! -f misc.c && -f gfx.c ]]; then
    support=gfx
fi

out="$PWD/build/dot"
mkdir -p "$out"
work=$(mktemp -d "$PWD/build/.tmp.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
cp -- crt0.s std.s esxdos.s uart.s "$support.c" nextsync.c *.h "$work/"
cd "$work"

for unit in crt0 std esxdos uart; do
    sdasz80 -xlos -g "$unit.rel" "$unit.s"
done
sdcc "${flags[@]}" "${cflags[@]}" -c -o "$support.rel" "$support.c"

build_nextsync() {
    local name=$1
    shift
    sdcc "${flags[@]}" "${cflags[@]}" "$@" -c -o nextsync.rel nextsync.c
    sdcc "${flags[@]}" --nostdlib --code-loc 0x2100 -Wl -b_HEADER=0x2000 \
        -o "$name.ihx" crt0.rel std.rel esxdos.rel uart.rel "$support.rel" nextsync.rel
    objcopy -I ihex -O binary --gap-fill 0 "$name.ihx" "$name"
    local size
    size=$(wc -c < "$name")
    if (( size == 0 || size > 8192 )); then
        echo "$name is $size bytes and must fit in the 8 KiB dot command area" >&2
        exit 1
    fi
}

build_nextsync sync
build_nextsync syncslow -DSYNCSLOW
build_nextsync syncfast -DSYNCFAST

# Keep the previous binaries in place until all three builds have succeeded.
mv -- sync syncslow syncfast "$out/"
wc -c "$out"/{sync,syncslow,syncfast}
