# Zero-Hardware Host/Protocol Bit-Perfect Verification (`parsedump` & Virtual Silicon FSM)

When refactoring Klipper host modules (`klippy/extras/**`) or adding a new bus transport variant (such as `I2C` or `SPI` alongside parallel `GPIO`) without immediate access to physical target hardware, upstream maintainers require mathematical proof of **zero regression on existing configurations** and **protocol-level equivalence on the new transport**.

Apply the following five-layer offline verification gate before submitting or updating a Pull Request.

---

## Layer 1 — Per-Commit Bisectability & Dual Python 2.7 / 3 Syntax Gate

Multi-commit PRs (for example, Commit 1 refactoring a shared `DisplayBase` class and Commit 2 adding a new bus subclass) must remain cleanly bisect-safe at every intermediate commit, and must pass Klipper CI's **legacy Python 2.7 (`python2-env`)** as well as Python 3 (`python-env`) checks:

1. Checkout each commit `HEAD~k` in an isolated worktree or clone.
2. Run `./scripts/check_whitespace.py` on every modified file (`<= 80` columns, Unix LF `\n` only, zero trailing whitespace).
3. Assert Python 2.7 compatibility across `klippy/`:
   - Include `# -*- coding: utf-8 -*-` on line 1 whenever any non-ASCII byte exists in comments or literals (PEP-263).
   - Avoid `typing` imports, PEP-484/PEP-526 type annotations (`x: float`, `-> float`), f-strings, `list.clear()` (use `del lst[:]`), and integer `/` division without explicit `float` operands; inherit from `(object)` when using `__slots__`.
4. Execute `klippy/klippy.py --import-test` on every individual commit.

---

## Layer 2 — Subclass Contract & Exhaustive Byte/LUT Equivalence

When refactoring duplicate drivers into a base class (`DisplayBase`, sensor bus base, etc.):

1. Load both the baseline revision (`git show origin/master:<path>`) and `HEAD` in memory so the working tree stays clean.
2. Assert the exact subclass method override contract (for example, subclasses override only `["__init__", "send"]`).
3. When replacing precomputed lookup tables (LUTs) with inline bitwise encoders, iterate exhaustively over all `256` input byte values (`0x00..0xFF`) across all control modes (`is_data in (False, True)`) and assert `100.0%` (`variance = 0.0`) byte-for-byte output equality.

---

## Layer 3 — Offline Dictionary Serial Dump & `0-Diff` Baseline Regression

Klipper's batch file-output mode (`klippy.py <printer.cfg> -i <test.gcode> -o <serial.bin> -v -d <mcu.dict>`) runs the real `klippy` reactor, G-code parser, `configfile`, kinematics, menu/display renderer, and C `chelper` packer against an actual compiled MCU data dictionary (`atmega2560.dict`, `stm32f103.dict`, `linuxprocess.dict`, etc.) and writes raw binary MCU serial frames to `<serial.bin>`.

1. Generate baseline `<name>_base.bin` files on `origin/master` across real `config/*.cfg` printer definitions covering every existing variant touched by the refactor.
2. Generate `<name>_new.bin` files on the refactored commit using identical `.cfg`, `.gcode`, and `.dict` inputs.
3. Run `verify-serial-dump` with `--baseline-bin` and `--cmd-filter` (for example `^(hd44780_|spi_|i2c_)`) to decode both streams via `msgproto.MessageParser` (equivalent to `klippy/parsedump.py`) and assert **`0` command diffs** and identical SHA-256 digests:
   ```bash
   uv run .agents/skills/klipper-mcu-emulation-forensics/scripts/klipper_hil_cli.py verify-serial-dump \
     --dict /tmp/klipper_dicts/atmega2560.dict \
     --serial-bin /tmp/klipper_new/gt2560_lcd.bin \
     --baseline-bin /tmp/klipper_base/gt2560_lcd.bin \
     --cmd-filter "^(hd44780_|spi_)" \
     --sim hd44780 \
     --limit 100000 \
     --output /tmp/verify_gt2560_lcd.json
   ```

---

## Layer 4 — Raw `msgproto` Wire Framing, CRC-16 & `MESSAGE_MAX <= 64` Gate

High-level mocks can miss MCU transport packet overflows when a bus expander inflates payload length (for example, PCF8574 I2C expanding 1 LCD character into 6 I2C nibble-strobe bytes: `16 chars * 6 = 96 bytes > MESSAGE_MAX [64]`).

`verify-serial-dump` walks the raw binary `-o <serial.bin>` stream frame-by-frame through `msgproto.MessageParser.check_packet()`:

