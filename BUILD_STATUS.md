# Build status (2026-12-05)

- Android project files generated: yes
- User-provided `pydtcpip-master.zip` and `m2ts-encoder-plugin-main.zip` used: yes
- Python syntax check: passed for all 57 Python files in the bundled pydtcpip tree and Android bridge
- Android Gradle build: not run
- APK generated: no
- APK install / launch test: not run
- Sony SOG06 / Android 14 test: not run
- Panasonic TZ-BT9000BW discovery / recording receive test: not run

## Build blockers / compatibility risks

1. The current execution environment has Java 21 but no Android SDK, no Gradle executable, no `ANDROID_HOME`/`ANDROID_SDK_ROOT`, and outbound DNS/network access is unavailable. Android build tools cannot be installed from this environment.
2. Chaquopy 17.2 supports CPython 3.13 and Android ARM64, but the current public Android wheel indexes we checked do not expose CPython 3.13 ARM64 wheels meeting pydtcpip's declared minimums `aiohttp>=3.14.5` and `cryptography>=50.0.2`. The Gradle file uses `aiohttp==3.14.0` and `cryptography==43.0.1` as provisional wheel candidates only. These are below the upstream minimums and must not be treated as validated production dependencies.
3. The Android UI currently implements core discovery, folder browsing, multi-select, save queue, Stream receive, cancellation marker, TS verification, sidecar, saved-file scan, CSV and log export. Windows tabbed browsing, full list sorting/filtering, pre-save VLC-style preview and all UI parity remain unfinished.
4. The generic Panasonic CATV profile matching TZ-BT9000BW and its actual Resource selection must be verified against the device. No hardware test has been performed.

This is a development source bundle, not an APK and not a tested release. Do not install or distribute it as a finished app.
