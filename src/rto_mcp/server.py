import re
import functools
import inspect
import json
import os
import time
from pathlib import Path

import numpy as np
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .instrument import (
    RTO,
    _round as _r,
    analyze_analog,
    analyze_digital,
    decimate,
    parse_channel,
    parse_digital,
    to_float,
)
from .capture import CSV_MAX_ROWS, CaptureManager, load_npz_mmap
from .scpi import ScpiError

HOST = os.environ.get("RTO_HOST", "192.168.1.60")
PORT = int(os.environ.get("RTO_PORT", "5025"))
MAX_TRANSFER = int(os.environ.get("RTO_MAX_TRANSFER_SAMPLES", "200000000"))
DISPLAY_UPDATE = os.environ.get("RTO_DISPLAY_UPDATE", "1").lower() not in ("0", "off", "false", "no")

mcp = MCPServer(
    name="rto1024",
    instructions=(
        f"Controls a Rohde & Schwarz RTO1024 oscilloscope (2 GHz, 4 analog channels CH1-CH4, "
        f"16 digital channels D0-D15 via MSO option B1) at {HOST}:{PORT} over SCPI. "
        "Typical flow: get_status -> configure_channel/configure_timebase/configure_trigger -> "
        "single_acquisition -> get_waveform / measure / screenshot. Digital channels are enabled "
        "with configure_digital and read with get_digital. For long recordings (seconds to minutes) of "
        "several channels use start_long_capture -> capture_status -> analyze_capture_file; the data "
        "goes to a file and only summaries come back. Use scpi_query/scpi_write for anything "
        "not covered (RTO1000 SCPI syntax, firmware 1.47)."
    ),
)


def _readable_errors(fn):
    """Re-raise any exception as ToolError so the AI client sees the real message.

    MCPServer hides the text of non-ToolError exceptions ("Error executing tool X"), which left the
    AI guessing (e.g. a transfer limit looked like a broken waveform path).
    """
    def convert(e: Exception) -> ToolError:
        if isinstance(e, ToolError):
            return e
        name = "SCPI error" if isinstance(e, ScpiError) else type(e).__name__
        return ToolError(f"{name}: {e}")

    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def awrapper(*a, **k):
            try:
                return await fn(*a, **k)
            except Exception as e:  # noqa: BLE001
                raise convert(e) from e
        return awrapper

    @functools.wraps(fn)
    def wrapper(*a, **k):
        try:
            return fn(*a, **k)
        except Exception as e:  # noqa: BLE001
            raise convert(e) from e
    return wrapper


_mcp_tool = mcp.tool


def _tool(*args, **kwargs):
    deco = _mcp_tool(*args, **kwargs)
    return lambda fn: deco(_readable_errors(fn))


mcp.tool = _tool

_rto: RTO | None = None


def _instrument() -> RTO:
    global _rto
    if _rto is None:
        _rto = RTO(HOST, PORT, display_update=DISPLAY_UPDATE)
    return _rto


captures = CaptureManager(_instrument)


def rto() -> RTO:
    """Instrument access for tools; refused while a long capture owns the scope."""
    job = captures.active_job()
    if job is not None:
        raise ToolError(
            f"Long capture {job.id} is in progress ({job.state} {job.detail}). Other scope commands are "
            "blocked until it finishes; use capture_status or cancel_capture."
        )
    return _instrument()


def _apply(cmds: list[str]) -> dict:
    r = rto()
    applied, errors = [], []
    for c in cmds:
        try:
            r.w(c)
            applied.append(c)
        except ScpiError as e:
            errors.append(str(e))
    return {"applied": applied, "errors": errors}


def _channel_info(n: int) -> dict:
    r = rto()
    return {
        "enabled": r.q_safe(f"CHAN{n}:STAT?") in (1.0, "ON"),
        "scale_v_per_div": r.q_safe(f"CHAN{n}:SCAL?"),
        "offset_v": r.q_safe(f"CHAN{n}:OFFS?"),
        "position_div": r.q_safe(f"CHAN{n}:POS?"),
        "coupling": r.q_safe(f"CHAN{n}:COUP?"),
        "bandwidth": r.q_safe(f"CHAN{n}:BAND?"),
        "probe_attenuation": r.q_safe(f"PROB{n}:SET:ATT?"),
    }


