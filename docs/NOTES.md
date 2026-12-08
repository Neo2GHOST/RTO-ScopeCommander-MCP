# Technical notes — RTO1024 MCP

Findings from development and live testing on 2026-11-13 (firmware 1.47.2.10, options B1, B102).

## 1. Transport

- Raw TCP socket, port 5025, commands terminated with `\n`. VXI-11 (port 111) also answers;
  HiSLIP (4880) is closed.
- **Unknown / invalid queries produce no response at all** → the client times out. Therefore every
  timeout is followed by a reconnect and `SYST:ERR:ALL?` to report the real cause (`-113 Undefined header` etc.).
- After every write the server reads `SYST:ERR:ALL?`; `0,"No error"` = OK.
- Binary blocks: IEEE 488.2 definite length `#<n><len><data>\n`. Blocks > 1 MB are read into a
  preallocated buffer with `recv_into` (800 MB in ~10 s, ≈ 80 MB/s).
- Data formats: analog `FORM REAL,32` (+ `FORM:BORD LSBF`, default) gives volts directly;
  digital `FORM INT,8` gives 0/1 bytes. `FORM UINT,8` is invalid on this firmware.

## 2. SCPI commands verified on this instrument

| Purpose | Command | Notes |
|---|---|---|
| Run state | `STAT:OPER:COND?` | bit 16 = acquisition running, bit 8 = waiting for trigger. `RUN?`/`ACQ:STAT?`/`ACQ:CURR?` do not exist |
| Single / run / stop | `SING`, `RUN`, `STOP`, `TRIG:FORC` | |
| Waveform header | `CHAN<n>:DATA:HEAD?` / `DIG<m>:DATA:HEAD?` | `xstart,xstop,samples,values_per_sample` |
| Waveform data | `CHAN<n>:DATA?`, `DIG<m>:DATA?` | |
| Partial export | `EXP:WAV:SCOP MAN`, `EXP:WAV:STAR`, `EXP:WAV:STOP` | ~~works~~ re-tested 2026-11-14: `SCOPe` takes `WFM` only, the rest are `-113`. Getting a deep record out needs the export file — §8 below |
| Timebase | `TIM:SCAL`, `TIM:POS`, `TIM:REF`, `TIM:RANG?` | `TIM:HOR:POS` does not exist |
| Acquisition | `ACQ:SRAT`, `ACQ:POIN`, `ACQ:RES?`, `ACQ:POIN:AUTO RES/RECL` | |
| Trigger | `TRIG1:SOUR`, `TRIG1:TYPE`, `TRIG1:LEV<n>` (n = source index 1–4, 5 = EXT), `TRIG1:EDGE:SLOP`, `TRIG:MODE` | |
| Measurements | `MEAS<n>:MAIN <type>`, `MEAS<n>:SOUR C1W1`, `MEAS<n> ON`, `MEAS<n>:RES:ACT?` | invalid result → no value, error -120 |
| Digital channels | `BUS<b>:PAR:BIT<m>:STAT ON` enables Dm (parallel bus). `DIG<m>:DISP?`, `DIG<m>:THR`, `DIG<m>:TECH`, `DIG<m>:HYST`, `DIG<m>:LAB` | `DIG<m>:DISP ON` and `BUS<b>:TYPE PAR` give errors — use the BIT command |
| Screenshot | `HCOP:DEST 'MMEM'`, `HCOP:DEV:LANG PNG`, `MMEM:NAME 'C:\Temp\x.png'`, `HCOP:IMM;*OPC?`, `MMEM:DATA? '<file>'`, `MMEM:DEL` | `HCOP:DATA?` does not exist; scope `D:` drive does not exist |
| Display | `SYST:DISP:UPD ON` | default OFF in remote → blank screen |
| Go to local | `&GTL` (raw socket) | accepted without error |

## 3. Hazards — commands that caused problems

On 2026-11-13 the following happened during exploration:

1. Popup dialogs appeared on the scope screen (some were simply the normal "Remote Mode — Local / View"
   screen, caused by display updates being off).
2. Finally SCPI stopped answering completely (connections accepted, no replies, VXI-11 device clear
   did not help). The scope software had to be restarted; a "component environment app" hung.

