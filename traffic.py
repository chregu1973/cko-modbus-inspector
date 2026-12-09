"""Telegramm-Trace: zeichnet jede Modbus-Anfrage mit Antwort als Rohbytes auf.

Die Aufzeichnung läuft nur im Speicher (Ringpuffer). Quelle ist entweder der eigene Verkehr des Inspectors
(Decoder, Live-Monitor, Register-Finder …) oder das passive Mithören an einem RS-485-Bus (siehe sniffer.py).
Export als CSV und als PCAPNG für Wireshark.
"""

from __future__ import annotations

import csv
import io
import itertools
import struct
import threading
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

MAX_RECORDS = 5000
MAX_FRAME_BYTES = 512

FUNCTION_NAMES = {
    1: "Coils lesen", 2: "Discrete Inputs lesen", 3: "Holding Register lesen", 4: "Input Register lesen",
    5: "Coil schreiben", 6: "Register schreiben", 7: "Ausnahmestatus lesen", 8: "Diagnose",
    11: "Ereigniszähler", 12: "Ereignisprotokoll", 15: "Coils schreiben", 16: "Register schreiben (mehrere)",
    17: "Geräte-ID melden", 20: "Datei lesen", 21: "Datei schreiben", 22: "Register maskieren",
    23: "Register lesen/schreiben", 24: "FIFO lesen", 43: "Geräte-Identifikation",
}

EXCEPTION_NAMES = {
    1: "Funktionscode nicht unterstützt", 2: "Ungültige Registeradresse", 3: "Ungültiger Datenwert",
    4: "Gerätefehler", 5: "Bestätigt, Bearbeitung läuft", 6: "Gerät beschäftigt", 8: "Speicher-Paritätsfehler",
    10: "Gateway: kein Pfad zum Ziel", 11: "Gateway: Zielgerät antwortet nicht",
}

TRANSPORT_LABELS = {"tcp": "Modbus TCP", "rtu_tcp": "RTU über TCP", "rtu_serial": "RTU über USB", "rtu_sniff": "RS-485 mitgehört"}

STATUS_LABELS = {
    "ok": "OK", "exception": "Exception", "timeout": "Keine Antwort", "crc": "CRC-Fehler",
    "error": "Fehler", "noise": "Störung", "info": "Info", "broadcast": "Broadcast",
}


# ---------------------------------------------------------------- Dekodierung