@mcp.tool()
def get_status() -> dict:
    """Overview of the oscilloscope: identity, run state, timebase, acquisition, trigger, analog channels and enabled digital channels."""
    r = rto()
    trig_src = r.q_safe("TRIG1:SOUR?")
    lvl_idx = {"CHAN1": 1, "CHAN2": 2, "CHAN3": 3, "CHAN4": 4, "EXT": 5}.get(str(trig_src), 1)
    digital_on = []
    for d in range(16):
        if r.q_safe(f"DIG{d}:DISP?") in ("ON", 1.0):
            digital_on.append(f"D{d}")
    return {
        "identity": r.q("*IDN?"),
        "options": r.q("*OPT?"),
        "acquisition_running": r.is_running(),
        "timebase": {
            "scale_s_per_div": r.q_safe("TIM:SCAL?"),
            "range_s": r.q_safe("TIM:RANG?"),
            "position_s": r.q_safe("TIM:POS?"),
            "reference_pct": r.q_safe("TIM:REF?"),
        },
        "acquisition": {
            "sample_rate": r.q_safe("ACQ:SRAT?"),
            "resolution_s": r.q_safe("ACQ:RES?"),
            "record_length": r.q_safe("ACQ:POIN?"),
            "mode": r.q_safe("ACQ:MODE?"),
            "count": r.q_safe("ACQ:COUN?"),
        },
        "trigger": {
            "mode": r.q_safe("TRIG:MODE?"),
            "type": r.q_safe("TRIG1:TYPE?"),
            "source": trig_src,
            "level_v": r.q_safe(f"TRIG1:LEV{lvl_idx}?"),
            "slope": r.q_safe("TRIG1:EDGE:SLOP?"),
        },
        "channels": {f"CH{n}": _channel_info(n) for n in range(1, 5)},
        "digital_channels_enabled": digital_on,
        "acquisition_check": r.acquisition_info("CHAN1" if r.q_safe("CHAN1:STAT?") == 1.0 else None),
        "errors": r.io.errors(),
    }


@mcp.tool()
def run() -> dict:
    """Start continuous acquisition (RUN)."""
    rto().w("RUN")
    return {"running": rto().is_running()}


@mcp.tool()
def stop() -> dict:
    """Stop acquisition (STOP). The last captured waveform stays available for readout."""
    rto().w("STOP")
    return {"running": rto().is_running()}


@mcp.tool()
def single_acquisition(timeout_s: float = 10.0, force_trigger_on_timeout: bool = False) -> dict:
    """Arm a single acquisition and wait until it completes.

    If no trigger occurs within timeout_s the acquisition is stopped, or a trigger is forced when
    force_trigger_on_timeout is true (captures whatever is on the inputs).
    """
    return rto().single(timeout_s, force_trigger_on_timeout)


@mcp.tool()
def force_trigger() -> dict:
    """Force a trigger event immediately (TRIG:FORC)."""
    rto().w("TRIG:FORC")
    return {"ok": True}


@mcp.tool()
def autoset(timeout_s: float = 30.0) -> dict:
    """Run the instrument autoset (adjusts vertical, horizontal and trigger settings to the input signals)."""
    rto().q("AUT;*OPC?", timeout=timeout_s)
    return {"ok": True, "errors": rto().io.errors()}


