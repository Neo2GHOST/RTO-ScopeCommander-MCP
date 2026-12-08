# AGENTS.md — RTO1024 MCP server

Python MCP server (stdio) controlling a R&S RTO1024 oscilloscope over raw SCPI on port 5025,
at whatever address `RTO_HOST` holds (currently `192.168.1.60`). The address is not stable
across instrument restarts — probe it and fix the config as `docs/NOTES.md` §10 says.
User manual: `README.md`. Instrument findings and hazards: `docs/NOTES.md` — read it before sending
any new SCPI command to the real scope.

## Commands
- Install (editable): `python -m pip install -e .` (Python at `C:\Python315\python.exe`, `mcp` 2.x, numpy)
- Run server: `python -m rto_mcp` (stdio; normally started by the MCP client)
- Import check: `python -c "import rto_mcp.server"`
- No unit test suite; verify end-to-end with the stdio client snippet in `docs/NOTES.md` §7 against the real scope.

## Layout
- `src/rto_mcp/scpi.py` transport; `instrument.py` RTO helpers + chunked analysis; `capture.py` long-capture
  jobs + NPZ IO; `server.py` MCP tools (uses `mcp.server.mcpserver.MCPServer`, not FastMCP).
- MCP registration (Abacus): `%USERPROFILE%\.abacusai\mcp.json`, server name `rto1024`.

## Rules (the instrument is real and shared with the user)
- Never send `ACQ:POIN:MAX …` or `TIM:ROLL:ENAB …`; they caused dialogs and a SCPI hang needing a scope restart.
- Never send commands (especially `HCOP:IMM` screenshots) while an acquisition is in progress/armed long.
- Never send anything while `EXPort:WAVeform:SAVE` is in progress — it blocks the SCPI engine for
  the whole write (~22 s at 3.0e7 points). Never abandon a deep `:CHANnel:DATA?`; use the export
  file path below. The hangs on 2026-11-13 all have that shape (heavy synchronous work while
  busy), and recovering from one takes a front-panel software restart — docs/NOTES.md §3.
- Unknown queries get no reply → always pair with `SYST:ERR:ALL?`; test new commands one at a time and
  confirm `*IDN?` still answers.
- Leave the scope as you found it (timebase, `ACQ:POIN:AUTO` mode, channel states, running) and finish with
  display update ON; send `&GTL` when done so the user has the front panel.
- Tools that touch the scope must call `rto()` (it refuses while a long capture runs). Register tools with
  `@mcp.tool()` in `server.py` — it is wrapped so any exception reaches the client with its message
  (plain MCPServer hides non-`ToolError` messages).
- Waveform/measurement reads must handle "scope armed, no data" (`DATA?` returns `0`); report via
  `acquisition_info()` warnings and offer `acquire_first`.
- A stopped record above ~2e6 points cannot be read with `:CHANnel:DATA?` at all — the data port
  stops serving blocks over ~16 MB. It comes out through `EXPort:WAVeform` + `MMEMory:DATA?`
  (≈122 MB/s). `capture.py` does this; `fetch_analog`/`get_waveform` do not yet — `docs/NOTES.md` §8–9.
- Keep chat output small: return summaries/decimated data; big data goes to files.
- Digital channels: enable via `BUS1:PAR:BIT<m>:STAT ON`; full digital data only up to 100 Msa records.
