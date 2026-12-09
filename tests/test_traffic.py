import struct
import time
import unittest

from sniffer import BusStats, FrameSplitter, Pairer, Sniffer, char_time
from traffic import TrafficLog, crc16, export_csv, export_pcapng, filter_records


def rtu(*parts: int) -> bytes:
    body = bytes(parts)
    return body + crc16(body).to_bytes(2, "little")


REQ = rtu(0x01, 0x03, 0x00, 0x00, 0x00, 0x02)                    # Unit 1, FC03, Adr 0, 2 Register
RES = rtu(0x01, 0x03, 0x04, 0x41, 0xAC, 0x00, 0x00)              # 21.5 als Float
EXC = rtu(0x02, 0x83, 0x02)                                      # Unit 2: Exception 2
REQ2 = rtu(0x02, 0x03, 0x01, 0xF4, 0x00, 0x01)
WRITE = rtu(0x05, 0x06, 0x00, 0x10, 0x00, 0x2A)                  # FC06 – Antwort ist das Echo


class DecodeTests(unittest.TestCase):
    def test_tcp_record(self):
        request = bytes.fromhex("00 01 00 00 00 06 01 03 00 00 00 02")
        response = bytes.fromhex("00 01 00 00 00 07 01 03 04 41 ac 00 00")
        record = TrafficLog.build_record(request, response, "tcp", 1.5)
        self.assertEqual((record["unit"], record["fc"], record["address"], record["count"]), (1, 3, 0, 2))
        self.assertEqual(record["status"], "ok")
        self.assertIn("16812", record["detail"])

    def test_rtu_exception_and_crc(self):
        record = TrafficLog.build_record(REQ2, EXC, "rtu_tcp", 3)
        self.assertEqual(record["status"], "exception")
        self.assertEqual(record["exception"], 2)
        broken = RES[:-1] + bytes([RES[-1] ^ 0xFF])
        self.assertEqual(TrafficLog.build_record(REQ, broken, "rtu_serial", 3)["status"], "crc")

    def test_unit_mismatch(self):
        record = TrafficLog.build_record(REQ, rtu(0x07, 0x03, 0x02, 0x00, 0x01), "rtu_serial", 2)
        self.assertEqual(record["status"], "error")
        self.assertIn("Unit 7", record["detail"])

    def test_timeout_via_tracer(self):
        log = TrafficLog()
        on_packet, _ = log.tracer("COM3 · RTU", "rtu_serial", "COM3", 0)
        with log.source("Live-Monitor"):
            with self.assertRaises(TimeoutError):
                with log.request():
                    on_packet(True, REQ)
                    raise TimeoutError("keine Antwort")
        row = log.records()[0]
        self.assertEqual((row["status"], row["source"]), ("timeout", "Live-Monitor"))

    def test_partial_response_chunks_are_joined(self):
        log = TrafficLog()
        on_packet, _ = log.tracer("COM3", "rtu_serial")
        with log.request():
            on_packet(True, REQ)
            on_packet(False, RES[:3])
            on_packet(False, RES[3:])
        self.assertEqual(log.records()[0]["status"], "ok")

    def test_ring_buffer_and_filter(self):
        log = TrafficLog(maxlen=3)
        for index in range(5):
            log.add({"status": "ok" if index % 2 else "timeout", "unit": index, "fc": 3, "source": "Decoder"})
        self.assertEqual(len(log.records()), 3)
        self.assertEqual(log.summary()["dropped"], 2)
        problems = filter_records(log.records(), {"status": "problems"})
        self.assertTrue(all(row["status"] == "timeout" for row in problems))
        self.assertEqual(len(filter_records(log.records(), {"unit": "3"})), 1)

    def test_csv_export(self):
        log = TrafficLog()
        log.add(TrafficLog.build_record(REQ, RES, "rtu_serial", 12.5))
        text = export_csv(log.records())
        self.assertTrue(text.startswith("﻿Nr;Zeit"))
        self.assertIn("12,5", text)


class PcapngTests(unittest.TestCase):
    def blocks(self, data: bytes):
        offset, out = 0, []
        while offset < len(data):
            block_type, length = struct.unpack_from("<II", data, offset)
            self.assertEqual(length % 4, 0)
            self.assertEqual(struct.unpack_from("<I", data, offset + length - 4)[0], length)
            out.append((block_type, data[offset:offset + length]))
            offset += length
        return out

    def test_structure_and_mbap_for_rtu(self):
        log = TrafficLog()
        row = TrafficLog.build_record(REQ, RES, "rtu_sniff", 8)
        row.update(source="Mithören", connection="COM4")
        log.add(row)
        blocks = self.blocks(export_pcapng(log.records(), "0.7.0"))
        self.assertEqual([b[0] for b in blocks], [0x0A0D0D0A, 1, 6, 6])
        epb = blocks[2][1]
        captured = struct.unpack_from("<I", epb, 20)[0]
        packet = epb[28:28 + captured]
        self.assertEqual(packet[12:14], b"\x08\x00")                 # IPv4
        self.assertEqual(struct.unpack(">H", packet[36:38])[0], 502)  # TCP-Zielport
        payload = packet[54:]
        self.assertEqual(payload[6:], REQ[:-2])                       # Unit + PDU ohne CRC
        self.assertIn(b"CRC ok", epb)


