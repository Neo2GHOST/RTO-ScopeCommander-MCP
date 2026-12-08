import re
import time

import numpy as np

from .scpi import ScpiConnection, ScpiError

SCREENSHOT_TMP = "C:\\Temp\\rto_mcp_screenshot.png"

# Largest live CHANn:DATA? block this firmware is known to start (docs/NOTES.md section 8);
# deeper records are read through the instrument's export file.
LIVE_READ_MAX = 2_000_000
# EXPort:WAVeform:SAVE is synchronous and silences the SCPI engine (22 s for 3e7 points).
EXPORT_WAIT_S = 300.0


class NoDataError(ScpiError):
    pass


def parse_channel(ch) -> int:
    if isinstance(ch, int):
        n = ch
    else:
        m = re.fullmatch(r"\s*(?:CH|CHAN|CHANNEL|C)?\s*([1-4])(?:W1)?\s*", str(ch), re.I)
        if not m:
            raise ValueError(f"Invalid analog channel '{ch}', use 1-4 or CH1-CH4")
        n = int(m.group(1))
    if not 1 <= n <= 4:
        raise ValueError(f"Analog channel must be 1-4, got {n}")
    return n


def parse_digital(ch) -> int:
    if isinstance(ch, int):
        n = ch
    else:
        m = re.fullmatch(r"\s*(?:D|DIG|DIGITAL)?\s*(\d{1,2})\s*", str(ch), re.I)
        if not m:
            raise ValueError(f"Invalid digital channel '{ch}', use 0-15 or D0-D15")
        n = int(m.group(1))
    if not 0 <= n <= 15:
        raise ValueError(f"Digital channel must be 0-15, got {n}")
    return n


def to_float(s: str):
    try:
        return float(s)
    except (TypeError, ValueError):
        return s


def _round(x, sig=6):
    if x is None:
        return None
    x = float(x)
    if not np.isfinite(x):
        return None
    return float(f"{x:.{sig}g}")


