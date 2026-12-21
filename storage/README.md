# Storage layout

`storage-layout.sh` is the one description of where each OneKVM machine keeps
its boot partition, A/B root slots and userdata. Firstboot, the running system
and Recovery all source it, so they never guess a disk. It recognizes these
media from the kernel command line and the disk geometry:

| Medium | Machine |
| --- | --- |
| `nanokvm` | NanoKVM SD, including the older 32 MiB loader layout |
| `pro-sd`, `pro-emmc` | NanoKVM Pro |
| `go-sd` | NanoKVM Go |
| `picokvm-sd` | PicoKVM |

Root parameters select the medium and the slot; an ambiguous device is
rejected. NanoKVM, NanoKVM Pro and NanoKVM Go use 128 MiB read-only A/B slots
(SquashFS or EROFS); new userdata is f2fs and existing ext4 or f2fs userdata is
kept. NanoKVM Go and PicoKVM pass only `rauc.slot` from U-Boot, so their SD cards
are recognized by the device-tree machine, the image's disk ID and the exact
offsets. The Go uses the Pro SD offsets; PicoKVM has 256 MiB slots from sector
294912. NanoKVM cards with the former 32 MiB loader remain valid upgrade targets.

`onekvm-storage-links.service` runs `storage-links` early in boot. It creates
the `/dev` aliases for the boot partition and the slots, and on NanoKVM Pro
mounts the boot FAT on `/boot`. It does not run on NFS roots.

`build-image.py` assembles the compact SD carrier images and the eMMC image at
build time. Firstboot later turns an SD carrier into the full four-partition
layout. The Pro eMMC image uses kernel command-line partitions and keeps the
vendor bootloader prefix and raw A/B boot ranges. The NanoKVM Go and PicoKVM
images already have the installed boot partition and root A at its installed
offset, but hold only the used part of the boot FAT; the PicoKVM loaders sit
between the MBR and the boot partition. Their firstboot adds slot B and userdata
without moving either, using `carrier-expand.sh`. Every
image ends with a 512-byte trailer holding its profile and SHA-256; check it
before choosing an SD or eMMC writer.

The default v1 trailer describes a plain filesystem. Use `--verity` for a
root image that already contains its SHA-256 tree and FEC. The builder checks
the full size against the filesystem header and slot capacity and emits a v2
trailer. A v2 reader must preserve the entire root extent, including padding
to 4096 bytes, all hash levels (128 digests per block) and two parity blocks
per group of up to 253 data and hash blocks. Older v1 readers reject v2.

During firstboot, init passes the full byte count from the matching boot
descriptor as `ONEKVM_VERITY_BYTES` to `onekvm_carrier_copy_root_b`. Without
this variable the function derives the v1 length from the filesystem header.

| Profile | Trailer ID | Machine |
| --- | --- | --- |
| `nanokvm` | 1 | `onekvm-nanokvm` |
| `pro-sd` | 2 | `onekvm-nanokvm-pro` |
| `pro-emmc` | 3 | `onekvm-nanokvm-pro` |
| `go-sd` | 4 | `onekvm-nanokvm-go` |
| `picokvm-sd` | 5 | `onekvm-picokvm` |

`carrier-expand.sh` is that firstboot step for the NanoKVM Go and PicoKVM
images. It grows p2 to its slot and adds root B and userdata in one partition
table write, without wiping any signature, so userdata kept at its offset
survives a rewrite of the card. It then copies root A to root B and compares
both copies read back from the card. It only reads root A and the boot
partition, so every step can run again after a power loss. Board init scripts
source it after `storage-layout.sh`; it needs only BusyBox `hexdump`, `dd`,
`sed` and `sha256sum`, and util-linux `sfdisk` and `partx`.

Run `sh test-storage-layout.sh`, `python3 test-build-image.py` and
`python3 test-carrier-expand.py` after a change.