class SplitterTests(unittest.TestCase):
    def roles(self, frames):
        return [(frame.role, frame.data) for frame in frames]

    def test_bundled_request_and_response(self):
        splitter = FrameSplitter()
        frames = splitter.feed(REQ + RES, 1.0)
        self.assertEqual(self.roles(frames), [("request", REQ), ("response", RES)])

    def test_bytes_arrive_in_pieces(self):
        splitter = FrameSplitter()
        stream = REQ + RES + REQ2 + EXC
        frames = []
        for index in range(0, len(stream), 3):
            frames += splitter.feed(stream[index:index + 3], 1.0 + index / 1000)
        self.assertEqual([f.data for f in frames], [REQ, RES, REQ2, EXC])
        self.assertEqual([f.role for f in frames], ["request", "response", "request", "response"])

    def test_noise_before_frame_is_reported(self):
        splitter = FrameSplitter()
        frames = splitter.feed(b"\x00\xff\x13" + REQ, 1.0) + splitter.flush(2.0)
        self.assertEqual(frames[-1].data, REQ)
        self.assertEqual(frames[0].role, "unknown")
        self.assertEqual(b"".join(f.data for f in frames[:-1]), b"\x00\xff\x13")

    def test_fc06_echo_is_response(self):
        splitter = FrameSplitter()
        frames = splitter.feed(WRITE + WRITE, 1.0)
        self.assertEqual([f.role for f in frames], ["request", "response"])

    def test_corrupt_frame_after_gap(self):
        splitter = FrameSplitter()
        broken = REQ[:-1] + b"\x00"
        frames = splitter.feed(broken, 1.0) + splitter.flush(2.0) + splitter.feed(REQ, 2.1)
        self.assertEqual(frames[-1].data, REQ)
        self.assertFalse(frames[0].crc)

    def test_char_time(self):
        self.assertAlmostEqual(char_time(9600, "8N1"), 10 / 9600)
        self.assertAlmostEqual(char_time(9600, "8E1"), 11 / 9600)


class PairerTests(unittest.TestCase):
    def setUp(self):
        self.log = TrafficLog()
        self.stats = BusStats()
        self.pairer = Pairer(self.log, "COM4", 0.5, self.stats)
        self.splitter = FrameSplitter()

    def run_stream(self, chunks):
        for data, ts in chunks:
            for frame in self.splitter.feed(data, ts):
                self.pairer.handle(frame)
        for frame in self.splitter.flush(99):
            self.pairer.handle(frame)
        self.pairer.tick(100)

    def test_pairs_and_timing(self):
        self.run_stream([(REQ, 1.0), (RES, 1.025)])
        row = self.log.records()[0]
        self.assertEqual((row["status"], row["source"], row["duration_ms"]), ("ok", "Mithören", 25.0))
        self.assertEqual(self.stats.units[1]["responses"], 1)

    def test_missing_response_and_exception(self):
        self.run_stream([(REQ, 1.0), (REQ2, 2.0), (EXC, 2.02)])
        statuses = [row["status"] for row in self.log.records()]
        self.assertEqual(statuses, ["timeout", "exception"])
        self.assertEqual((self.stats.no_response, self.stats.exceptions), (1, 1))

    def test_corrupt_frame_counts_as_crc_error(self):
        self.run_stream([(REQ[:-1] + b"\x00", 1.0), (REQ, 3.0), (RES, 3.02)])
        statuses = [row["status"] for row in self.log.records()]
        self.assertEqual(statuses, ["crc", "ok"])
        self.assertEqual(self.stats.crc_errors, 1)


class FakeSerial:
    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.closed = False
        self.written = []

    @property
    def in_waiting(self):
        return len(self.chunks[0]) if self.chunks else 0

    def read(self, size):
        time.sleep(0.005)
        return self.chunks.pop(0) if self.chunks else b""

    def write(self, data):  # darf nie aufgerufen werden
        self.written.append(data)

    def close(self):
        self.closed = True


class SnifferTests(unittest.TestCase):
    def test_end_to_end_without_sending(self):
        fake = FakeSerial([REQ, RES, REQ2[:4], REQ2[4:], EXC])
        log = TrafficLog()
        sniffer = Sniffer(log, opener=lambda *args: fake)
        sniffer.start("COM4", 9600, "8N1", 0.5)
        self.assertTrue(sniffer.uses_port("com4"))
        deadline = time.time() + 3
        while time.time() < deadline and sniffer.status()["stats"]["responses"] < 2:
            time.sleep(0.02)
        status = sniffer.stop()
        self.assertFalse(status["running"])
        self.assertTrue(fake.closed)
        self.assertEqual(fake.written, [])
        rows = [row for row in log.records() if row["status"] != "info"]
        self.assertEqual([row["status"] for row in rows], ["ok", "exception"])
        self.assertEqual(status["stats"]["requests"], 2)

    def test_second_start_is_refused(self):
        fake = FakeSerial([])
        sniffer = Sniffer(TrafficLog(), opener=lambda *args: fake)
        sniffer.start("COM4", 9600, "8N1")
        try:
            with self.assertRaises(RuntimeError):
                sniffer.start("COM5", 9600, "8N1")
        finally:
            sniffer.stop()


if __name__ == "__main__":
    unittest.main()


class PortGuardTests(unittest.TestCase):
    def test_own_queries_blocked_while_sniffing(self):
        import modbus_core
        import sniffer as sniffer_module
        fake = FakeSerial([])
        original = sniffer_module.SNIFFER
        guard = Sniffer(TrafficLog(), opener=lambda *args: fake)
        sniffer_module.SNIFFER = guard
        try:
            guard.start("COM7", 9600, "8N1")
            target = modbus_core.Target("COM7", 0, 0.5, "rtu_serial", 0, 9600, "8N1")
            with self.assertRaises(modbus_core.InspectorError) as raised:
                with modbus_core._shared(target, "Decoder"):
                    pass
            self.assertEqual(raised.exception.status_code, 409)
            self.assertIn("mitgehört", str(raised.exception))
        finally:
            guard.stop()
            sniffer_module.SNIFFER = original