- Verifies every serial block satisfies `0 < block_len <= 64` (`MESSAGE_MAX = 64` bytes) with valid CRC-16 framing.
- Records packet count, minimum/maximum/mean block length, and **frame length variance**.
- Verifies bus-specific chunk ceilings (for example, chunking PCF8574 transfers to `<= 6` characters = `36` bytes per `i2c_write_noack` / `i2c_transfer` call).

---

## Layer 5 — Edge-Triggered Setup/Hold Bus Decoders & Virtual Target Silicon FSM

To prove a new transport (`hd44780_i2c`, `spi`, etc.) drives external peripheral silicon identically to an upstream reference transport (`hd44780` parallel GPIO):

1. **Enforce Digital Setup & Hold Timing Invariants in the Bus Decoder**:
   - Control and data lines (`RS`, `RW`, `D7..D4`) must already be stable **before** the strobe/clock edge rises (`E: 0 -> 1` setup check) and must remain unchanged **while** the strobe falls (`E: 1 -> 0` hold check, when real silicon latches data).
   - Invariant pins (such as `RW == 0` write-only and `Backlight == 1`) must hold on every transmitted expander byte.
2. **Replay Across Cold-Boot, Warm-Restart & Misaligned-Nibble Silicon States**:
   - Cold power-on (`8-bit` mode),
   - Warm MCU soft-restart (`4-bit` mode already active),
   - Interrupted warm restart (`4-bit` mode with a half-latched stray high nibble — verifying the `0x33, 0x33, 0x32` reset sequence re-synchronizes nibble alignment).
3. **Assert Cross-Bus Target Memory Equivalence**:
   - Pass `--baseline-bin <parallel_ref.bin> --serial-bin <new_i2c.bin> --sim hd44780` to `verify-serial-dump`. Even though the wire protocols differ completely (`hd44780_send_cmds`/`data` vs `i2c_transfer`), both decoded streams drive independent `VirtualHD44780U` instances and must produce **100% identical DDRAM, CGRAM, display-control flags, and executed controller byte logs**.
   - **Host Wall-Clock & `serialqueue.c` `MIN_BACKGROUND_DELTA` Drain Guard**:
     1. Klipper's default `_default_16x4` status screen formats `estimated_print_time(reactor.monotonic())` as `MM:SS`, and `~fan~` uses a 2-frame animated CGRAM icon indexed by `int(eventtime) & 1` wall-clock parity. Attach a deterministic `[display_data]` `display_group` using static CGRAM glyphs (`~extruder~`, `~bed~`, `~feedrate~`, `~degrees~`) without wall-clock `monotonic()` fields when comparing cross-bus runs.
     2. Display drivers transmit with `reqclock = BACKGROUND_PRIORITY_CLOCK` (`0x7fffffff00000000`), and `PrinterLCD.screen_update_timer` runs on host `reactor.monotonic()` (`REDRAW_MIN_TIME = 0.100 s`). Furthermore, in `klippy/chelper/serialqueue.c` (`check_send_command`), once `sq->ready_bytes < MESSAGE_PAYLOAD_MAX` (`59` bytes), the final partial `< 64`-byte `BACKGROUND_PRIORITY_CLOCK` block waits for a **`MIN_BACKGROUND_DELTA` (`0.100 s` real wall-clock)** `pollreactor` timer before flushing to `-o <serial.bin>`. Passing a static `-i test.gcode` file hits `EOF` and calls `serialqueue_exit()` in `< 50 ms` before that final partial block drains! Feed G-code over **`-i /dev/stdin`** via `subprocess.Popen`, wait until `<serial.bin>` becomes non-empty (`finalize_config` emitted at `klippy:ready`), write G-code commands, and sleep `~0.35–0.40 s` (`> REDRAW_MIN_TIME + MIN_BACKGROUND_DELTA`) before `stdin.close()` so `screen_update_event` and `serialqueue.c` flush 100% of background packets cleanly across parallel, SPI, and I2C.

---

## Maintainer Disclosure Template

When physical hardware re-testing is unavailable after a review refactor, disclose that fact transparently in the PR comment together with the deterministic equivalence evidence:

> Note on testing: I do not currently have the physical `<device>` panel wired up to re-test this refactored revision on hardware. To verify behavior, I ran `klippy` end-to-end dictionary/serial-dump comparisons (`parsedump.py` against `master`) confirming bit-for-bit identical MCU command streams (`0` diffs, `MESSAGE_MAX <= 64` verified) across existing `<legacy_variants>` configs, and replayed the new `<new_variant>` bus stream through a setup/hold-checked `<controller>` state-machine simulator confirming identical register/RAM state against `<reference_variant>`.
