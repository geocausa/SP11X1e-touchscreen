# Native HEAT pen review, 28 December 2026

The review combines the 70 commits ending at 6edcc12b15794ee72c0f4322812d5bc273e9cdaa with main at e19481195ddebf5e532015af1d29827b934a3475. Production finger sources, boot files and installation scripts are unchanged. This is an experimental build, with no automatic deployment.

- All 310 offline tests passed on ARM64 Linux with Python 3.13.18. Python 3.12 lacks math.fma.
- Two new tests exercise staging without a profile and refusal of an unrecognized processor file.
- Both the plain and locally tuned variants compiled and linked against Ubuntu 7.0.0-56-generic ARM64 headers with W=1. The build reported different compiler package revisions and a pahole version mismatch. This is a compatibility build, not an installed Surface kernel.
- No Windows DLL, generated tuning data, binary module or raw capture is included.

Before release, build against the exact running Surface kernel and keep the known working finger driver available for recovery. On the target, verify baseline finger multitouch, hover, tip contact, pressure range, tilt, barrel and eraser transitions, simultaneous finger and pen behavior, palm suppression, lift, suspend and resume. Confirm there are no stuck contacts or tools. Record the kernel version, hardware model and results without publishing captures. Physical strokes and recovery have not been verified.