@mcp.tool()
def configure_channel(
    channel: str,
    enabled: bool | None = None,
    scale_v_per_div: float | None = None,
    offset_v: float | None = None,
    position_div: float | None = None,
    coupling: str | None = None,
    bandwidth: str | None = None,
    probe_attenuation: float | None = None,
) -> dict:
    """Configure an analog channel (1-4 or CH1-CH4). Only given parameters are changed.

    coupling: DC (50 ohm), DCLimit (1 Mohm DC), AC (1 Mohm AC).
    bandwidth: FULL, B200 (200 MHz), B20 (20 MHz).
    position_div: vertical position in divisions (-5..5).
    probe_attenuation: manual probe factor, e.g. 1 or 10.
    """
    n = parse_channel(channel)
    cmds = []
    if enabled is not None:
        cmds.append(f"CHAN{n}:STAT {'ON' if enabled else 'OFF'}")
    if coupling is not None:
        cmds.append(f"CHAN{n}:COUP {coupling}")
    if bandwidth is not None:
        cmds.append(f"CHAN{n}:BAND {bandwidth}")
    if probe_attenuation is not None:
        cmds.append(f"PROB{n}:SET:ATT:MAN {probe_attenuation}")
    if scale_v_per_div is not None:
        cmds.append(f"CHAN{n}:SCAL {scale_v_per_div}")
    if offset_v is not None:
        cmds.append(f"CHAN{n}:OFFS {offset_v}")
    if position_div is not None:
        cmds.append(f"CHAN{n}:POS {position_div}")
    res = _apply(cmds)
    res["channel"] = f"CH{n}"
    res["now"] = _channel_info(n)
    return res


@mcp.tool()
def configure_timebase(
    scale_s_per_div: float | None = None,
    position_s: float | None = None,
    reference_pct: float | None = None,
    record_length: int | None = None,
    sample_rate: float | None = None,
) -> dict:
    """Configure horizontal settings. Only given parameters are changed.

    scale_s_per_div: time per division (10 divisions on screen).
    position_s: horizontal position (trigger offset) in seconds.
    reference_pct: reference point position on screen, 0-100 %.
    record_length / sample_rate: acquisition resolution; setting one may change the other.
    """
    cmds = []
    if scale_s_per_div is not None:
        cmds.append(f"TIM:SCAL {scale_s_per_div}")
    if position_s is not None:
        cmds.append(f"TIM:POS {position_s}")
    if reference_pct is not None:
        cmds.append(f"TIM:REF {reference_pct}")
    if sample_rate is not None:
        cmds.append(f"ACQ:SRAT {sample_rate}")
    if record_length is not None:
        cmds.append(f"ACQ:POIN {record_length}")
    res = _apply(cmds)
    r = rto()
    res["now"] = {
        "scale_s_per_div": r.q_safe("TIM:SCAL?"),
        "position_s": r.q_safe("TIM:POS?"),
        "reference_pct": r.q_safe("TIM:REF?"),
        "sample_rate": r.q_safe("ACQ:SRAT?"),
        "record_length": r.q_safe("ACQ:POIN?"),
    }
    return res


@mcp.tool()
def configure_trigger(
    source: str | None = None,
    level_v: float | None = None,
    slope: str | None = None,
    mode: str | None = None,
    trigger_type: str | None = None,
) -> dict:
    """Configure the A trigger. Only given parameters are changed.

    source: CHAN1..CHAN4 (or CH1..CH4), EXT.
    level_v: trigger level in volts for the selected source.
    slope: POSitive, NEGative, EITHer.
    mode: AUTO, NORMal, FREerun.
    trigger_type: EDGE (default), GLITch, WIDTh, RUNT, WINDow, TIMeout, INTerval, SLEWrate, PATTern, ...
    """
    r = rto()
    cmds = []
    if source is not None:
        s = source.upper()
        if s.startswith("CH") and not s.startswith("CHAN"):
            s = "CHAN" + s[2:]
        cmds.append(f"TRIG1:SOUR {s}")
    if trigger_type is not None:
        cmds.append(f"TRIG1:TYPE {trigger_type}")
    if slope is not None:
        cmds.append(f"TRIG1:EDGE:SLOP {slope}")
    if mode is not None:
        cmds.append(f"TRIG:MODE {mode}")
    res = _apply(cmds)
    src = r.q_safe("TRIG1:SOUR?")
    lvl_idx = {"CHAN1": 1, "CHAN2": 2, "CHAN3": 3, "CHAN4": 4, "EXT": 5}.get(str(src), 1)
    if level_v is not None:
        res2 = _apply([f"TRIG1:LEV{lvl_idx} {level_v}"])
        res["applied"] += res2["applied"]
        res["errors"] += res2["errors"]
    res["now"] = {
        "source": src,
        "type": r.q_safe("TRIG1:TYPE?"),
        "level_v": r.q_safe(f"TRIG1:LEV{lvl_idx}?"),
        "slope": r.q_safe("TRIG1:EDGE:SLOP?"),
        "mode": r.q_safe("TRIG:MODE?"),
    }
    return res


