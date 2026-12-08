# RTO ScopeCommander MCP — AI control of Rohde & Schwarz RTO oscilloscopes

<p align="center">
  <img src="docs/images/rs-rto1024.jpg" alt="Rohde & Schwarz RTO1024 oscilloscope (2 GHz, 10 GSa/s) with probes on CH1–CH3" width="720">
</p>

<p align="center"><sub>Rohde & Schwarz RTO1024 oscilloscope (2 GHz, 10 GSa/s) with probes on CH1–CH3 — the instrument this server was developed and tested on. Photo: Neo2GHOST.</sub></p>

**RTO ScopeCommander** is a [Model Context Protocol (MCP)](https://modelcontextprotocol.io) server that lets an AI
assistant (Claude Code, Claude Desktop, Cline, Abacus.AI or any other MCP client) operate a **Rohde & Schwarz RTO1024**
digital oscilloscope over the LAN, exactly like an engineer at the front panel, only scripted and repeatable.

What the AI can do with it:

- **Set up the scope**: channels (scale, offset, coupling, probe factor, bandwidth), timebase, trigger, autoset.
- **Acquire**: run / stop / single / force trigger, with status polling so a waiting trigger never blocks the client.
- **Read data**: analog waveforms of CH1–CH4 and the 16 digital MSO channels D0–D15, with statistics returned to the
  AI and full data saved to files.
- **Measure**: the scope's own automatic measurements (frequency, amplitude, RMS, rise time, …) and screenshots.
- **Long captures**: record several channels for seconds to minutes straight to disk (`start_long_capture` →
  `capture_status` → `analyze_capture_file`); only summaries come back into the AI's context.
- **Raw SCPI**: `scpi_query` / `scpi_write` for everything else, with a block list of commands that are known to hang
  the instrument or open blocking dialogs.

The server was hardened against real firmware quirks found during development (SCPI hangs, the ceiling for deep live
data blocks, digital-channel data formats, changing IP address after a restart); see [docs/NOTES.md](docs/NOTES.md).

> **Note — larger acquisition memory:** this server was developed and tested on an RTO1024 with the **larger
> acquisition memory unlocked (memory option B102, up to 200 Msa with 1–2 analog channels)** and the MSO option B1.
> On a scope with the standard memory, deep records and long captures are limited accordingly: lower
> `RTO_MAX_TRANSFER_SAMPLES` and the capture lengths to what your memory allows. Digital-channel tools need option B1.

## Compatible instruments

| Instrument | Status |
|---|---|
| **R&S RTO1024** (2 GHz, 4 ch, firmware 1.47.2.10, options B1 + B102 memory) | ✅ **Verified** |
| R&S RTO1002, RTO1004, RTO1012, RTO1014, RTO1022, RTO1044 (same RTO1000 family and SCPI set) | ⚠️ Untested — should work; 2-channel models have no CH3/CH4 |
| R&S RTO2002, RTO2004, RTO2012, RTO2014, RTO2022, RTO2024, RTO2032, RTO2034, RTO2044, RTO2064 (RTO2000) | ⚠️ Untested / needs work — very similar SCPI, firmware differences possible |
| R&S RTE1022, RTE1024, RTE1032, RTE1034, RTE1052, RTE1054, RTE1102, RTE1104, RTE1152, RTE1154, RTE1202, RTE1204 (RTE1000) | ⚠️ Untested / needs work — same SCPI family, smaller memory |
| R&S RTP044, RTP064, RTP084, RTP134, RTP164 (RTP high-performance) | ⚠️ Untested / needs work |
| R&S RTO6 (RTO64) | ⚠️ Untested / needs work — newer firmware generation |

Untested instruments are listed because they share the same protocol or SCPI command set. Reports and pull requests from owners of these instruments are welcome.

---

## Technical documentation (RTO1024 MCP Server)

MCP (Model Context Protocol) server that lets an AI assistant control a **Rohde & Schwarz RTO1024**
oscilloscope over the LAN: configure channels/timebase/trigger, acquire, read waveforms, run the
scope's measurements, take screenshots, read the 16 digital (MSO) channels, and record long
multi-channel captures straight to files.

| Item | Value |
|---|---|
| Instrument | R&S RTO1024 (2 GHz, 4 analog ch), firmware 1.47.2.10 |
| Options | B1 (MSO, 16 digital channels D0–D15), B102 (memory) |
| Address | `192.168.1.60`, raw SCPI socket port `5025` |
| Code | `C:\path\to\RTO-ScopeCommander-MCP\src\rto_mcp` (Python package `rto-mcp`) |
| Python | `C:\Python315\python.exe` (needs `mcp>=2.0`, `numpy`) |

See also: [docs/NOTES.md](docs/NOTES.md) (technical notes, SCPI quirks, troubleshooting) and
[AGENTS.md](AGENTS.md) (instructions for AI agents working on this code).

---

## 1. Installation

```sh
cd C:\path\to\RTO-ScopeCommander-MCP
python -m pip install -e .
```

Editable install: code changes take effect the next time the MCP server is started (reload the
IDE window / restart the AI client). Quick connectivity check:

```sh
python -c "import socket;s=socket.create_connection(('192.168.1.60',5025),5);s.sendall(b'*IDN?\n');print(s.recv(200))"
```

Expected: `Rohde&Schwarz,RTO,1316.1000k24/300035,1.47.2.10`

## 2. Configuration

Environment variables (set in the MCP client config, see below):

| Variable | Default | Meaning |
|---|---|---|
| `RTO_HOST` | `192.168.1.60` | Scope IP / hostname |
| `RTO_PORT` | `5025` | SCPI raw socket port |
| `RTO_MAX_TRANSFER_SAMPLES` | `200000000` | Upper limit for `get_waveform` / `get_digital` record size (200 M = whole scope memory; long captures are not limited by this) |
| `RTO_DISPLAY_UPDATE` | `1` | Send `SYST:DISP:UPD ON` on connect so the scope screen stays live in remote mode. `0` = leave the screen blank (slightly faster) |

## 3. AI / MCP client integration

The server speaks MCP over **stdio**. Launch command: `C:\Python315\python.exe -m rto_mcp`
(alternatively the installed script `rto-mcp.exe`).

### Abacus.AI (CLI / VS Code extension) — currently configured

User-level file `%USERPROFILE%\.abacusai\mcp.json`:

```json
{
  "mcpServers": {
    "rto1024": {
      "command": "C:\\Python315\\python.exe",
      "args": ["-m", "rto_mcp"],
      "env": { "RTO_HOST": "192.168.1.60" }
    }
  }
}
```

After editing: reload the VS Code window, then check Abacus settings → MCP servers → `rto1024`.

### Claude Desktop / Cursor / other MCP clients

Same JSON block under `mcpServers` in the client's config file
(Claude Desktop: `%APPDATA%\Claude\claude_desktop_config.json`, Cursor: `.cursor\mcp.json`).
A copy is in [`config/mcp.example.json`](config/mcp.example.json).

### Testing without an AI client

```sh
npx @modelcontextprotocol/inspector C:\Python315\python.exe -m rto_mcp
```

or with the Python MCP client (see `docs/NOTES.md` → "Test harness").

## 4. Tools reference

### Status and acquisition control
| Tool | Purpose |
|---|---|
| `get_status` | Identity, options, run state, timebase, sample rate, record length, trigger, all 4 channels, enabled digital channels, error queue |
| `run` / `stop` | Continuous acquisition on / off |
| `single_acquisition(timeout_s=10, force_trigger_on_timeout=False)` | Arm one acquisition and wait for it; optionally force a trigger on timeout |
| `force_trigger` | Immediate trigger |
| `autoset(timeout_s=30)` | Instrument autoset |
| `go_local` | Release remote control (front panel usable again); next command reconnects |

### Configuration
| Tool | Parameters |
|---|---|
| `configure_channel` | `channel` (1–4 / CH1–CH4), `enabled`, `scale_v_per_div`, `offset_v`, `position_div`, `coupling` (DC = 50 Ω, DCLimit = 1 MΩ DC, AC), `bandwidth` (FULL, B200, B20), `probe_attenuation` |
| `configure_timebase` | `scale_s_per_div`, `position_s`, `reference_pct`, `record_length`, `sample_rate` |
| `configure_trigger` | `source` (CH1–CH4, EXT), `level_v`, `slope` (POSitive/NEGative/EITHer), `mode` (AUTO/NORMal/FREerun), `trigger_type` (EDGE, GLITch, WIDTh, RUNT, WINDow, TIMeout, …) |
| `configure_digital` | `channels` (e.g. `["D0-D7"]`), `enabled`, `threshold_v`, `technology` (V165 = 3.3 V CMOS, V25, V15, V125, …, MAN), `hysteresis`, `label`, `bus` |

Only parameters that are passed are changed; every tool returns the resulting settings and any
SCPI errors.

### Reading data (results returned to the chat)
| Tool | Returns |
|---|---|
| `get_waveform(channel, max_points=500, include_points=True, save_csv_path=None, acquire_first=False)` | Statistics over the full record (min/max/Vpp/mean/RMS/AC-RMS, high/low level, frequency, duty cycle, edge counts) + min/max-decimated `[t, V]` points. Optional full-resolution CSV (≤ 20 M rows) |
| `get_digital(channels, max_transitions=200, save_csv_path=None, acquire_first=False)` | Per digital channel: initial/final level, high %, edge counts, frequency, transition list. Optional CSV |
| `measure(source, measurements, slot=8, acquire_first=False)` | Scope's own automatic measurements, e.g. `["FREQ","PDELta","AMPL","RMS","RTIMe"]`. Returns `reliable` + `warnings`; `null` = no valid result. Borrows measurement slot 8 and restores it |
| `screenshot(save_path=None)` | PNG of the scope screen (shown to the AI as an image) |

**Fresh data / trigger:** these tools read the scope's *last completed* acquisition. If the trigger is
in NORMAL mode and never fires, the scope stays armed and its waveform buffer is empty → `get_waveform`
reports "no waveform data available" and measurements are `null` (with `reliable: false` and a
warning naming the trigger settings). `acquire_first=true` takes a fresh single acquisition (forcing the
trigger after 2 s if needed) and leaves the scope **stopped** on it; `run` restarts it. `get_status`
contains an `acquisition_check` with the same warnings.

All tool errors are returned with their real message (e.g. "SCPI error: Channel 3 is disabled…").

### Long captures (data goes to a file, only a summary to the chat)
| Tool | Purpose |
|---|---|
| `start_long_capture(duration_s, output_path, analog_channels, digital_channels, sample_rate=None, start="immediate", trigger_timeout_s=60, pre_trigger_pct=0, file_format="npz", restore_settings=True)` | Starts a background job, returns `job_id` immediately |
| `capture_status(job_id=None, wait_s=0)` | Progress (`arming`, `waiting_trigger`, `acquiring`, `transferring`, `analyzing`, `writing`, `done`, `error`, `cancelled`); `wait_s` ≤ 55 blocks until done. Final result has file path, metadata, per-channel summary |
| `cancel_capture(job_id=None)` | Abort; settings are restored |
| `analyze_capture_file(path, channels=None, t_start_s=None, t_stop_s=None, max_points=0, max_transitions=20, save_csv_path=None)` | Analyze a saved `.npz` (whole file or a time window) via memory mapping; optional CSV export of a window |

While a long capture runs, all other scope tools are refused (protects the acquisition).

### Raw access
| Tool | Purpose |
|---|---|
| `scpi_query(command, timeout_s=10)` | Any SCPI query (`…?`) |
| `scpi_write(command)` | Any SCPI command; returns instrument error if one occurred |
| `get_errors` | Read and clear the error queue |

## 5. Usage examples (what to ask the AI)

- "Show me the scope status."
- "Set CH1 to 1 V/div DC 1 MΩ, timebase 200 µs/div, trigger on CH1 rising at 1.5 V, take a single shot and tell me frequency and duty cycle."
- "Take a screenshot of the scope."
- "Enable D0–D7 with 3.3 V CMOS threshold, single acquisition, list transitions on D0 and D3."
- "Capture CH1, CH2 and D0–D7 for 60 s to D:/data/run1.npz, then tell me if CH2 ever drops below 0.5 V."
- "In D:/data/run1.npz, analyze 12.0–12.1 s on D0 and CH1 and export that window to CSV."
- "Give the scope back to me" → `go_local`.

## 6. Long capture details

- One **gapless** acquisition covering `duration_s` (timebase = duration / 10 div). The RTO cannot
  stream continuously over LAN.
- Sample rate is limited by memory:

  | Channels used | Max record | 60 s capture | 10 s capture |
  |---|---|---|---|
  | 1–2 analog, no digital | 200 Msa | 3.3 MSa/s | 20 MSa/s |
  | 3–4 analog or any digital | 100 Msa | 1.67 MSa/s | 10 MSa/s |

- Unlisted analog channels are switched off during the capture (frees memory), restored afterwards.
- Timing (measured): 60 s capture of CH1+CH2+D0–D3 took ~94 s total (60 s acquisition + ~30 s
  transfer/analysis/writing). Transfer ≈ 80 MB/s (200 Msa analog channel ≈ 10 s).
- File size: analog 4 B/sample (float32 V), digital 1 B/sample (uint8 0/1).
  Example: 2 analog + 4 digital × 100 Msa = 1.2 GB.
- Output files:
  - `<name>.npz` — uncompressed numpy archive. Arrays: one per channel (`CH1`, `D0`, …), `t0`, `dt`,
    `meta_json`. If a channel has a different sample count it also gets `<name>_t0`, `<name>_dt`.
  - `<name>.npz.json` — metadata + per-channel summary (human readable).
  - `file_format="csv"` writes `time_s,CH1,...` but is limited to 20 M rows (sample rate reduced
    automatically) and is large/slow — prefer npz.
- `start="trigger"` waits up to `trigger_timeout_s` for the trigger configured on the scope;
  `pre_trigger_pct` puts part of the record before the trigger.

### Loading a capture in Python

```python
import numpy as np, json
f = np.load(r"D:\data\run1.npz")                       # add mmap via rto_mcp.capture.load_npz_mmap for huge files
t0, dt = float(f["t0"]), float(f["dt"])
ch1 = f["CH1"]                                          # volts, float32
t = t0 + np.arange(len(ch1)) * dt                       # seconds, 0 = trigger
meta = json.loads(bytes(f["meta_json"]).decode())
```

Memory-friendly: `from rto_mcp.capture import load_npz_mmap; a = load_npz_mmap(path)` returns
read-only memmaps (no RAM used until sliced).

## 7. Operating notes (important)

- **Remote Mode screen**: any SCPI connection puts the scope in remote mode, showing
  "Remote Mode" with **Local** / **View** buttons. This is normal. The server enables display updates
  so traces stay visible. Press **Local** (or ask the AI for `go_local`) to use the front panel.
- Don't operate the front panel while the AI is controlling the scope, and never during a long capture.
- Avoid sending `ACQ:POIN:MAX …` or `TIM:ROLL:ENAB …` via `scpi_write` — these caused dialogs and
  a full SCPI hang on 2026-11-13 (scope restart needed). See `docs/NOTES.md`.
- Digital channel data only exists for acquisitions made **after** the channel was enabled — run
  `single_acquisition` again after `configure_digital`.
- Scope runs Windows XP embedded; its `D:` drive does not exist. Screenshots are written temporarily to
  `C:\Temp\rto_mcp_screenshot.png` on the scope and deleted after download.
- **Deep records: do not use `get_waveform`.** This firmware stops handing over a `CHANnel:DATA?`
  block above ~16 MB — the block never starts and the scope finally answers `-200,"Execution
  error"` — so a record of a few million points or more cannot be read that way. Ask for
  `start_long_capture` instead: it takes the record through the instrument's own export file
  (which is faster, ~122 MB/s) and writes an `.npz` on this PC, then read that with
  `analyze_capture_file`. Measured limits and the repair still owed to `get_waveform`:
  `docs/NOTES.md` §8 and §9.
- **The scope's IP address can change when the instrument is restarted.** If every tool times out,
  do not assume the SCPI engine has hung: probe `*IDN?` on the addresses the instrument has used
  (see `docs/NOTES.md` §10 for the one-line probe), set `RTO_HOST` to whichever answers and reload
  the MCP client. On 2026-11-14 a restart left the channels, probe factors and trigger exactly as
  saved but moved the instrument from one address to another.

## 8. Files

```
C:\path\to\RTO-ScopeCommander-MCP
├── README.md               this manual
├── AGENTS.md               guidance for AI agents modifying the code
├── docs\NOTES.md           technical notes, SCPI findings, troubleshooting, test procedure
├── config\mcp.example.json MCP client configuration template
├── pyproject.toml          package definition (script: rto-mcp)
└── src\rto_mcp
    ├── scpi.py             raw-socket SCPI transport (queries, binary blocks, error queue, reconnect)
    ├── instrument.py       RTO helper class, data fetch, screenshot, analysis (chunked, 100M+ samples)
    ├── capture.py          long-capture background jobs, NPZ writer, memory-mapped reader
    ├── server.py           MCP tool definitions
    └── __main__.py         `python -m rto_mcp`
```

## License

[MIT](LICENSE) © 2026 Neo2GHOST. Third-party trademarks and product names belong to their owners; this project is not
affiliated with or endorsed by any instrument manufacturer.
