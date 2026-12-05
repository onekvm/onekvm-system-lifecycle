# Capture chip initialization

`onekvm-capture-chip-init.service` runs the executable hooks in
`/usr/libexec/onekvm/capture-chip-init.d/` in filename order before the capture
modules and Core start. Machine and capture packages install the hooks:
firmware updates use the `10-` prefix and chip information uses `20-`. A failed
hook stops the remaining hooks and leaves capture unavailable; Core still
starts.

The service runs only while Core is not running (`ExecCondition`), so a
package installation during a stream defers chip access until Core next starts.
The unit also orders itself against NanoKVM units
(`onekvm-machine-nanokvm-detect.service`,
`onekvm-video-soph-mmf-modules.service`); on other machines those units do not
exist and the ordering has no effect.

`test-capture-chip-init.sh` checks the hook order, failure handling and the
Core condition.