def _save_csv(path: str, header: str, cols: list[np.ndarray]) -> str:
    p = Path(path).expanduser().resolve()
    p.parent.mkdir(parents=True, exist_ok=True)
    np.savetxt(p, np.column_stack(cols), delimiter=",", header=header, comments="", fmt="%.9g")
    return str(p)


@mcp.tool()
def get_waveform(
    channel: str,
    max_points: int = 500,
    include_points: bool = True,
    save_csv_path: str | None = None,
    acquire_first: bool = False,
) -> dict:
    """Read the current waveform of an analog channel (1-4) and analyze it.

    acquire_first: take a fresh single acquisition first (forces a trigger after 2 s if none occurs)
    and leave the scope stopped on it. Use it when the scope waits for a trigger or data is stale.

    Returns statistics (min/max/Vpp/mean/RMS, estimated high/low levels, frequency, duty cycle, edge
    counts) computed on the full record, plus a decimated point list [time_s, volts] limited to
    max_points (min/max decimation keeps spikes visible). save_csv_path writes the full-resolution
    record to a CSV file on this PC (max 20M rows). Run single_acquisition or stop first for a stable
    capture. A "warnings" field means the data may be stale (e.g. scope waiting for a trigger).
    """
    n = parse_channel(channel)
    r = rto()
    taken = r.single(2.0, True) if acquire_first else None
    acq = r.acquisition_info(f"CHAN{n}")
    if taken is not None:
        acq["acquisition_taken"] = taken
    v, t0, dt, meta = r.fetch_analog(n, MAX_TRANSFER)
    res = {"channel": f"CH{n}", **meta, "acquisition": acq, "analysis": analyze_analog(v, t0, dt)}
    if include_points:
        pts, method = decimate(v, t0, dt, max(10, max_points))
        res["decimation"] = method
        res["points_time_s_volts"] = pts
    if save_csv_path:
        if len(v) > CSV_MAX_ROWS:
            res["csv_error"] = f"{len(v)} samples exceed the CSV limit {CSV_MAX_ROWS}; use start_long_capture (npz)"
        else:
            res["csv_saved"] = _save_csv(save_csv_path, "time_s,volts", [t0 + np.arange(len(v)) * dt, v])
    return res


@mcp.tool()
def measure(source: str, measurements: list[str], slot: int = 8, acquire_first: bool = False) -> dict:
    """Run the scope's built-in automatic measurements on a source and return the values.

    source: CH1..CH4 (mapped to C1W1..C4W1) or a raw source name such as M1 (math) or D0.
    measurements: list of types, e.g. FREQ, PER, PDELta (Vpp), AMPL, HIGH, LOW, MAX, MIN, MEAN, RMS,
    STDDev, RTIMe, FTIMe, PPULse, NPULse, PDCYcle, NDCYcle, POVershoot, NOVershoot, AREA, EDGecount.
    acquire_first: take a fresh single acquisition first (forces a trigger after 2 s if none occurs)
    and leave the scope stopped on it - use when the scope is waiting for a trigger.
    Uses measurement slot `slot` (1-8) temporarily and restores it. A null value means the scope has
    no valid result. If "reliable" is false, read "warnings": the scope had no fresh data.
    """
    r = rto()
    ch = None
    try:
        ch = parse_channel(source)
        src = f"C{ch}W1"
    except ValueError:
        src = source
    acq_result = r.single(2.0, True) if acquire_first else None
    acq = r.acquisition_info(f"CHAN{ch}" if ch else None)
    prev_state = r.q_safe(f"MEAS{slot}?")
    prev_main = r.q_safe(f"MEAS{slot}:MAIN?")
    prev_src = r.q_safe(f"MEAS{slot}:SOUR?")
    results, errors = {}, []
    try:
        r.w(f"MEAS{slot}:SOUR {src}")
        r.w(f"MEAS{slot} ON")
        for m in measurements:
            try:
                r.w(f"MEAS{slot}:MAIN {m}")
                r.q("*OPC?", timeout=10)
                time.sleep(0.3)
                results[m] = to_float(r.q(f"MEAS{slot}:RES:ACT?", timeout=5))
            except ScpiError as e:
                results[m] = None
                if "-120" not in str(e):
                    errors.append(f"{m}: {e}")
    finally:
        for c in (
            f"MEAS{slot}:MAIN {prev_main}" if isinstance(prev_main, str) and not prev_main.startswith("<") else None,
            f"MEAS{slot}:SOUR {prev_src}" if isinstance(prev_src, str) and not prev_src.startswith("<") else None,
            f"MEAS{slot} {'ON' if prev_state == 1.0 else 'OFF'}",
        ):
            if c:
                try:
                    r.w(c)
                except ScpiError:
                    pass
    res = {"source": src, "results": results, "errors": errors,
           "reliable": "warnings" not in acq and all(v is not None for v in results.values())}
    if acq_result is not None:
        res["acquisition_taken"] = acq_result
    if "warnings" in acq:
        res["warnings"] = acq["warnings"]
    elif any(v is None for v in results.values()):
        res["warnings"] = ["Some measurements have no valid result (null) - signal may not fit the measurement"]
    return res


