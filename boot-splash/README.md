# OneKVM boot splash

The three systemd units advance the boot bar at the root system's early,
sysinit and basic checkpoints. Pro, Go and PicoKVM use the same units and
embedded log font. Pro and Go also use the same RGB565 captions and logo
artwork. PicoKVM builds its own artwork from the shared logo.

The OpenEmbedded board recipes compile their machine's renderer using the
shared headers and install the units. The checked-in headers are build inputs.

Run `python3 boot-splash/generate-assets.py` to regenerate the Pro and Go
artwork, or `python3 boot-splash/generate-log-font.py` to regenerate the log
font. These tools use Pillow, DejaVu Sans, DejaVu Sans Mono and Noto Sans CJK.
To generate a board's U-Boot header, run its own `boot-splash/generate-assets.py`
with `--uboot-header PATH`.

Run `sh boot-splash/test-boot-progress.sh` to check the systemd units. The
board repositories' `make test` checks their renderer and boot stages.
Set `ONEKVM_BOOT_SPLASH_DIR` to this directory when working outside the
standard workspace layout.