Commands sent around that time (suspects):
- `ACQ:POIN:MAX 1000000000` / other `ACQ:POIN:MAX` changes (memory reorganisation),
- `TIM:ROLL:ENAB OFF` at 1 s/div,
- `HCOP:IMM` (screenshot) while a long acquisition was still running / not triggered.

**Rules adopted in the code:**
- Never touch `ACQ:POIN:MAX` or `TIM:ROLL:ENAB`.
- During a long capture no other command is allowed (server-side lock).
- Force-trigger only while bit 8 (waiting for trigger) is set.

### Probable cause (added 2026-11-14)

What the 13.11 events have in common is a command that makes the instrument do heavy
synchronous work while it is already busy: `ACQ:POIN:MAX` reallocates the acquisition
memory, `TIM:ROLL:ENAB` starts the roll engine over it, `HCOP:IMM` and the display-update
settings open dialogs and redraw, and `*RCL` reloads the whole setup. In each case the
symptom was the same and it is the one in item 2 above: the socket stayed open, the LXI web
service stayed up, even a VXI-11 device clear got nothing, and a front-panel software
restart returned a normal `*IDN?` with every setting intact — including a hung "component
environment app", which is the GUI/SCPI service, not the acquisition. So treat the cause as
**the instrument's command/GUI layer being blocked while it does that work**, not anything
about the signal path or the network.

The read side reaches the same blocking by two routes, learned since:
`EXPort:WAVeform:SAVE` holds the SCPI engine silent for its whole write (22 s measured for
3.0e7 points — see §8), and a deep `:CHANnel:DATA?` never answers at all past ~16 MB, so
abandoning one leaves a transfer the instrument was in the middle of serving with no client.
Neither has been seen to hang the instrument on 14.11, but both are avoidable at no cost:
send nothing until SAVE returns, and read deep records through the file path instead of
giving up on a live block.

Do not conflate a hang with the deep-read ceiling — they need different responses:

* **The ceiling** is a steady property of this firmware: on 2026-11-14, a `CHAN4:DATA?` for
  a stopped 3.0e7-point record returned 0 bytes in 20 s both before and after a software
  restart (before on `192.168.1.61`, after on `192.168.1.60`), while the same record
  came back through `MMEM:DATA?` in 1.0 s (§8). Restarting does not help and nothing is
  wrong with the record.
* **The hang** is the engine answering nothing, small commands included. Recover with the
  front-panel software restart, then re-read what §2 lists as verified on this instrument —
  `*IDN?`, channel states/scales/couplings, `PROBe?`/`PROBe:SELF?`, trigger source and
  level, `ACQ:POIN:AUTO` — and expect the LAN address to have moved (§10).

Unexplained, and worth knowing rather than pretending otherwise: why 120 MB live blocks
worked on 13.11 and never again on 14.11, and why the address changed at the restart.

## 4. Acquisition behaviour

- After `SING` the scope first **arms** for ~3 s (bit 16 set, bit 8 not yet set). A `TRIG:FORC` sent
  in this phase is ignored. The capture code waits for bit 8 and then forces once per second.
- Long records work without roll mode: `ACQ:POIN:AUTO RECL`, `TIM:SCAL <dur/10>`, `ACQ:POIN <N>`.
  Verified: 60 s / 200 Msa (3.33 MSa/s) analog, finished 60 s after trigger.
- Memory limits: 200 Msa with 1–2 analog channels; 100 Msa with 3–4 (setting 200 M is clamped).
- **Digital data at 200 Msa is decimated to 10 Msa** (header claims 200 M, data block has 10 M).
  Up to 100 Msa digital data is full-length → long captures with digital channels are limited to 100 Msa.
- Digital `DIG<m>:DATA?` returns only as many samples as were acquired while the channel was on; a
  channel enabled after the acquisition returns short/zero data → re-acquire.
- Default user state (after restart): `ACQ:POIN:AUTO RES`, 4 ms/div, 25 MSa/s, 1 Mpts, ref 6 %,
  CH1+CH2 on. In RES mode `ACQ:POIN` cannot be set (error -200) → restore via `ACQ:SRAT`.