class RTO:
    def __init__(self, host: str, port: int = 5025, timeout: float = 10.0, display_update: bool = True):
        init = ("SYST:DISP:UPD ON",) if display_update else ()
        self.io = ScpiConnection(host, port, timeout, init_cmds=init)

    def q(self, cmd: str, timeout: float | None = None) -> str:
        return self.io.query(cmd, timeout)

    def w(self, cmd: str) -> None:
        self.io.write(cmd)

    def q_safe(self, cmd: str):
        try:
            return to_float(self.q(cmd, timeout=3))
        except (ScpiError, OSError) as e:
            return f"<error: {e}>"

    def is_running(self) -> bool:
        return (int(float(self.q("STAT:OPER:COND?"))) & 16) != 0

    def wait_acquisition(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.is_running():
                return True
            time.sleep(0.1)
        return False

    def single(self, timeout: float, force_on_timeout: bool) -> dict:
        # Same sequence as CaptureManager._acquire: after SING the scope arms for ~3 s (bit 8 clear,
        # TRIG:FORC is rejected with -200); only a set bit 8 means "waiting for trigger".
        self.w("STOP")
        rng = float(self.q("TIM:RANG?"))
        self.w("SING")
        t0 = time.monotonic()
        trig_deadline = t0 + timeout
        seen_wait = forced = False
        last_force = 0.0
        end = t0 + timeout + rng * 1.5 + 60
        while time.monotonic() < end:
            st = int(float(self.q("STAT:OPER:COND?")))
            now = time.monotonic()
            if not st & 16:
                return {"triggered": not forced, "forced": forced}
            if st & 8:
                seen_wait = True
                if not force_on_timeout and now > trig_deadline:
                    break
                if force_on_timeout and now > trig_deadline and now - last_force > 1.0:
                    self.w("TRIG:FORC")
                    forced = True
                    last_force = now
            elif seen_wait:
                seen_wait = False
                end = max(end, now + rng * 1.5 + 30)
            time.sleep(0.2)
        self.w("STOP")
        return {"triggered": False, "forced": False, "message": f"No trigger within {timeout}s; acquisition stopped"}

    def waveform_header(self, source_cmd: str) -> tuple[float, float, int, int]:
        parts = self.q(f"{source_cmd}:DATA:HEAD?").split(",")
        return float(parts[0]), float(parts[1]), int(float(parts[2])), int(float(parts[3]))

    def fetch_analog_values(self, ch: int, want: int, tag: str, progress=None) -> np.ndarray:
        """Stopped record of one analog channel as float32 volts: live up to LIVE_READ_MAX, else export file."""
        self.w("FORM REAL,32")
        if want <= LIVE_READ_MAX:
            return np.frombuffer(self.io.query_block(f"CHAN{ch}:DATA?", timeout=120), dtype="<f4")
        base = f"C:\\Temp\\rto_mcp_{tag}"
        self.w(f"EXPort:WAVeform:SOURce C{ch}W1")
        self.w("EXPort:WAVeform:SCOPe WFM")
        self.w("EXPort:WAVeform:RAW ON")
        self.w(f'EXPort:WAVeform:NAME "{base}"')
        if progress:
            progress("the instrument is writing the record to its disk")
        old = self.io.timeout
        self.io.timeout = max(old, EXPORT_WAIT_S)
        try:
            self.w("EXPort:WAVeform:SAVE")
            if progress:
                progress(f"reading {base}.Wfm.bin")
            raw = self.io.query_block(f'MMEM:DATA? "{base}.Wfm.bin"', timeout=EXPORT_WAIT_S)
        finally:
            self.io.timeout = old
            for ext in (".Wfm.bin", ".bin"):
                self.io.write(f'MMEM:DELete "{base}{ext}"', check=False)
        item = int.from_bytes(raw[:4], "little")
        count = int.from_bytes(raw[4:8], "little")
        if item != 4:
            raise ScpiError(f"CH{ch}: export file item size is {item} B, expected 4")
        off = len(raw) - count * item
        if off < 0:
            raise ScpiError(f"CH{ch}: export file of {len(raw)} B cannot hold {count} values of {item} B")
        v = np.frombuffer(raw[off:off + count * item], dtype="<f4")
        if count != want:
            raise ScpiError(f"CH{ch}: the record holds {want} values but the export file has {count}")
        if not np.isfinite(v).all():
            raise ScpiError(f"CH{ch}: {int(np.count_nonzero(~np.isfinite(v)))} of {v.size} exported values are not finite")
        return v

    def fetch_analog(self, ch: int, max_samples: int) -> tuple[np.ndarray, np.ndarray, dict]:
        if self.q(f"CHAN{ch}:STAT?") not in ("1", "ON"):
            raise ScpiError(f"Channel {ch} is disabled; enable it first with configure_channel")
        xstart, xstop, n, vps = self.waveform_header(f"CHAN{ch}")
        if n * vps > max_samples:
            raise ScpiError(
                f"Stored waveform has {n * vps} samples, above the memory limit {max_samples} "
                "(RTO_MAX_TRANSFER_SAMPLES) of this PC."
            )
        try:
            v = self.fetch_analog_values(ch, n * vps, f"get_ch{ch}")
        except ScpiError as e:
            if "Expected binary block" not in str(e):
                raise
            raise NoDataError(
                f"CH{ch} has no waveform data available: the waveform buffer is empty/invalid because the "
                f"scope is armed without a completed acquisition (trigger: {self.trigger_description()}) "
                "or settings changed since the last acquisition. Retry with acquire_first=true (takes a "
                "fresh single acquisition, forcing the trigger if needed), or fix the trigger."
            ) from None
        meta = {"x_start": xstart, "x_stop": xstop, "record_length": n, "values_per_sample": vps,
                "read_path": "export file" if n * vps > LIVE_READ_MAX else "live data query"}
        if vps == 2:
            v = v.reshape(-1, 2).mean(axis=1, dtype=np.float32)
            meta["note"] = "Envelope/peak data: min/max pairs averaged"
        if len(v) == 0:
            raise ScpiError(f"CH{ch}: no waveform data")
        return v, xstart, (xstop - xstart) / len(v), meta

    def fetch_digital(self, d: int, max_samples: int) -> tuple[np.ndarray, np.ndarray, dict]:
        # DIG<m>:DATA:HEAD? sent before DIG<m>:DATA? makes the data come back all zeros
        # (firmware 1.47.2.10), so the header is read after the data.
        if self.q(f"BUS1:PAR:BIT{d}:STAT?").strip() not in ("1", "ON"):
            raise NoDataError(
                f"D{d} is not enabled (BUS1:PAR:BIT{d}:STAT is OFF); a DIG{d}:DATA? query would not be "
                "answered. Enable it with configure_digital and take a new acquisition."
            )
        if self.is_running():
            raise NoDataError(
                f"D{d}: the scope is acquiring/armed, a digital read would block. "
                "Stop it or retry with acquire_first=true."
            )
        self.w("FORM REAL,32")
        try:
            raw = self.io.query_block(f"DIG{d}:DATA?", timeout=120)
        except ScpiError as e:
            if "Expected binary block" not in str(e):
                raise
            raise NoDataError(
                f"D{d} has no data available (scope armed, channel not enabled, or settings changed "
                "since the last acquisition). Retry with acquire_first=true."
            ) from None
        try:
            xstart, xstop, n, vps = self.waveform_header(f"DIG{d}")
        except ScpiError as e:
            raise ScpiError(
                f"Digital channel D{d} has no data ({e}). Enable it with configure_digital and make sure "
                "the MSO logic probe is connected and an acquisition has run."
            )
        if len(raw) // 4 > max_samples:
            raise ScpiError(f"Record has {len(raw) // 4} samples, above max_transfer_samples={max_samples}")
        v = (np.frombuffer(raw, dtype="<f4") > 0.5).astype(np.uint8)
        if len(v) == 0 or (len(v) < n and n <= 100_000_000):
            raise ScpiError(
                f"D{d} returned {len(v)} of {n} samples: the last acquisition was taken before this "
                "channel was enabled. Run single_acquisition and read again."
            )
        meta = {"x_start": xstart, "x_stop": xstop, "record_length": n}
        if len(v) < n:
            meta["note"] = f"Scope delivered decimated digital data ({len(v)} of {n} samples)"
        return v, xstart, (xstop - xstart) / len(v), meta

    def trigger_description(self) -> str:
        src = self.q_safe("TRIG1:SOUR?")
        idx = {"CHAN1": 1, "CHAN2": 2, "CHAN3": 3, "CHAN4": 4, "EXT": 5}.get(str(src), 1)
        return (f"{self.q_safe('TRIG:MODE?')} mode, {self.q_safe('TRIG1:TYPE?')} on {src} "
                f"{self.q_safe('TRIG1:EDGE:SLOP?')} at {self.q_safe(f'TRIG1:LEV{idx}?')} V")

    def acquisition_info(self, source_cmd: str | None = None) -> dict:
        """Run state plus a staleness check of the stored waveform (for warnings to the AI)."""
        # Bit 8 (waiting for trigger) is only set after a ~3 s arming phase following any re-arm,
        # so OR several samples and also consider the trigger mode.
        st = 0
        for i in range(6):
            st |= int(float(self.q("STAT:OPER:COND?")))
            if i < 5:
                time.sleep(0.1)
        if not st & 16:
            st &= ~8
        mode = str(self.q_safe("TRIG:MODE?"))
        info = {"running": bool(st & 16), "waiting_for_trigger": bool(st & 8), "trigger_mode": mode}
        warnings = []
        if st & 16 and (st & 8 or mode.startswith("NORM")):
            trig = self.trigger_description()
            if st & 8:
                warnings.append(
                    f"Scope is waiting for a trigger ({trig}) that does not occur, so no new data is "
                    "acquired; waveform data/measurements are stale or invalid."
                )
            else:
                warnings.append(
                    f"Trigger is in NORMAL mode ({trig}): nothing is acquired until this trigger occurs. If "
                    "results are null/zero or data is missing, the trigger is not firing."
                )
            warnings.append(
                "Fix: configure_trigger (level/source, or mode='AUTO'), or call the tool again with "
                "acquire_first=true / single_acquisition(force_trigger_on_timeout=true)."
            )
        if source_cmd:
            try:
                n = int(float(self.q(f"{source_cmd}:DATA:HEAD?").split(",")[2]))
                rec = int(float(self.q("ACQ:POIN?")))
                info["stored_samples"] = n
                if n != rec:
                    warnings.append(
                        f"Stored waveform ({n} samples) does not match the current record length ({rec}); "
                        "it is from an earlier acquisition with other settings. Acquire again for fresh data."
                    )
            except (ScpiError, ValueError, IndexError):
                pass
        if warnings:
            info["warnings"] = warnings
        return info

    def screenshot(self) -> bytes:
        prev_dest = self.q_safe("HCOP:DEST?")
        self.w("HCOP:DEST 'MMEM'")
        self.w("HCOP:DEV:LANG PNG")
        self.w(f"MMEM:NAME '{SCREENSHOT_TMP}'")
        self.q("HCOP:IMM;*OPC?", timeout=20)
        data = self.io.query_block(f"MMEM:DATA? '{SCREENSHOT_TMP}'")
        try:
            self.w(f"MMEM:DEL '{SCREENSHOT_TMP}'")
        except ScpiError:
            pass
        if isinstance(prev_dest, str) and not prev_dest.startswith("<") and prev_dest.strip("'\"") != "MMEM":
            try:
                self.w(f"HCOP:DEST '{prev_dest.strip(chr(39) + chr(34))}'")
            except ScpiError:
                pass
        return data




# ---------------------------------------------------------------------------
# Analysis helpers. All work on (values, t0, dt) and process data in chunks so
# they stay usable on 100M+ sample records.
# ---------------------------------------------------------------------------

CHUNK = 8_000_000


def decimate(v: np.ndarray, t0: float, dt: float, max_points: int) -> tuple[list, str]:
    n = len(v)
    if n <= max_points:
        return [[_round(t0 + i * dt, 9), _round(x, 5)] for i, x in enumerate(v)], "none"
    buckets = max(1, max_points // 2)
    k = n // buckets
    body = np.asarray(v[: buckets * k]).reshape(buckets, k)
    i_min = body.argmin(axis=1) + np.arange(buckets) * k
    i_max = body.argmax(axis=1) + np.arange(buckets) * k
    idx = np.sort(np.unique(np.concatenate([i_min, i_max])))
    pts = [[_round(t0 + int(i) * dt, 9), _round(v[int(i)], 5)] for i in idx]
    return pts, f"min/max per bucket ({buckets} buckets of {k} samples)"


def _edge_scan(level_chunks, t0: float, dt: float, max_transitions: int) -> dict:
    """level_chunks yields int8 arrays of 1/0/-1 (-1 = undecided, keep previous level)."""
    carry = None
    pos = 0
    n_rise = n_fall = 0
    first_rise = last_rise = None
    high = 0
    total = 0
    initial = None
    transitions: list = []
    for lv in level_chunks:
        m = len(lv)
        if m == 0:
            continue
        if lv[0] < 0:
            lv = lv.copy()
            lv[0] = carry if carry is not None else 0
        idx = np.where(lv >= 0, np.arange(m), 0)
        np.maximum.accumulate(idx, out=idx)
        filled = lv[idx]
        if initial is None:
            initial = int(filled[0])
            carry = initial
        d = np.diff(filled, prepend=np.int8(carry))
        r = np.flatnonzero(d > 0)
        f = np.flatnonzero(d < 0)
        n_rise += len(r)
        n_fall += len(f)
        if len(r):
            if first_rise is None:
                first_rise = pos + int(r[0])
            last_rise = pos + int(r[-1])
        if len(transitions) < max_transitions:
            ch = np.flatnonzero(d)[: max_transitions - len(transitions)]
            transitions += [[_round(t0 + (pos + int(i)) * dt, 9), int(filled[i])] for i in ch]
        high += int(filled.sum(dtype=np.int64))
        total += m
        carry = int(filled[-1])
        pos += m
    res = {
        "initial_level": initial,
        "final_level": carry,
        "high_fraction_pct": _round(100.0 * high / total, 4) if total else None,
        "rising_edges": n_rise,
        "falling_edges": n_fall,
    }
    if n_rise >= 2:
        per = (last_rise - first_rise) * dt / (n_rise - 1)
        res["period_est"] = _round(per)
        res["frequency_est"] = _round(1.0 / per) if per > 0 else None
    if max_transitions > 0:
        res["transitions"] = transitions
        if n_rise + n_fall > len(transitions):
            res["transitions_truncated"] = True
    return res


def analyze_analog(v: np.ndarray, t0: float, dt: float, max_transitions: int = 0) -> dict:
    n = len(v)
    if n == 0:
        return {}
    vmin, vmax = np.inf, -np.inf
    s = s2 = 0.0
    for a in range(0, n, CHUNK):
        c = np.asarray(v[a : a + CHUNK], dtype=np.float64)
        vmin, vmax = min(vmin, c.min()), max(vmax, c.max())
        s += c.sum()
        s2 += np.dot(c, c)
    mean = s / n
    var = max(s2 / n - mean * mean, 0.0)
    step = max(1, n // 2_000_000)
    low, high = np.percentile(np.asarray(v[::step], dtype=np.float64), [2, 98])
    res = {
        "samples": int(n),
        "dt": _round(dt),
        "min": _round(vmin),
        "max": _round(vmax),
        "peak_to_peak": _round(vmax - vmin),
        "mean": _round(mean),
        "rms": _round(np.sqrt(s2 / n)),
        "ac_rms": _round(np.sqrt(var)),
        "low_level_est": _round(low),
        "high_level_est": _round(high),
    }
    amp = high - low
    if amp < 1e-6:
        return res
    mid, hyst = (high + low) / 2, 0.1 * amp

    def chunks():
        for a in range(0, n, CHUNK):
            c = np.asarray(v[a : a + CHUNK])
            yield np.where(c > mid + hyst, 1, np.where(c < mid - hyst, 0, -1)).astype(np.int8)

    edge = _edge_scan(chunks(), t0, dt, max_transitions)
    edge.pop("initial_level", None)
    edge.pop("final_level", None)
    if "high_fraction_pct" in edge:
        edge["duty_cycle_est_pct"] = edge.pop("high_fraction_pct")
    res.update(edge)
    return res


def analyze_digital(v: np.ndarray, t0: float, dt: float, max_transitions: int) -> dict:
    n = len(v)
    if n == 0:
        return {}

    def chunks():
        for a in range(0, n, CHUNK):
            yield (np.asarray(v[a : a + CHUNK]) != 0).astype(np.int8)

    return {"samples": int(n), **_edge_scan(chunks(), t0, dt, max_transitions)}
