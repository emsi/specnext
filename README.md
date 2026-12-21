# specnext
Collection of my projects for zx spectrum next, under 
unlicense.

Use at your own risk and all that.

If you use any of these, a mention would be nice, but
not required by any means.

## Building NextSync on Linux

Run `./sync/build.sh` from the repository root. The script uses Bash, SDCC
with its Z80 tools and GNU binutils (`objcopy`). On Debian or Ubuntu you
can install the tools with `sudo apt install sdcc binutils`.

The script writes `sync`, `syncslow` and `syncfast` to `sync/build/dot/`.
Copy the commands you want to the SD card's `/dot/` directory, keeping
their names without extensions. The Python server runs separately.

For reproducible builds, put [SDCC 4.0.0](https://sourceforge.net/projects/sdcc/files/sdcc-linux-amd64/4.0.0/)
first on `PATH`. To rebuild the [v1.2 release](https://github.com/Threetwosevensixseven/specnext/releases/tag/nextsync_v1.2),
run `./sync/build.sh /path/to/v1.2/sync` with that release's source directory.
The output goes under `build/dot/` in the selected directory.

With SDCC 4.2 the script selects `--sdcccall 0` for the assembly routines.
That compiler reports warning 84 about `filehandle` in `nextsync.c`.
The read is guarded by the same condition that initializes the handle.

## zx spectrum next resources

|Thing|Url|
|:----|:--|
| Portal | https://www.specnext.com/ |
| Dev portal | https://specnext.dev/ |
| Dev wiki |  https://wiki.specnext.dev/ |
| Ports and nextregs | https://wiki.specnext.dev/Board_feature_control |
| Forums | https://www.specnext.com/forum/ |
| Most recent docs | https://gitlab.com/thesmog358/tbblue/-/tree/master/docs |
| Disk i/o etc docs | https://gitlab.com/thesmog358/tbblue/-/tree/master/docs/nextzxos |
| Facebook group | https://www.facebook.com/groups/specnext/ |