- **Armed without trigger → empty buffer:** in NORMAL trigger mode with a trigger that never fires,
  `CHAN<n>:DATA:HEAD?` still reports the record length but `CHAN<n>:DATA?` returns just `0` (no block),
  and `MEAS<n>:RES:ACT?` gives error -120 (sometimes `0` right after switching the measurement).
  The server turns this into a clear "no waveform data … trigger: …" error / `reliable: false`.
- The waiting-for-trigger bit (8) appears only after a ~3 s arming phase following any re-arm (RUN,
  failed data read, settings change) → staleness check ORs 6 samples over 0.5 s and additionally
  warns whenever the scope runs in NORMAL trigger mode.
- After a long capture the stored waveform stays the big record (e.g. 100 Msa) until the next
  acquisition, even though settings were restored.

## 5. Analysis algorithms

- Analog edge detection: levels from 2nd/98th percentile (subsampled to ≤ 2 M points), threshold at
  mid level with ±10 % hysteresis; chunked (8 M samples) so 200 M-sample records use bounded RAM.
- Frequency = (rising edges − 1) / time between first and last rising edge.
- Duty cycle / high % = fraction of samples in high state.
- Decimation for the chat: min and max of each bucket (spikes stay visible).

## 6. Troubleshooting

| Symptom | Cause / action |
|---|---|
| Scope screen blank, "Remote Mode" + Local/View | Normal remote mode with display update off. Server now sends `SYST:DISP:UPD ON`; press View/Local or `go_local` |
| All tools time out, `*IDN?` gets no answer, TCP connect works | SCPI engine hung. Close any dialog on the scope; if none, restart the scope software / power-cycle. Before blaming the engine, check the address — the instrument answers on another one after some restarts (§10) |
| "Long capture … is in progress" | Expected during `start_long_capture`; use `capture_status` / `cancel_capture` |
| `get_digital` error "returned X of N samples" | Acquire again after enabling channels |
| `measure` value `null` / `reliable: false` | No fresh acquisition (trigger not firing in NORMAL mode) or signal doesn't fit the measurement → `acquire_first=true` or fix the trigger |
| `get_waveform` "no waveform data available" | Same cause (scope armed, buffer empty) → `acquire_first=true` |
| `get_waveform` on a record of ~5e6 points or more returns nothing, or fails after ~120 s with `-200,"Execution error"` | The data port does not serve blocks above ~16 MB. Take the record through `start_long_capture` / `analyze_capture_file`; `get_waveform` itself is still live-only — §8 and §9 |
| AI client shows only "Error executing tool X" | Old server version; all tools now return the real error text (`_readable_errors` wrapper in `server.py`) |
| Tools missing in AI client | Reload VS Code window; check `%USERPROFILE%\.abacusai\mcp.json` and that `python -m rto_mcp` starts |

## 7. Test harness

Quick end-to-end test through the real MCP protocol (spawns the server over stdio):

```python
import asyncio, sys
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

async def main():
    p = StdioServerParameters(command=sys.executable, args=["-m", "rto_mcp"])
    async with stdio_client(p) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            print([t.name for t in (await s.list_tools()).tools])
            res = await s.call_tool("get_status", {})
            print(res.content[0].text[:2000])
asyncio.run(main())
```

Verified on 2026-11-13: all tools including screenshot, measure, digital readout, 5 s and 60 s
long captures (CH1+CH2+D0–D3), `analyze_capture_file` window + CSV export, settings restore in both
RES and RECL modes, display-update fix, `go_local`.

## 8. Deep records: the data port stops serving them (measured 2026-11-14, same firmware)

A stopped record is not handed over by `:CHANnel:DATA?` however big it is. Draining
`SYST:ERR:ALL?` before each measurement (an abandoned read leaves its own error in the
queue and the *next* command gets blamed for it - a `-200` came back attached to a later
`STOP`):

| points | REAL,32 block | `CHAN4:DATA?` |
|---|---|---|
| 1.0e5 | 0.4 MB | 7 ms, 55 MB/s |
| 1.0e6 | 4 MB | 0.07 s, 57 MB/s |
| 2.0e6 | 8 MB | 0.13 s, 60 MB/s |
| 5.0e6 | 20 MB | first byte never arrives - 30 s nothing, 240 s nothing, then `-200,"Execution error"` |
| 3.0e7 | 120 MB | same |

