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
vendor bootloader prefix and raw A/B boot ranges. The PicoKVM image already has
the installed boot partition and root A at its installed offset, but holds only
the used part of the boot FAT; its loaders sit between the MBR and the boot
partition. Its firstboot adds slot B and userdata without moving either. Every
image ends with a 512-byte trailer holding its profile and SHA-256; check it
before choosing an SD or eMMC writer.

| Profile | Trailer ID | Machine |
| --- | --- | --- |
| `nanokvm` | 1 | `onekvm-nanokvm` |
| `pro-sd` | 2 | `onekvm-nanokvm-pro` |
| `pro-emmc` | 3 | `onekvm-nanokvm-pro` |
| `picokvm-sd` | 5 | `onekvm-picokvm` |

Run `sh test-storage-layout.sh` and `python3 test-build-image.py` after a change.