@mcp.tool()
def screenshot(save_path: str | None = None) -> Image:
    """Capture the oscilloscope screen as a PNG image. Optionally also save it to save_path on this PC."""
    r = rto()
    if r.acquisition_info().get("waiting_for_trigger"):
        raise ValueError("Scope is armed and waiting for a trigger; screenshot would risk a hang. Stop it or force a trigger first.")
    data = r.screenshot()
    if save_path:
        p = Path(save_path).expanduser().resolve()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return Image(data=data, format="png")


@mcp.tool()
def configure_digital(
    channels: list[str],
    enabled: bool | None = None,
    threshold_v: float | None = None,
    technology: str | None = None,
    hysteresis: str | None = None,
    label: str | None = None,
    bus: int = 1,
) -> dict:
    """Configure MSO digital channels D0-D15 (requires the R&S RTO-B1 logic probes to be connected).

    channels: e.g. ["D0", "D1"] or ["0-7"] for a range.
    enabled: show/assign the channels to parallel bus `bus` (1-4).
    threshold_v: logic threshold in volts. technology: preset such as V15, V25, V165 (CMOS 3.3V),
    V125, V09, VM13 (ECL), V38 (PECL), V20 (LVPECL), V0 (ground), MAN.
    hysteresis: SMALl, MEDium, LARGe (shown as NORMAL/ROBUST/MAXIMUM on some firmware).
    label: text label (applied to every listed channel).
    """
    chans: list[int] = []
    for c in channels:
        s = str(c).strip()
        if "-" in s:
            a, b = s.split("-", 1)
            chans += list(range(parse_digital(a), parse_digital(b) + 1))
        else:
            chans.append(parse_digital(s))
    cmds = []
    for d in chans:
        if technology is not None:
            cmds.append(f"DIG{d}:TECH {technology}")
        if threshold_v is not None:
            cmds.append(f"DIG{d}:THR {threshold_v}")
        if hysteresis is not None:
            cmds.append(f"DIG{d}:HYST {hysteresis}")
        if label is not None:
            cmds.append(f"DIG{d}:LAB '{label}'")
        if enabled is not None:
            cmds.append(f"BUS{bus}:PAR:BIT{d}:STAT {'ON' if enabled else 'OFF'}")
    res = _apply(cmds)
    r = rto()
    res["now"] = {
        f"D{d}": {
            "displayed": r.q_safe(f"DIG{d}:DISP?"),
            "threshold_v": r.q_safe(f"DIG{d}:THR?"),
            "technology": r.q_safe(f"DIG{d}:TECH?"),
        }
        for d in chans
    }
    if enabled and not any(v["displayed"] in ("ON", 1.0) for v in res["now"].values()):
        res["warning"] = (
            "Channels did not turn on. The MSO logic probe is probably not connected/detected, "
            "or the parallel bus could not be enabled."
        )
    return res