Not the display, and not anything I can pin on the link. Turning the display update off
(the remote default) changes nothing, and the records of 13.11 crossed 120 MB live with it
ON; enabling jumbo frames on this PC's 10 GbE adapter changed nothing either, in tests on
2026-11-13. The instrument's own side of the link cannot be read on this firmware —
`SYST:COMM:ETH:MTU?` and `SYST:COMM:LAN:IPAD?` are both `-113` — so the network could not
be separated from the instrument's data server, only excluded as far as the PC side goes.
Something in that data server changed between 13.11 and 14.11; the scope was restarted in
between and the behaviour did not come back after it.

Partial reads are not a way round it. `TRAC:DATA?`, `WAV:MODE?`, `WAV:POIN?`,
`DATa:STARt` and `DATa:STOP` all answer `-113,"Undefined header"`, although four of them
appear in `SYST:HELP:HEADers?` - that tree describes the RTO family, not this build, which
restates §1's rule: a header in the help tree is not a command on this box, and every probe
has to be paired with `SYST:ERR:ALL?`. §2's row "Partial export `EXP:WAV:SCOP MAN/STAR/STOP`
works" does not reproduce on 2026-11-14: `SCOPe` accepts only `WFM` (`MAN`, `RANGe`,
`RECOrd`, `SCREen`, `ZOOM`, `ALL` all give `-113`), and `STARt`/`STOP` are accepted but
ignored while `SCOPe` is `WFM` - they are seconds of the record, not point indices.

What the instrument will do is write the trace to its own disk and serve that file, which
is faster than the live path ever was. Verified sequence for a deep record:

```
FORM REAL,32
EXPort:WAVeform:SOURce C4W1              # C<n>W1 is the only source form accepted
EXPort:WAVeform:SCOPe WFM
EXPort:WAVeform:RAW ON                   # raw little-endian float32, no scaling records
EXPort:WAVeform:TYPE BINary
EXPort:WAVeform:NAME "C:\Temp\rto_mcp_x"
EXPort:WAVeform:SAVE                     # synchronous: 22 s for 3.0e7 points, and the SCPI
                                         # engine answers NOTHING during that window
MMEM:DATA? "C:\Temp\rto_mcp_x.Wfm.bin"   # 120,000,132 B in 1.0 s, ~122 MB/s
MMEM:DELete "C:\Temp\rto_mcp_x.Wfm.bin"  # and the .bin sidecar
```

The `.Wfm.bin` file: bytes 0-3 are the item size (`u32 LE`, 4) and bytes 4-7 the sample
count (`u32 LE`); then ASCII header lines ending `EndOfHeader`; then the samples. The header
is not a fixed length - 132 B after a 16 MB block, 136 B after a 120 MB one - so the offset
must be computed as `len(file) - count*item`, never a constant. The `.bin` sidecar holds
display settings only (time/div, V/div); units still come from `DATA:HEAD?` and the
channel's scale.

Both paths measure the same waveform. Same stopped record, 2.0e6 points, live against
export: min and max identical, mean differs by 15 uA on a 68.5 mA mean (2.2e-4 relative),
RMS by 2e-8 relative; individual samples differ by LSB rounding only.
Separate helper scripts (not part of this repository) were used for that comparison, for the
table above and for the export subsystem. Both addresses in §10 reach the same instrument, so the probe can be run
against whichever one answers.

## 9. Which tools are right today (updated 2026-11-14)

Done: `RTO.fetch_analog_values()` (instrument.py) reads live up to `LIVE_READ_MAX = 2_000_000` points
and through the export file above it (`EXPORT_WAIT_S = 300`, files in `C:\Temp` deleted in a `finally`,
checks of item size, count and non-finite values). `fetch_analog()` (so `get_waveform`) and
`CaptureManager` both use it; `read_path` is reported in the meta/sidecar. `max_samples` in
`fetch_analog` is only a PC memory guard.

Digital channels are NOT read through the export (§11): live `DIG<m>:DATA?` with `FORM REAL,32` works
for 1e7 and 3e7 points. Export of a digital source returns garbage.

