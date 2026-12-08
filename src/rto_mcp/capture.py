"""Long single-shot captures of several channels, streamed to a file on this PC.

The RTO cannot stream continuously over LAN, so a "long capture" is one gapless acquisition whose
record spans the whole duration (timebase = duration / 10 div). The sample rate is therefore
limited by acquisition memory (RTO1024 with B102: up to 200 Msa with 1-2 analog channels,
100 Msa with 3-4). The data is transferred channel by channel and written straight to disk,
and only a compact summary is returned to the AI.

The data is not handed over by the SCPI data port however large the block is. Measured on
this instrument (1.47.2.10) on 2026-11-14: live blocks of 0.4, 4 and 8 MB cross at
55-60 MB/s, a block of 20 MB is never started - not slowly, not at all: no byte arrives and
the instrument finally reports -200,"Execution error". This firmware has no partial read to
work around it with; TRACe:DATA?, WAVeform:POINt and DATa:STARt/STOP appear in the
instrument's own help tree but answer -113,"Undefined header" here. What does exist is the
export subsystem: the instrument writes a selected trace to a file on its own storage
(EXPort:WAVeform RAW + NAME + SAVE) and that file is fetched with MMEMory:DATA? - 120 MB of
it in 1.0 s, ~122 MB/s. The two paths give the same measurements: on the same record the
means agreed to 15 uA out of 68.5 mA and the RMS to 2e-8 relative, only individual samples
differ by LSB rounding. So records are read live up to LIVE_READ_MAX points and through an
export file above it.
"""

import json
import threading
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from .instrument import LIVE_READ_MAX, RTO, analyze_analog, analyze_digital
from .scpi import ScpiError

CSV_MAX_ROWS = 20_000_000
MAX_RECORD = 200_000_000
MAX_RECORD_WITH_DIGITAL = 100_000_000



@dataclass
class CaptureJob:
    id: str
    params: dict
    state: str = "starting"
    detail: str = ""
    started: float = field(default_factory=time.time)
    finished: float | None = None
    result: dict | None = None
    error: str | None = None
    cancel: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None

    def set(self, state: str, detail: str = "") -> None:
        self.state, self.detail = state, detail

    @property
    def active(self) -> bool:
        return self.state not in ("done", "error", "cancelled")

    def info(self) -> dict:
        d = {
            "job_id": self.id,
            "state": self.state,
            "detail": self.detail,
            "elapsed_s": round((self.finished or time.time()) - self.started, 1),
            "params": self.params,
        }
        if self.error:
            d["error"] = self.error
        if self.result:
            d["result"] = self.result
        return d


class Cancelled(Exception):
    pass


# ---------------------------------------------------------------------------
# NPZ writing/reading with memory mapping (uncompressed zip of .npy members)
# ---------------------------------------------------------------------------

def _npz_add(zf: zipfile.ZipFile, name: str, arr: np.ndarray) -> None:
    with zf.open(name + ".npy", "w", force_zip64=True) as f:
        np.lib.format.write_array(f, np.asarray(arr), allow_pickle=False)


def load_npz_mmap(path: str) -> dict[str, np.ndarray]:
    """Open every array of an uncompressed .npz as a read-only memmap (falls back to np.load)."""
    out: dict[str, np.ndarray] = {}
    with zipfile.ZipFile(path) as zf, open(path, "rb") as fh:
        for info in zf.infolist():
            if not info.filename.endswith(".npy"):
                continue
            name = info.filename[:-4]
            if info.compress_type != zipfile.ZIP_STORED:
                out[name] = np.load(zf.open(info), allow_pickle=False)
                continue
            fh.seek(info.header_offset)
            local = fh.read(30)
            n_name = int.from_bytes(local[26:28], "little")
            n_extra = int.from_bytes(local[28:30], "little")
            fh.seek(info.header_offset + 30 + n_name + n_extra)
            version = np.lib.format.read_magic(fh)
            if version == (1, 0):
                shape, fortran, dtype = np.lib.format.read_array_header_1_0(fh)
            else:
                shape, fortran, dtype = np.lib.format.read_array_header_2_0(fh)
            offset = fh.tell()
            if dtype.hasobject:
                raise ValueError(f"{name}: object arrays not supported")
            if int(np.prod(shape)) == 0 or len(shape) == 0:
                fh.seek(offset)
                out[name] = np.fromfile(fh, dtype=dtype, count=max(1, int(np.prod(shape)))).reshape(shape)
            else:
                out[name] = np.memmap(path, dtype=dtype, mode="r", offset=offset, shape=shape,
                                      order="F" if fortran else "C")
    return out