def crc16(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def crc_ok(frame: bytes) -> bool:
    return len(frame) >= 4 and crc16(frame[:-2]) == int.from_bytes(frame[-2:], "little")


def split_adu(data: bytes, transport: str) -> dict[str, Any] | None:
    """Trennt eine ADU in Unit-ID, PDU und Rahmeninfos. None, wenn zu kurz."""
    if transport == "tcp":
        if len(data) < 8:
            return None
        tid, pid, length, unit = struct.unpack(">HHHB", data[:7])
        return {"unit": unit, "pdu": data[7:7 + max(0, length - 1)], "tid": tid, "crc_ok": None}
    if len(data) < 4:
        return None
    return {"unit": data[0], "pdu": data[1:-2], "tid": None, "crc_ok": crc_ok(data)}


def describe_request(pdu: bytes) -> dict[str, Any]:
    """Funktionscode, Adresse, Anzahl bzw. Wert aus einer Anfrage-PDU."""
    info: dict[str, Any] = {"fc": pdu[0] if pdu else None, "address": None, "count": None, "value": None}
    fc = info["fc"]
    if fc in (1, 2, 3, 4) and len(pdu) >= 5:
        info["address"], info["count"] = struct.unpack(">HH", pdu[1:5])
    elif fc in (5, 6) and len(pdu) >= 5:
        info["address"], info["value"] = struct.unpack(">HH", pdu[1:5])
        info["count"] = 1
    elif fc in (15, 16) and len(pdu) >= 5:
        info["address"], info["count"] = struct.unpack(">HH", pdu[1:5])
    elif fc == 23 and len(pdu) >= 5:
        info["address"], info["count"] = struct.unpack(">HH", pdu[1:5])
    return info


def describe_response(pdu: bytes, request_fc: int | None = None) -> dict[str, Any]:
    """Status, Exception und gelesene Werte aus einer Antwort-PDU."""
    if not pdu:
        return {"status": "error", "detail": "Leere Antwort"}
    fc = pdu[0]
    if fc & 0x80:
        code = pdu[1] if len(pdu) > 1 else None
        name = EXCEPTION_NAMES.get(code, "unbekannt")
        return {"status": "exception", "exception": code, "detail": f"Exception {code}: {name}"}
    if request_fc is not None and fc != request_fc:
        return {"status": "error", "detail": f"Antwort mit FC{fc:02d} statt FC{request_fc:02d}"}
    if fc in (3, 4, 23) and len(pdu) >= 2:
        count = pdu[1]
        data = pdu[2:2 + count]
        registers = [int.from_bytes(data[i:i + 2], "big") for i in range(0, len(data) - 1, 2)]
        shown = ", ".join(str(value) for value in registers[:8]) + (" …" if len(registers) > 8 else "")
        return {"status": "ok", "values": registers, "detail": f"{len(registers)} Register: {shown}" if registers else "0 Register"}
    if fc in (1, 2) and len(pdu) >= 2:
        return {"status": "ok", "detail": f"{pdu[1]} Byte Bitwerte: {pdu[2:2 + pdu[1]].hex(' ')}"}
    if fc in (5, 6, 15, 16):
        return {"status": "ok", "detail": "Schreiben bestätigt"}
    return {"status": "ok", "detail": FUNCTION_NAMES.get(fc, f"FC{fc}")}


def fc_label(fc: int | None) -> str:
    if fc is None:
        return "–"
    return f"FC{fc & 0x7F:02d} {FUNCTION_NAMES.get(fc & 0x7F, '')}".strip()


# ---------------------------------------------------------------- Aufzeichnung

@dataclass
class _Capture:
    source: str
    connection: str
    transport: str
    host: str
    port: int
    started: float = field(default_factory=time.time)
    t0: float = field(default_factory=time.perf_counter)
    request: bytearray = field(default_factory=bytearray)
    response: bytearray = field(default_factory=bytearray)
    response_at: float | None = None


class TrafficLog:
    def __init__(self, maxlen: int = MAX_RECORDS):
        self._records: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self._local = threading.local()
        self.enabled = True
        self.dropped = 0

    # -- Steuerung
    def clear(self) -> None:
        with self._lock:
            self._records.clear()
            self.dropped = 0

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = bool(enabled)

    @contextmanager
    def source(self, name: str):
        """Merkt sich, welche Funktion (Decoder, Live-Monitor …) gerade Anfragen stellt."""
        previous = getattr(self._local, "source", None)
        self._local.source = name
        try:
            yield
        finally:
            self._local.source = previous

    def current_source(self) -> str:
        return getattr(self._local, "source", None) or "Abfrage"

    # -- Eigener Verkehr
    def tracer(self, connection: str, transport: str, host: str = "", port: int = 0):
        """Callbacks für pymodbus (trace_packet, trace_connect), an eine Verbindung gebunden."""

        def on_packet(sending: bool, data: bytes) -> bytes:
            try:
                capture = getattr(self._local, "capture", None)
                if capture is None:
                    capture = _Capture(self.current_source(), connection, transport, host, port)
                    self._local.capture = capture
                    self._local.capture_owned = True
                if sending:
                    if capture.request and capture.response:
                        # zweite Anfrage im selben Aufruf (z. B. Wiederholung): erste Zeile abschliessen
                        self._finish_capture(capture, None)
                        fresh = _Capture(capture.source, connection, transport, host, port)
                        self._local.capture = capture = fresh
                    capture.request += data[:MAX_FRAME_BYTES]
                else:
                    if capture.response_at is None:
                        capture.response_at = time.perf_counter()
                    capture.response += data[:MAX_FRAME_BYTES]
            except Exception:  # noqa: BLE001 – der Trace darf eine Abfrage nie stören
                pass
            return data

        def on_connect(connected: bool) -> None:
            if not self.enabled:
                return
            self.add({
                "source": self.current_source(), "connection": connection, "transport": transport,
                "status": "info", "detail": "Verbindung aufgebaut" if connected else "Verbindung getrennt",
                "host": host, "port": port,
            })

        return on_packet, on_connect

    @contextmanager
    def request(self):
        """Klammert genau einen Client-Aufruf; schliesst die Zeile mit Antwort, Timeout oder Fehler ab."""
        self._local.capture = None
        self._local.capture_owned = False
        error: BaseException | None = None
        try:
            yield
        except BaseException as exc:  # noqa: BLE001 – wird weitergereicht
            error = exc
            raise
        finally:
            capture = getattr(self._local, "capture", None)
            self._local.capture = None
            if capture is not None and capture.request:
                self._finish_capture(capture, error)

    def _finish_capture(self, capture: _Capture, error: BaseException | None) -> None:
        if not self.enabled:
            return
        request = bytes(capture.request)
        response = bytes(capture.response)
        duration = None
        if capture.response_at is not None:
            duration = round((capture.response_at - capture.t0) * 1000, 1)
        record = self.build_record(request, response, capture.transport, duration)
        if not response:
            record["status"] = "timeout"
            record["detail"] = f"Keine Antwort ({error})" if error else "Keine Antwort"
        elif error is not None and record["status"] == "ok":
            record["status"] = "error"
            record["detail"] = str(error)[:200]
        record.update({"source": capture.source, "connection": capture.connection, "time": capture.started,
                       "host": capture.host, "port": capture.port})
        self.add(record)

    @staticmethod
    def build_record(request: bytes, response: bytes, transport: str, duration_ms: float | None) -> dict[str, Any]:
        """Eine Zeile aus Anfrage- und Antwortbytes; auch für das Mithören verwendet."""
        frame_kind = "tcp" if transport == "tcp" else "rtu"
        record: dict[str, Any] = {
            "transport": transport, "request_hex": request.hex(" "), "response_hex": response.hex(" "),
            "duration_ms": duration_ms, "unit": None, "fc": None, "address": None, "count": None,
            "status": "ok", "detail": "",
        }
        req = split_adu(request, frame_kind) if request else None
        if request and req is None:
            record.update(status="error", detail="Anfrage zu kurz")
            return record
        if req:
            record["unit"] = req["unit"]
            info = describe_request(req["pdu"])
            record.update(fc=info["fc"], address=info["address"], count=info["count"], value=info["value"])
            if req["crc_ok"] is False:
                record.update(status="crc", detail="CRC-Fehler in der Anfrage")
                return record
        if not response:
            if record["unit"] == 0 and frame_kind == "rtu":
                record.update(status="broadcast", detail="Broadcast ohne Antwort")
            return record
        res = split_adu(response, frame_kind)
        if res is None:
            record.update(status="error", detail=f"Antwort unvollständig ({len(response)} Byte)")
            return record
        if res["crc_ok"] is False:
            record.update(status="crc", detail="CRC-Fehler in der Antwort")
            return record
        if record["unit"] is None:
            record["unit"] = res["unit"]
        elif res["unit"] != record["unit"]:
            record.update(status="error", detail=f"Antwort von Unit {res['unit']} statt {record['unit']}")
            return record
        if record["fc"] is None and res["pdu"]:
            record["fc"] = res["pdu"][0] & 0x7F
        result = describe_response(res["pdu"], record["fc"])
        record["status"] = result["status"]
        record["detail"] = result["detail"]
        if "exception" in result:
            record["exception"] = result["exception"]
        return record

    def add(self, record: dict[str, Any]) -> dict[str, Any]:
        record.setdefault("time", time.time())
        record.setdefault("source", "Abfrage")
        record.setdefault("connection", "")
        record.setdefault("request_hex", "")
        record.setdefault("response_hex", "")
        for key in ("unit", "fc", "address", "count", "duration_ms"):
            record.setdefault(key, None)
        record["fc_label"] = fc_label(record.get("fc"))
        record["status_label"] = STATUS_LABELS.get(record.get("status"), record.get("status"))
        record["transport_label"] = TRANSPORT_LABELS.get(record.get("transport"), record.get("transport") or "")
        with self._lock:
            record["id"] = next(self._ids)
            if len(self._records) == self._records.maxlen:
                self.dropped += 1
            self._records.append(record)
        return record

    # -- Abfrage
    def records(self, after: int = 0, limit: int = 1000) -> list[dict[str, Any]]:
        with self._lock:
            rows = [row for row in self._records if row["id"] > after]
        return rows[-limit:] if limit else rows

    def summary(self) -> dict[str, Any]:
        with self._lock:
            rows = list(self._records)
        counts: dict[str, int] = {}
        times = [row["duration_ms"] for row in rows if isinstance(row.get("duration_ms"), (int, float))]
        for row in rows:
            counts[row["status"]] = counts.get(row["status"], 0) + 1
        return {
            "total": len(rows), "by_status": counts, "dropped": self.dropped, "enabled": self.enabled,
            "max": self._records.maxlen,
            "avg_ms": round(sum(times) / len(times), 1) if times else None,
            "max_ms": max(times) if times else None,
            "last_id": rows[-1]["id"] if rows else 0,
        }


TRAFFIC = TrafficLog()


# ---------------------------------------------------------------- Filter und Export

def filter_records(rows: list[dict[str, Any]], filters: dict[str, Any]) -> list[dict[str, Any]]:
    unit = filters.get("unit")
    fc = filters.get("fc")
    status = filters.get("status")
    source = filters.get("source")
    text = str(filters.get("text") or "").strip().lower()
    out = []
    for row in rows:
        if unit not in (None, "") and str(row.get("unit")) != str(unit):
            continue
        if fc not in (None, "") and str(row.get("fc")) != str(fc):
            continue
        if status == "problems" and row.get("status") in ("ok", "info", "broadcast"):
            continue
        if status not in (None, "", "problems") and row.get("status") != status:
            continue
        if source not in (None, "") and row.get("source") != source:
            continue
        if text and text not in " ".join(str(row.get(key, "")) for key in
                                         ("detail", "request_hex", "response_hex", "connection", "address")).lower():
            continue
        out.append(row)
    return out


def _iso(ts: float) -> str:
    local = time.localtime(ts)
    return time.strftime("%Y-%m-%d %H:%M:%S", local) + f".{int((ts % 1) * 1000):03d}"


def export_csv(rows: list[dict[str, Any]]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(["Nr", "Zeit", "Quelle", "Verbindung", "Transport", "Unit-ID", "FC", "Adresse", "Anzahl",
                     "Antwortzeit ms", "Status", "Detail", "Anfrage (Hex)", "Antwort (Hex)"])
    for row in rows:
        writer.writerow([row["id"], _iso(row["time"]), row.get("source", ""), row.get("connection", ""),
                         row.get("transport_label", ""), row.get("unit") if row.get("unit") is not None else "",
                         row.get("fc") if row.get("fc") is not None else "",
                         row.get("address") if row.get("address") is not None else "",
                         row.get("count") if row.get("count") is not None else "",
                         str(row["duration_ms"]).replace(".", ",") if row.get("duration_ms") is not None else "",
                         row.get("status_label", ""), row.get("detail", ""), row.get("request_hex", ""),
                         row.get("response_hex", "")])
    return "﻿" + buffer.getvalue()


# PCAPNG: synthetische Ethernet/IPv4/TCP-Pakete, damit Wireshark den Modbus/TCP-Dissector sofort anwendet.
# RTU-Frames werden ohne CRC als Modbus/TCP-PDU eingebettet; Original-Bytes und CRC-Ergebnis stehen im Paketkommentar.
CLIENT_IP = "198.51.100.1"   # Dokumentationsadresse: der eigene PC ist im Export bewusst nicht enthalten
SERIAL_DEVICE_IP = "198.51.100.2"


def _pad4(data: bytes) -> bytes:
    return data + b"\x00" * (-len(data) % 4)


def _option(code: int, value: bytes) -> bytes:
    return struct.pack("<HH", code, len(value)) + _pad4(value)


def _block(block_type: int, body: bytes) -> bytes:
    length = 12 + len(body)
    return struct.pack("<II", block_type, length) + body + struct.pack("<I", length)


def _checksum(data: bytes) -> int:
    if len(data) % 2:
        data += b"\x00"
    total = sum(struct.unpack(f">{len(data) // 2}H", data))
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return ~total & 0xFFFF


def _ip_bytes(address: str) -> bytes:
    try:
        return bytes(int(part) for part in address.split("."))
    except ValueError:
        return bytes(4)


def _tcp_packet(src: str, dst: str, sport: int, dport: int, seq: int, ack: int, payload: bytes) -> bytes:
    src_b, dst_b = _ip_bytes(src), _ip_bytes(dst)
    flags = 0x18  # PSH, ACK
    tcp = struct.pack(">HHIIBBHHH", sport, dport, seq & 0xFFFFFFFF, ack & 0xFFFFFFFF, 5 << 4, flags, 65535, 0, 0)
    pseudo = src_b + dst_b + struct.pack(">BBH", 0, 6, len(tcp) + len(payload))
    csum = _checksum(pseudo + tcp + payload)
    tcp = tcp[:16] + struct.pack(">H", csum) + tcp[18:]
    total = 20 + len(tcp) + len(payload)
    ip = struct.pack(">BBHHHBBH4s4s", 0x45, 0, total, 0, 0x4000, 64, 6, 0, src_b, dst_b)
    ip = ip[:10] + struct.pack(">H", _checksum(ip)) + ip[12:]
    client_mac, server_mac = bytes.fromhex("020000000001"), bytes.fromhex("020000000002")
    dst_mac, src_mac = (server_mac, client_mac) if src == CLIENT_IP else (client_mac, server_mac)
    ether = dst_mac + src_mac + b"\x08\x00"
    return ether + ip + tcp + payload


def _as_mbap(frame: bytes, transport: str, tid: int) -> tuple[bytes, str]:
    """Liefert die TCP-Nutzdaten und einen Kommentar zum Original-Frame."""
    if transport == "tcp":
        return frame, ""
    if len(frame) < 4:
        return b"", f"RTU-Fragment {frame.hex(' ')}"
    unit, pdu = frame[0], frame[1:-2]
    note = f"RTU {'CRC ok' if crc_ok(frame) else 'CRC-FEHLER'} · Original {frame.hex(' ')}"
    return struct.pack(">HHHB", tid & 0xFFFF, 0, len(pdu) + 1, unit) + pdu, note


def export_pcapng(rows: list[dict[str, Any]], app_version: str = "") -> bytes:
    shb = struct.pack("<IHHq", 0x1A2B3C4D, 1, 0, -1) + _option(4, f"CKO Modbus Inspector {app_version}".encode()) + \
        _option(1, "Synthetische Adressen; RTU-Frames als Modbus/TCP eingebettet, Original im Paketkommentar.".encode()) + \
        _option(0, b"")
    out = bytearray(_block(0x0A0D0D0A, shb))
    idb = struct.pack("<HHI", 1, 0, 65535) + _option(2, b"Modbus-Telegramme") + _option(9, bytes([6])) + _option(0, b"")
    out += _block(0x00000001, idb)

    streams: dict[tuple, dict[str, int]] = {}
    for row in rows:
        if row.get("status") == "info":
            continue
        transport = row.get("transport") or "tcp"
        server_ip = row.get("host") if transport in ("tcp", "rtu_tcp") and row.get("host") else SERIAL_DEVICE_IP
        if not all(part.isdigit() for part in str(server_ip).split(".")) or str(server_ip).count(".") != 3:
            server_ip = SERIAL_DEVICE_IP
        server_port = 502  # Wireshark dekodiert Modbus/TCP nur auf 502 automatisch; echter Port im Kommentar
        real_port = int(row.get("port") or 502) if transport in ("tcp", "rtu_tcp") else None
        key = (server_ip, row.get("connection"))
        stream = streams.setdefault(key, {"sport": 50000 + len(streams), "cseq": 1000, "sseq": 5000})
        base = float(row.get("time") or time.time())
        request = bytes.fromhex(row.get("request_hex") or "")
        response = bytes.fromhex(row.get("response_hex") or "")
        summary = f"#{row.get('id')} {row.get('source', '')} · {row.get('status_label', '')} · {row.get('detail', '')}"
        if real_port and real_port != 502:
            summary += f" · echter Port {real_port}"
        packets = []
        if request:
            packets.append((request, True, base))
        if response:
            packets.append((response, False, base + (row.get("duration_ms") or 0) / 1000))
        for frame, from_client, ts in packets:
            payload, note = _as_mbap(frame, "tcp" if transport == "tcp" else "rtu", int(row.get("id") or 0))
            if not payload:
                continue
            if from_client:
                pkt = _tcp_packet(CLIENT_IP, server_ip, stream["sport"], server_port, stream["cseq"], stream["sseq"], payload)
                stream["cseq"] += len(payload)
            else:
                pkt = _tcp_packet(server_ip, CLIENT_IP, server_port, stream["sport"], stream["sseq"], stream["cseq"], payload)
                stream["sseq"] += len(payload)
            micros = int(ts * 1_000_000)
            comment = summary + (f" · {note}" if note else "")
            body = struct.pack("<IIIII", 0, micros >> 32, micros & 0xFFFFFFFF, len(pkt), len(pkt)) + _pad4(pkt) + \
                _option(1, comment[:1000].encode("utf-8")) + _option(0, b"")
            out += _block(0x00000006, body)
    return bytes(out)