@mcp.tool()
def get_digital(
    channels: list[str],
    max_transitions: int = 200,
    save_csv_path: str | None = None,
    acquire_first: bool = False,
) -> dict:
    """Read digital channels (D0-D15) from the last acquisition.

    acquire_first: take a fresh single acquisition first (forced after 2 s), scope stays stopped.

    For each channel returns initial/final level, high time %, edge counts, estimated frequency and
    the list of transitions [time_s, new_level] (up to max_transitions). save_csv_path writes the
    full-resolution samples of all requested channels (time + one column per channel).
    """
    r = rto()
    out, cols, names, ref = {}, [], [], None
    taken = r.single(2.0, True) if acquire_first else None
    acq = r.acquisition_info()
    if taken is not None:
        acq["acquisition_taken"] = taken
    for c in channels:
        d = parse_digital(c)
        try:
            v, t0, dt, meta = r.fetch_digital(d, MAX_TRANSFER)
        except ScpiError as e:
            out[f"D{d}"] = {"error": str(e)}
            continue
        out[f"D{d}"] = {**meta, **analyze_digital(v, t0, dt, max_transitions)}
        if ref is None:
            ref = (t0, dt, len(v))
        if len(v) == ref[2]:
            cols.append(v)
            names.append(f"D{d}")
    res = {"acquisition": acq, "channels": out}
    if save_csv_path and ref is not None and cols:
        if ref[2] > CSV_MAX_ROWS:
            res["csv_error"] = f"{ref[2]} samples exceed the CSV limit {CSV_MAX_ROWS}; use start_long_capture (npz)"
        else:
            t = ref[0] + np.arange(ref[2]) * ref[1]
            res["csv_saved"] = _save_csv(save_csv_path, "time_s," + ",".join(names), [t, *cols])
    return res


_FORBIDDEN_SCPI = re.compile(
    r"ACQ(UIRE)?:POIN(T)?:MAX|TIM(EBASE)?:ROLL|EXP(ORT)?:WAV(EFORM)?:SAVE|HCOP:IMM", re.I)


def _refuse_hazard(command: str) -> None:
    if _FORBIDDEN_SCPI.search(command.replace(" ", "")):
        raise ValueError(
            "Command blocked: it is known to hang the scope or open a dialog (docs/NOTES.md). "
            "Use screenshot / start_long_capture instead."
        )


@mcp.tool()
def scpi_query(command: str, timeout_s: float = 10.0) -> dict:
    """Send a raw SCPI query (must end with '?') and return the response text. Errors are reported from SYST:ERR."""
    _refuse_hazard(command)
    try:
        return {"command": command, "response": rto().q(command, timeout=timeout_s)}
    except ScpiError as e:
        return {"command": command, "error": str(e)}


@mcp.tool()
def scpi_write(command: str) -> dict:
    """Send a raw SCPI command (no response expected) and report any instrument error it caused."""
    _refuse_hazard(command)
    try:
        rto().w(command)
        return {"command": command, "ok": True}
    except ScpiError as e:
        return {"command": command, "ok": False, "error": str(e)}


@mcp.tool()
def go_local() -> dict:
    """Release remote control: return the scope to front-panel (local) operation and close the connection.

    Use when the user wants to operate the scope by hand. The next scope command reconnects and puts
    it back into remote mode automatically.
    """
    rto().io.go_local()
    return {"ok": True, "message": "Scope returned to local control"}


@mcp.tool()
def get_errors() -> dict:
    """Read and clear the instrument error queue."""
    return {"errors": rto().io.errors()}


def _parse_digital_list(channels: list[str] | None) -> list[int]:
    out: list[int] = []
    for c in channels or []:
        s = str(c).strip()
        if "-" in s:
            a, b = s.split("-", 1)
            out += list(range(parse_digital(a), parse_digital(b) + 1))
        else:
            out.append(parse_digital(s))
    return sorted(set(out))