Verified on the instrument: `get_waveform` on CH1/CH2 of a stopped 1e7-point record -> `read_path: "export file"`
in ~9 s, statistics equal to the long-capture results; `get_digital` D2/D14 of the same record 2.7 s,
frequencies equal to CH1/CH2 (15.86 / 71.62 Hz); `scpi_write("ACQ:POIN:MAX ...")` is refused.
Not tested: a 3.0e7-point record via `get_waveform`.

`scpi_write`/`scpi_query` refuse `ACQ:POIN:MAX`, `TIM:ROLL`, `EXPort:WAVeform:SAVE`, `HCOP:IMM`;
`screenshot` refuses while the scope waits for a trigger.

## 10. The instrument's address is not a fixed property of this bench (2026-11-14)

At 11:2x the scope answered on `192.168.1.61:5025`. After a software restart at about
11:35 the same instrument answers on `192.168.1.60:5025` and `192.168.1.61` times out,
while `Get-NetIPAddress` shows this PC has no interface on that subnet at all (it is on two
other subnets through its SFP+ and 1GbE ports). Nothing else moved:
trigger source and level, channel scales, probe factors and couplings were all restored by
the restart and matched the settings table in the measurement project afterwards.

Before debugging an MCP timeout, ask the instrument rather than the config:

```
python -c "import socket; s=socket.create_connection(('192.168.1.60',5025),timeout=5); s.settimeout(5); s.sendall(b'*IDN?\n'); print(s.recv(200))"
```

and try the other address the same way. There is no SCPI way to ask which address it thinks
it has — `SYST:COMM:LAN:IPAD?` is `-113` on this firmware — so if both fail, read the IO
screen on the front panel. The server takes its host only from `RTO_HOST` in the MCP
client's configuration, and the client has to be reloaded for a change there to take effect.
Other scripts that talk to the scope directly hold their own copy of the address and have to
be changed too if it moves again.

## 11. Digital channels: what was wrong and the fix (2026-11-14)

Test setup: D2 carries the CH1 signal, D14 the CH2 signal.

1. `FORM INT,8` on `DIG<m>:DATA?` returns garbage (values like 27/26/0/-1, correlation with the analog signal ~0). Use
   `FORM REAL,32`: values 0.0/1.0, correlation 0.998 with the analog channel. Unlike analog, 40-120 MB
   live blocks of digital data were served without problems.
2. `DIG<m>:DATA:HEAD?` sent BEFORE `DIG<m>:DATA?` makes the data come back all zeros. Read the header after the data.
3. `EXPort:WAVeform:SOURce D2` is accepted (digital channel on, record present), but the exported file
   contains garbage (same pattern as INT,8). Do not use export for digital. `EXPort:WAVeform:TYPE` does not exist.
4. A stale `-200` from an earlier abandoned read stayed in the error queue and failed the first command of
   the next capture; `CaptureManager._run` now drains `SYST:ERR:ALL?` first.

Verified end to end (CaptureManager, 4 analog channels read via export, digital live), D2 vs CH1 and
D14 vs CH2 agreement of thresholded analog (1.65 V) and digital 99.6-99.9 %, equal edge counts:
20 s/0.5 MS/s 4 analog; 20 s/0.5 MS/s CH1+2+D2+D14; 30 s/1 MS/s 4 analog; 30 s/1 MS/s 4 analog + D2,D14
(132 s); 20 s/1 MS/s 4 analog + D2,D14 (90 s); 30 s/0.5 MS/s 4 analog + D0,D1,D2,D14 (86 s); 20 s/1 MS/s CH1+2+D2+D14 (56 s).

## 12. Hangs found while testing through MCP (2026-11-14)

- `DIG<m>:DATA?` of a digital channel whose `BUS1:PAR:BIT<m>:STAT` is OFF gets no reply (-400 after the
  120 s timeout) and a client killed in that state left the SCPI engine silent for several minutes.
  `fetch_digital` now checks the bit state (and refuses while the scope runs) before sending it.
- `TRIG:FORC` sent during the ~3 s arming of a long record gives -200 "Option not available".
  `RTO.single()` (used by `acquire_first`) now follows the capture.py sequence: force only once bit 8
  is set, and allow `range*1.5+30 s` for the record.
- Verified: 20 s / 0.5 MS/s record, `get_waveform(acquire_first=True)` -> export file read, D2 read afterwards
  (15.74 Hz on both). The forced-trigger branch on a long record was not exercised.
