"""Passives Mithören an einem RS-485-Bus über einen USB-RS485-Adapter.

Der Adapter wird nur gelesen, es wird nie gesendet. So lässt sich der Verkehr zwischen einem fremden Master
(Visu, Wechselrichter, Wallbox …) und seinen Teilnehmern beobachten.

USB-Adapter liefern Bytes gebündelt (Latenz-Timer), die 3,5-Zeichen-Pause von Modbus RTU ist am PC daher nicht
zuverlässig messbar. Frames werden deshalb inhaltlich getrennt: erwartete Länge aus dem Funktionscode und
Prüfung der CRC; die Pause dient nur als zusätzlicher Hinweis, wann ein angefangener Rest verworfen wird.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from traffic import TRAFFIC, TrafficLog, crc_ok

MAX_RTU_FRAME = 256


def char_time(baudrate: int, data_format: str = "8N1") -> float:
    """Dauer eines Zeichens in Sekunden (Start + Daten + Parität + Stopp)."""
    bits = 1 + 8 + (0 if data_format[1:2] == "N" else 1) + (2 if data_format.endswith("2") else 1)
    return bits / max(1, baudrate)


def _candidate_lengths(buffer: bytes | bytearray) -> list[tuple[int, str]]:
    """Mögliche Frame-Längen ab Pufferbeginn mit Rolle (request/response)."""
    if len(buffer) < 2:
        return []
    fc = buffer[1]
    out: list[tuple[int, str]] = []
    if fc & 0x80:
        return [(5, "response")]
    if fc in (1, 2, 3, 4):
        out.append((8, "request"))
        if len(buffer) >= 3:
            out.append((5 + buffer[2], "response"))
    elif fc in (5, 6):
        out.append((8, "request"))   # Antwort ist das Echo der Anfrage
    elif fc in (15, 16):
        if len(buffer) >= 7:
            out.append((9 + buffer[6], "request"))
        out.append((8, "response"))
    elif fc == 23:
        if len(buffer) >= 11:
            out.append((13 + buffer[10], "request"))
        if len(buffer) >= 3:
            out.append((5 + buffer[2], "response"))
    elif fc in (7,):
        out += [(4, "request"), (5, "response")]
    elif fc in (8,):
        out.append((8, "request"))
    elif fc in (11,):
        out += [(4, "request"), (8, "response")]
    elif fc in (17,) and len(buffer) >= 3:
        out += [(4, "request"), (5 + buffer[2], "response")]
    return out


@dataclass
class Frame:
    data: bytes
    time: float
    role: str          # request, response, unknown
    crc: bool


class FrameSplitter:
    """Zerlegt einen Bytestrom in RTU-Frames. Reine Logik, ohne serielle Schnittstelle testbar."""

    def __init__(self, gap_s: float = 0.02):
        self.buffer = bytearray()
        self.buffer_time = 0.0
        self.last_byte = 0.0
        self.gap_s = gap_s
        self.pending: dict[tuple[int, int], float] = {}   # (unit, fc) -> Zeitpunkt der offenen Anfrage

    def feed(self, data: bytes, now: float) -> list[Frame]:
        frames: list[Frame] = []
        if self.buffer and now - self.last_byte > max(self.gap_s, 0.25):
            self._try_parse_all(frames, final=True)   # alter Rest vor einer langen Pause gehört nicht dazu
        if not self.buffer:
            self.buffer_time = now
        self.buffer += data
        self.last_byte = now
        self._try_parse_all(frames, final=False)
        return frames

    def flush(self, now: float) -> list[Frame]:
        """Nach einer längeren Pause: vollständige Frames ausgeben, Rest als Störung."""
        frames: list[Frame] = []
        if self.buffer and now - self.last_byte > max(self.gap_s, 0.05):
            self._try_parse_all(frames, final=True)
        return frames

    def _try_parse_all(self, frames: list[Frame], final: bool) -> bool:
        progressed = False
        while self.buffer:
            match = self._match(self.buffer)
            if match is not None:
                length, role = match
                data = bytes(self.buffer[:length])
                del self.buffer[:length]
                frames.append(Frame(data, self.buffer_time, role, True))
                self._remember(data, role)
                progressed = True
                continue
            # Kein gültiger Frame am Anfang: nächsten gültigen Frame suchen (Resynchronisation)
            skip = next((k for k in range(1, len(self.buffer) - 3) if self._match(self.buffer[k:]) is not None), None)
            if skip is None:
                if not final and len(self.buffer) < 2 * MAX_RTU_FRAME:
                    break   # auf weitere Bytes warten
                skip = len(self.buffer)
            frames.append(Frame(bytes(self.buffer[:skip]), self.buffer_time, "unknown", False))
            del self.buffer[:skip]
        return progressed

    def _match(self, buf: bytes | bytearray) -> tuple[int, str] | None:
        if len(buf) < 4:
            return None
        unit, fc = buf[0], buf[1]
        candidates = _candidate_lengths(buf)
        valid = [(length, role) for length, role in candidates
                 if 4 <= length <= len(buf) and crc_ok(bytes(buf[:length]))]
        if not valid:
            if not candidates and 1 <= unit <= 247:
                # unbekannter Funktionscode: kürzeste Länge mit gültiger CRC
                for length in range(4, min(len(buf), MAX_RTU_FRAME) + 1):
                    if crc_ok(bytes(buf[:length])):
                        return length, "unknown"
            return None
        if len(valid) == 1:
            length, role = valid[0]
        else:
            expect_response = (unit, fc & 0x7F) in self.pending
            preferred = [item for item in valid if item[1] == ("response" if expect_response else "request")]
            length, role = (preferred or valid)[0]
        if fc in (5, 6) and (unit, fc) in self.pending:
            role = "response"   # FC05/06: Antwort ist das Echo der Anfrage
        return length, role

    def _remember(self, data: bytes, role: str) -> None:
        key = (data[0], data[1] & 0x7F)
        if role == "request":
            self.pending[key] = self.buffer_time
        elif role == "response":
            self.pending.pop(key, None)


@dataclass
class _Open:
    frame: Frame
    unit: int
    fc: int


@dataclass
class BusStats:
    started: float = field(default_factory=time.time)
    bytes: int = 0
    frames: int = 0
    requests: int = 0
    responses: int = 0
    exceptions: int = 0
    no_response: int = 0
    crc_errors: int = 0
    noise_bytes: int = 0
    units: dict[int, dict[str, int]] = field(default_factory=dict)

    def unit(self, unit: int) -> dict[str, int]:
        return self.units.setdefault(unit, {"requests": 0, "responses": 0, "exceptions": 0, "no_response": 0})


class Pairer:
    """Ordnet Antworten ihren Anfragen zu und schreibt Zeilen in den Telegramm-Trace."""

    def __init__(self, log: TrafficLog, connection: str, timeout_s: float, stats: BusStats):
        self.log, self.connection, self.timeout_s, self.stats = log, connection, timeout_s, stats
        self.open: _Open | None = None

    def handle(self, frame: Frame) -> None:
        stats = self.stats
        stats.bytes += len(frame.data)
        if frame.role == "unknown" and not frame.crc:
            self._close_open(frame.time)
            if len(frame.data) >= 4 and _candidate_lengths(frame.data):
                stats.crc_errors += 1
                self._add(b"", frame.data, None, "crc",
                          f"Frame mit falscher CRC ({len(frame.data)} Byte) – Störung, Terminierung oder Kollision?", frame.time)
            else:
                stats.noise_bytes += len(frame.data)
                self._add(b"", frame.data, None, "noise",
                          f"{len(frame.data)} Byte ohne gültigen Frame (Störung, Kollision, falsche Baudrate?)", frame.time)
            return
        stats.frames += 1
        unit, fc = frame.data[0], frame.data[1] & 0x7F
        if frame.role in ("request", "unknown"):
            self._close_open(frame.time)
            stats.requests += 1
            stats.unit(unit)["requests"] += 1
            if unit == 0:
                self._add(frame.data, b"", None, None, None, frame.time)
                return
            self.open = _Open(frame, unit, fc)
            return
        # Antwort
        stats.responses += 1
        stats.unit(unit)["responses"] += 1
        if frame.data[1] & 0x80:
            stats.exceptions += 1
            stats.unit(unit)["exceptions"] += 1
        if self.open and self.open.unit == unit and self.open.fc == fc:
            request = self.open.frame
            self.open = None
            duration = round(max(0.0, frame.time - request.time) * 1000, 1)
            self._add(request.data, frame.data, duration, None, None, request.time)
        else:
            self._close_open(frame.time)
            self._add(b"", frame.data, None, None, "Antwort ohne passende Anfrage (Anfrage nicht mitgehört?)", frame.time)

    def tick(self, now: float) -> None:
        if self.open and now - self.open.frame.time > self.timeout_s:
            self._close_open(now)

    def _close_open(self, now: float) -> None:
        if not self.open:
            return
        item, self.open = self.open, None
        self.stats.no_response += 1
        self.stats.unit(item.unit)["no_response"] += 1
        self._add(item.frame.data, b"", None, "timeout", "Keine Antwort mitgehört", item.frame.time)

    def _add(self, request: bytes, response: bytes, duration: float | None, status: str | None,
             detail: str | None, ts: float) -> None:
        if not self.log.enabled:
            return
        record = self.log.build_record(request, response, "rtu_sniff", duration)
        if status:
            record["status"] = status
        if detail and (status or record["status"] == "ok"):
            record["detail"] = detail
        if not request and response and record.get("status") == "ok" and detail:
            record["status"] = "error"
        record.update({"source": "Mithören", "connection": self.connection, "time": ts})
        self.log.add(record)


class Sniffer:
    def __init__(self, log: TrafficLog = TRAFFIC, opener: Callable[..., Any] | None = None):
        self.log = log
        self._opener = opener
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.port: str | None = None
        self.settings: dict[str, Any] = {}
        self.stats = BusStats()
        self.error: str | None = None

    def uses_port(self, port: str) -> bool:
        return bool(self.port) and self.running and str(port).upper() == str(self.port).upper()

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, port: str, baudrate: int, data_format: str, timeout_s: float = 1.0) -> dict[str, Any]:
        with self._lock:
            if self.running:
                raise RuntimeError(f"Es wird bereits {self.port} mitgehört.")
            opener = self._opener or _open_serial
            handle = opener(port, baudrate, data_format)
            self.port = port
            self.settings = {"port": port, "baudrate": baudrate, "data_format": data_format, "timeout_s": timeout_s}
            self.stats = BusStats()
            self.error = None
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, args=(handle, baudrate, data_format, timeout_s),
                                            name="rs485-sniffer", daemon=True)
            self._thread.start()
        connection = f"{port} · {baudrate} Baud {data_format} · mithören"
        self.log.add({"source": "Mithören", "connection": connection, "transport": "rtu_sniff", "status": "info",
                      "detail": "Mithören gestartet – der Adapter sendet nicht."})
        return self.status()

    def stop(self) -> dict[str, Any]:
        thread = self._thread
        self._stop.set()
        if thread is not None:
            thread.join(timeout=3)
        if self.port:
            self.log.add({"source": "Mithören", "connection": f"{self.port} · mithören", "transport": "rtu_sniff",
                          "status": "info", "detail": "Mithören gestoppt"})
        self._thread = None
        return self.status()

    def _run(self, handle, baudrate: int, data_format: str, timeout_s: float) -> None:
        gap = max(3.5 * char_time(baudrate, data_format), 0.002)
        splitter = FrameSplitter(gap_s=gap)
        connection = f"{self.port} · {baudrate} Baud {data_format} · mithören"
        pairer = Pairer(self.log, connection, timeout_s, self.stats)
        try:
            while not self._stop.is_set():
                waiting = getattr(handle, "in_waiting", 0) or 0
                data = handle.read(max(1, min(waiting, 4096)))
                now = time.time()
                if data:
                    frames = splitter.feed(data, now)
                else:
                    frames = splitter.flush(now)
                for frame in frames:
                    pairer.handle(frame)
                pairer.tick(now)
        except Exception as error:  # noqa: BLE001 – z. B. Adapter abgezogen
            self.error = f"Mithören abgebrochen: {error}"
            self.log.add({"source": "Mithören", "connection": connection, "transport": "rtu_sniff",
                          "status": "error", "detail": self.error})
        finally:
            for frame in splitter.flush(time.time() + 1):
                pairer.handle(frame)
            pairer.tick(time.time() + timeout_s + 1)
            try:
                handle.close()
            except Exception:  # noqa: BLE001
                pass

    def status(self) -> dict[str, Any]:
        stats = self.stats
        elapsed = max(0.001, time.time() - stats.started)
        baud = self.settings.get("baudrate") or 0
        load = None
        if baud and self.running:
            bits = char_time(baud, self.settings.get("data_format", "8N1")) * baud
            load = round(min(100.0, stats.bytes * bits / baud / elapsed * 100), 1)
        return {
            "running": self.running, "port": self.port if self.running else None, "settings": self.settings,
            "error": self.error,
            "stats": {
                "seconds": round(elapsed), "bytes": stats.bytes, "frames": stats.frames, "requests": stats.requests,
                "responses": stats.responses, "exceptions": stats.exceptions, "no_response": stats.no_response,
                "crc_errors": stats.crc_errors, "noise_bytes": stats.noise_bytes, "bus_load_percent": load,
                "units": [{"unit": unit, **values} for unit, values in sorted(stats.units.items())],
            },
        }


def _open_serial(port: str, baudrate: int, data_format: str):
    try:
        import serial  # pyserial
    except ImportError as error:  # pragma: no cover
        raise RuntimeError("Für das Mithören fehlt pyserial. Bitte das aktuelle Setup installieren.") from error
    parity = {"N": serial.PARITY_NONE, "E": serial.PARITY_EVEN, "O": serial.PARITY_ODD}[data_format[1]]
    stopbits = serial.STOPBITS_TWO if data_format.endswith("2") else serial.STOPBITS_ONE
    try:
        handle = serial.Serial()
        handle.port = port
        handle.baudrate = baudrate
        handle.bytesize = serial.EIGHTBITS
        handle.parity = parity
        handle.stopbits = stopbits
        handle.timeout = 0.02
        # RTS/DTR nicht schalten: manche Adapter steuern darüber die Senderichtung
        handle.rts = False
        handle.dtr = False
        handle.open()
    except (serial.SerialException, OSError) as error:
        raise RuntimeError(
            f"{port} lässt sich nicht öffnen ({error}). Ist der Adapter eingesteckt und kein anderes Programm "
            "(Hersteller-Software, Live-Monitor) auf dem Port?") from error
    try:
        handle.reset_input_buffer()
    except Exception:  # noqa: BLE001
        pass
    return handle


SNIFFER = Sniffer()