@mcp.tool()
def start_long_capture(
    duration_s: float,
    output_path: str,
    analog_channels: list[str] | None = None,
    digital_channels: list[str] | None = None,
    sample_rate: float | None = None,
    start: str = "immediate",
    trigger_timeout_s: float = 60.0,
    pre_trigger_pct: float = 0.0,
    file_format: str = "npz",
    restore_settings: bool = True,
) -> dict:
    """Capture several analog + digital channels for a long time (e.g. 60 s) straight into a file.

    Runs in the background and returns immediately with a job_id; poll capture_status(job_id, wait_s)
    until state is "done". Only a compact per-channel summary is returned, never the samples, so the
    chat stays small. While it runs, all other scope tools are blocked.

    It is ONE gapless acquisition spanning duration_s (timebase = duration/10 per div). The sample
    rate is limited by memory: up to 200 Msa per channel with 1-2 analog channels and no digital
    channels (~3.3 MSa/s for 60 s); 100 Msa when 3-4 analog channels or any digital channel is used
    (~1.7 MSa/s for 60 s). Analog channels not listed are switched
    off during the capture to maximise memory.

    analog_channels: e.g. ["CH1","CH2"]. digital_channels: e.g. ["D0-D7","D12"].
    sample_rate: desired Sa/s (None = highest the memory allows).
    start: "immediate" (force trigger right away) or "trigger" (wait up to trigger_timeout_s for the
      currently configured trigger).
    pre_trigger_pct: share of the record before the trigger (0-100).
    file_format: "npz" (default; numpy archive, float32 volts / uint8 bits, compact and fast) or
      "csv" (human readable, large and slow; limited to 20M rows).
    output_path: file on this PC; a <file>.json with metadata + summary is written next to it.
    restore_settings: put timebase / record length / channel states back afterwards.
    """
    analog = sorted({parse_channel(c) for c in (analog_channels or [])})
    digital = _parse_digital_list(digital_channels)
    if not analog and not digital:
        raise ValueError("Specify at least one analog or digital channel")
    if duration_s <= 0:
        raise ValueError("duration_s must be > 0")
    if start not in ("immediate", "trigger"):
        raise ValueError("start must be 'immediate' or 'trigger'")
    fmt = file_format.lower()
    if fmt not in ("npz", "csv"):
        raise ValueError("file_format must be 'npz' or 'csv'")
    if not 0 <= pre_trigger_pct <= 100:
        raise ValueError("pre_trigger_pct must be 0-100")
    out = Path(output_path).expanduser()
    if out.suffix.lower() != f".{fmt}":
        out = out.with_suffix(f".{fmt}")
    if fmt == "csv":
        cap = CSV_MAX_ROWS
        if sample_rate is None or sample_rate * duration_s > cap:
            sample_rate = cap / duration_s
    params = {
        "duration_s": duration_s,
        "output_path": str(out.resolve()),
        "analog": analog,
        "digital": digital,
        "digital_bus": 1,
        "sample_rate": sample_rate,
        "start": start,
        "trigger_timeout_s": trigger_timeout_s,
        "pre_trigger_pct": pre_trigger_pct,
        "format": fmt,
        "restore_settings": restore_settings,
    }
    rto()  # raises if another capture is running
    job = captures.start(params)
    return {
        "job_id": job.id,
        "state": job.state,
        "output_path": params["output_path"],
        "hint": f"Call capture_status('{job.id}', wait_s=55) repeatedly; expect roughly "
                f"{duration_s:.0f}s acquisition + transfer time.",
    }


@mcp.tool()
async def capture_status(job_id: str | None = None, wait_s: float = 0.0) -> dict:
    """State of a long capture (latest job if job_id is omitted).

    wait_s (max 55): block up to this long until the job finishes, to avoid rapid polling.
    States: configuring, waiting_trigger, acquiring, transferring, analyzing, writing, done, error,
    cancelled. When done, includes the file path, metadata and per-channel summary.
    """
    import anyio

    if not captures.jobs:
        return {"error": "No capture has been started"}
    job = captures.jobs.get(job_id) if job_id else list(captures.jobs.values())[-1]
    if job is None:
        return {"error": f"Unknown job_id {job_id}", "known": list(captures.jobs)}
    deadline = anyio.current_time() + min(max(wait_s, 0.0), 55.0)
    while job.active and anyio.current_time() < deadline:
        await anyio.sleep(0.5)
    return job.info()


@mcp.tool()
def cancel_capture(job_id: str | None = None) -> dict:
    """Cancel the running long capture (stops the acquisition; settings are restored)."""
    job = captures.active_job()
    if job is None or (job_id and job.id != job_id):
        return {"ok": False, "error": "No matching capture is running"}
    job.cancel.set()
    return {"ok": True, "job_id": job.id, "message": "Cancellation requested"}