# ---------------------------------------------------------------------------
# Capture
# ---------------------------------------------------------------------------

class CaptureManager:
    def __init__(self, rto_factory):
        self._rto_factory = rto_factory
        self.jobs: dict[str, CaptureJob] = {}
        self._lock = threading.Lock()

    def active_job(self) -> CaptureJob | None:
        for j in self.jobs.values():
            if j.active:
                return j
        return None

    def start(self, params: dict) -> CaptureJob:
        with self._lock:
            if (j := self.active_job()) is not None:
                raise RuntimeError(f"Capture {j.id} is still running ({j.state}); wait or cancel it first")
            job = CaptureJob(id=uuid.uuid4().hex[:8], params=params)
            self.jobs[job.id] = job
            job.thread = threading.Thread(target=self._run, args=(job,), daemon=True)
            job.thread.start()
            return job

    # -- worker -------------------------------------------------------------

    def _run(self, job: CaptureJob) -> None:
        r: RTO = self._rto_factory()
        saved: list[str] = []
        try:
            r.io.errors()
            saved = self._save_settings(r, job.params)
            self._configure(r, job)
            acq = self._acquire(r, job)
            result = self._transfer_and_write(r, job, acq)
            job.result = result
            job.set("done", f"Saved {result['file']}")
        except Cancelled:
            try:
                r.w("STOP")
            except Exception:
                pass
            job.set("cancelled", "Cancelled by request")
        except Exception as e:  # noqa: BLE001 - report everything to the client
            job.error = f"{type(e).__name__}: {e}"
            try:
                r.w("STOP")
            except Exception:
                pass
            job.set("error", job.error)
        finally:
            if job.params.get("restore_settings", True) and saved:
                for c in saved:
                    try:
                        r.w(c)
                    except Exception:
                        pass
            job.finished = time.time()

    @staticmethod
    def _save_settings(r: RTO, p: dict) -> list[str]:
        """Return SCPI commands that restore the settings this capture changes."""
        cmds = []

        def keep(query: str, setter: str, quote: bool = False):
            val = r.q(query)
            cmds.append(f"{setter} '{val}'" if quote else f"{setter} {val}")

        keep("TIM:SCAL?", "TIM:SCAL")
        keep("TIM:REF?", "TIM:REF")
        keep("TIM:POS?", "TIM:POS")
        for n in range(1, 5):
            keep(f"CHAN{n}:STAT?", f"CHAN{n}:STAT")
        bus = p["digital_bus"]
        for d in p["digital"]:
            on = r.q(f"BUS{bus}:PAR:BIT{d}:STAT?")
            cmds.append(f"BUS{bus}:PAR:BIT{d}:STAT {on}")
        auto = r.q("ACQ:POIN:AUTO?")
        if auto.upper().startswith("RECL"):
            keep("ACQ:POIN?", "ACQ:POIN")
            cmds.append(f"ACQ:POIN:AUTO {auto}")
        else:
            cmds.append(f"ACQ:POIN:AUTO {auto}")
            keep("ACQ:SRAT?", "ACQ:SRAT")
        cmds.append("RUN" if r.is_running() else "STOP")
        return cmds

    @staticmethod
    def _check_cancel(job: CaptureJob) -> None:
        if job.cancel.is_set():
            raise Cancelled()

    def _configure(self, r: RTO, job: CaptureJob) -> None:
        p = job.params
        job.set("configuring")
        r.w("STOP")
        for n in range(1, 5):
            r.w(f"CHAN{n}:STAT {'ON' if n in p['analog'] else 'OFF'}")
        for d in p["digital"]:
            r.w(f"BUS{p['digital_bus']}:PAR:BIT{d}:STAT ON")
        r.w("ACQ:POIN:AUTO RECL")
        r.w(f"TIM:SCAL {p['duration_s'] / 10.0}")
        r.w(f"TIM:REF {p['pre_trigger_pct']}")
        r.w("TIM:POS 0")
        limit = MAX_RECORD_WITH_DIGITAL if p["digital"] else MAX_RECORD
        want = limit if p["sample_rate"] is None else int(p["sample_rate"] * p["duration_s"])
        want = max(1000, min(want, limit))
        last_err = None
        while want >= 1000:
            try:
                r.w(f"ACQ:POIN {want}")
                break
            except ScpiError as e:
                last_err = e
                want //= 2
        else:
            raise ScpiError(f"Could not set record length: {last_err}")
        self._check_cancel(job)

    def _status(self, r: RTO) -> int:
        return int(float(r.q("STAT:OPER:COND?")))

    def _acquire(self, r: RTO, job: CaptureJob) -> dict:
        p = job.params
        rec = int(float(r.q("ACQ:POIN?")))
        srate = float(r.q("ACQ:SRAT?"))
        rng = float(r.q("TIM:RANG?"))
        job.params["actual"] = {"record_length": rec, "sample_rate": srate, "range_s": rng}

        # STAT:OPER:COND bit 16 = acquisition running, bit 8 = waiting for trigger. After SING the
        # scope first arms (fills pre-trigger, ~3 s, bit 8 still clear); TRIG:FORC is ignored then.
        pre_time = rng * p["pre_trigger_pct"] / 100.0
        r.w("SING")
        armed = time.monotonic()
        job.set("arming", "Preparing acquisition")
        arm_limit = armed + pre_time + 30
        trig_deadline = armed + pre_time + (p["trigger_timeout_s"] if p["start"] == "trigger" else 30)
        seen_wait = False
        triggered_at = None
        last_force = 0.0
        while True:
            self._check_cancel(job)
            st = self._status(r)
            now = time.monotonic()
            if not (st & 16):
                triggered_at = now
                break
            if st & 8:
                if not seen_wait:
                    seen_wait = True
                    job.set("waiting_trigger", "Forcing trigger" if p["start"] == "immediate" else "Armed")
                if p["start"] == "immediate" and now - last_force > 1.0:
                    r.w("TRIG:FORC")
                    last_force = now
            elif seen_wait or now > arm_limit:
                triggered_at = now
                break
            if now > trig_deadline:
                raise TimeoutError("No trigger occurred" if p["start"] == "trigger"
                                   else "Forced trigger was not accepted")
            time.sleep(0.2)

        post = rng * (1 - p["pre_trigger_pct"] / 100.0)
        end_deadline = triggered_at + post * 1.5 + 60
        while True:
            self._check_cancel(job)
            el = time.monotonic() - triggered_at
            job.set("acquiring", f"{min(el, post):.1f} / {post:.1f} s after trigger")
            if not (self._status(r) & 16):
                break
            if time.monotonic() > end_deadline:
                raise TimeoutError(f"Acquisition did not finish within {end_deadline - triggered_at:.0f}s")
            time.sleep(min(1.0, max(0.2, post / 50)))
        return {"record_length": rec, "sample_rate": srate}

    def _transfer_and_write(self, r: RTO, job: CaptureJob, acq: dict) -> dict:
        p = job.params
        out = Path(p["output_path"]).expanduser().resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        fmt = p["format"]
        sources = [("CHAN", n, f"CH{n}") for n in p["analog"]] + [("DIG", d, f"D{d}") for d in p["digital"]]
        summary: dict[str, dict] = {}
        t0 = dt = None
        n_ref = None
        csv_cols: list[np.ndarray] = []
        zf = zipfile.ZipFile(out, "w", zipfile.ZIP_STORED, allowZip64=True) if fmt == "npz" else None
        try:
            for i, (kind, num, name) in enumerate(sources, 1):
                self._check_cancel(job)
                job.set("transferring", f"{name} ({i}/{len(sources)})")
                if kind == "CHAN":
                    head = r.q(f"CHAN{num}:DATA:HEAD?").split(",")
                    xs, xe, n = float(head[0]), float(head[1]), int(float(head[2]))
                    vps = int(float(head[3])) if len(head) > 3 else 1
                    v = r.fetch_analog_values(
                        num, n * vps, f"{job.id[:8]}_{name}",
                        lambda m, name=name: job.set("transferring", f"{name}: {m}"))
                    if vps == 2:
                        v = v.reshape(-1, 2).mean(axis=1).astype(np.float32)
                else:
                    # FORM INT,8 returns garbage for digital channels on this firmware
                    # (checked against the analog signal, 2026-11-14); FORM REAL,32 gives
                    # correct 0.0/1.0 values and, unlike analog, crosses 40 MB live.
                    # DIG<m>:DATA:HEAD? sent BEFORE DIG<m>:DATA? makes the data come back
                    # all zeros, so the header is read after the data.
                    r.w("FORM REAL,32")
                    raw = r.io.query_block(f"DIG{num}:DATA?", timeout=120)
                    v = (np.frombuffer(raw, dtype="<f4") > 0.5).astype(np.uint8)
                    raw = None
                    head = r.q(f"DIG{num}:DATA:HEAD?").split(",")
                    xs, xe, n = float(head[0]), float(head[1]), int(float(head[2]))
                    vps = 1
                if len(v) == 0:
                    raise ScpiError(f"{name}: no data received")
                ch_dt = (xe - xs) / len(v)
                if t0 is None:
                    t0, dt, n_ref = xs, ch_dt, len(v)
                job.set("analyzing", name)
                summary[name] = (analyze_analog(v, xs, ch_dt) if kind == "CHAN"
                                 else analyze_digital(v, xs, ch_dt, 0))
                if kind == "CHAN":
                    summary[name]["read_path"] = (
                        "export file" if n * vps > LIVE_READ_MAX else "live data query")
                if len(v) != n_ref:
                    summary[name]["warning"] = (
                        f"{name} has {len(v)} samples (dt={ch_dt:.6g} s) vs {n_ref} for "
                        f"{sources[0][2]}; it is stored with its own time axis ({name}_t0/{name}_dt)"
                    )
                    if fmt == "csv":
                        raise ScpiError(f"{summary[name]['warning']}. CSV needs equal lengths; use npz.")
                job.set("writing", name)
                if zf is not None:
                    _npz_add(zf, name, v)
                    if len(v) != n_ref:
                        _npz_add(zf, f"{name}_t0", np.float64(xs))
                        _npz_add(zf, f"{name}_dt", np.float64(ch_dt))
                else:
                    csv_cols.append(v)
                del v
            meta = {
                "instrument": r.q("*IDN?"),
                "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(job.started)),
                "t0_s": t0,
                "dt_s": dt,
                "sample_rate": 1.0 / dt if dt else None,
                "samples": n_ref,
                "duration_s": n_ref * dt if dt else None,
                "channels": [s[2] for s in sources],
                "analog_units": "V",
                "digital_values": "0/1 uint8",
                "time_axis": "t[i] = t0_s + i * dt_s (t=0 is the trigger)",
            }
            if zf is not None:
                _npz_add(zf, "t0", np.float64(t0))
                _npz_add(zf, "dt", np.float64(dt))
                _npz_add(zf, "meta_json", np.frombuffer(json.dumps(meta).encode(), dtype=np.uint8))
        finally:
            if zf is not None:
                zf.close()
        if fmt == "csv":
            job.set("writing", "CSV")
            self._write_csv(out, meta, csv_cols, job)
        side = out.with_suffix(out.suffix + ".json")
        side.write_text(json.dumps({"meta": meta, "summary": summary}, indent=2))
        return {
            "file": str(out),
            "summary_file": str(side),
            "file_size_mb": round(out.stat().st_size / 1e6, 1),
            "meta": meta,
            "summary": summary,
            "how_to_load": (
                f"np.load(r'{out}') -> arrays per channel name, t0, dt; or use analyze_capture_file"
                if fmt == "npz" else f"CSV with header: time_s,{','.join(meta['channels'])}"
            ),
        }

    def _write_csv(self, out: Path, meta: dict, cols: list[np.ndarray], job: CaptureJob) -> None:
        n = min(len(c) for c in cols)
        t0, dt = meta["t0_s"], meta["dt_s"]
        fmts = ["%.9g"] + ["%.6g" if c.dtype.kind == "f" else "%d" for c in cols]
        step = 1_000_000
        with open(out, "w", newline="") as f:
            f.write("time_s," + ",".join(meta["channels"]) + "\n")
            for a in range(0, n, step):
                self._check_cancel(job)
                job.set("writing", f"CSV {100 * a // n}%")
                b = min(n, a + step)
                t = t0 + np.arange(a, b) * dt
                block = np.column_stack([t] + [c[a:b].astype(np.float64) for c in cols])
                np.savetxt(f, block, delimiter=",", fmt=fmts)