@mcp.tool()
def analyze_capture_file(
    path: str,
    channels: list[str] | None = None,
    t_start_s: float | None = None,
    t_stop_s: float | None = None,
    max_points: int = 0,
    max_transitions: int = 20,
    save_csv_path: str | None = None,
) -> dict:
    """Analyze a capture file (.npz from start_long_capture) without loading it into the chat.

    Optionally restrict to a time window [t_start_s, t_stop_s] (seconds, trigger = 0). Per channel it
    returns statistics, edge counts, frequency estimate, and up to max_transitions transitions.
    max_points > 0 adds a min/max-decimated [time, value] list. save_csv_path exports just the
    selected window/channels to CSV (use to hand a small piece to other tools).
    """
    arrays = load_npz_mmap(path)
    t0, dt = float(arrays["t0"]), float(arrays["dt"])
    meta = json.loads(bytes(np.asarray(arrays["meta_json"])).decode()) if "meta_json" in arrays else {}
    names = meta.get("channels") or [k for k in arrays if k not in ("t0", "dt", "meta_json")]
    if channels:
        want = []
        for c in channels:
            s = str(c).strip().upper()
            if s.startswith("D") and "-" in s:
                want += [f"D{d}" for d in _parse_digital_list([s])]
            elif s.startswith("D") and not s.startswith("DIG"):
                want.append(f"D{parse_digital(s)}")
            else:
                want.append(f"CH{parse_channel(s)}")
        missing = [w for w in want if w not in names]
        if missing:
            raise ValueError(f"Channels {missing} not in file (has {names})")
        names = want
    def window(name: str):
        c_t0 = float(arrays[f"{name}_t0"]) if f"{name}_t0" in arrays else t0
        c_dt = float(arrays[f"{name}_dt"]) if f"{name}_dt" in arrays else dt
        n = len(arrays[name])
        a = 0 if t_start_s is None else int(np.clip(np.ceil((t_start_s - c_t0) / c_dt), 0, n))
        b = n if t_stop_s is None else int(np.clip(np.floor((t_stop_s - c_t0) / c_dt) + 1, a, n))
        return a, b, c_t0, c_dt, n

    a0, b0, _, _, n0 = window(names[0])
    res = {
        "file": str(Path(path).resolve()),
        "file_time_range_s": [round(t0, 12), round(t0 + n0 * dt, 12)],
        "window_s": [round(t0 + a0 * dt, 12), round(t0 + b0 * dt, 12)],
        "channels": {},
    }
    spans = {}
    for name in names:
        a, b, c_t0, c_dt, _ = window(name)
        spans[name] = (a, b, c_t0, c_dt)
        v = arrays[name][a:b]
        wt0 = c_t0 + a * c_dt
        if name.startswith("CH"):
            info = analyze_analog(v, wt0, c_dt, max_transitions)
        else:
            info = analyze_digital(v, wt0, c_dt, max_transitions)
        info["sample_rate"] = _r(1.0 / c_dt)
        if max_points > 0:
            pts, method = decimate(v, wt0, c_dt, max(10, max_points))
            info["decimation"] = method
            info["points"] = pts
        res["channels"][name] = info
    if save_csv_path:
        lens = {nm: s[1] - s[0] for nm, s in spans.items()}
        dts = {s[3] for s in spans.values()}
        if len(dts) > 1:
            res["csv_error"] = "Selected channels have different sample rates; export them separately."
        elif max(lens.values()) > CSV_MAX_ROWS:
            res["csv_error"] = f"Window has {max(lens.values())} rows; limit is {CSV_MAX_ROWS}. Narrow the time window."
        else:
            a, b, c_t0, c_dt = spans[names[0]]
            m = min(lens.values())
            t = c_t0 + (a + np.arange(m)) * c_dt
            res["csv_saved"] = _save_csv(
                save_csv_path, "time_s," + ",".join(names),
                [t] + [np.asarray(arrays[nm][spans[nm][0]:spans[nm][0] + m], dtype=np.float64) for nm in names],
            )
    return res


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
