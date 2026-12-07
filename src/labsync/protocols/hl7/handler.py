"""HL7 v2 over MLLP (VT ... FS CR), with original-mode acknowledgements and host queries."""

from __future__ import annotations

import time

from ...models import LabMessage, Query
from ..base import ProtocolHandler, SessionContext
from . import message as hl7

VT, FS, CR = 0x0B, 0x1C, 0x0D
MAX_MESSAGE = 16 * 1024 * 1024


# HL7 table 0211 (MSH-18) -> Python codec. ASCII is read as Latin-1 so that an instrument declaring
# ASCII but sending accented names (common) keeps them instead of turning them into U+FFFD.
CHARSETS = {
    "ASCII": "latin-1", "8859/1": "latin-1", "8859/2": "iso8859-2", "8859/5": "iso8859-5",
    "8859/7": "iso8859-7", "8859/9": "iso8859-9", "8859/15": "iso8859-15",
    "UNICODE UTF-8": "utf-8", "UNICODE": "utf-8", "UTF-8": "utf-8",
    "GB 18030-2000": "gb18030", "GB18030": "gb18030", "ISO IR87": "iso2022_jp", "KS X 1001": "euc_kr",
    "BIG-5": "big5", "CNS 11643-1992": "big5",
}


def msh18_charset(payload: bytes) -> str:
    """MSH-18 (character set) read from the raw bytes; the MSH segment itself is plain ASCII."""
    start = payload.find(b"MSH")
    if start < 0 or len(payload) < start + 4:
        return ""
    end = payload.find(b"\r", start)
    msh = payload[start:end if end > 0 else len(payload)].decode("latin-1")
    sep = msh[3]
    fields = msh.split(sep)
    # fields[0] is "MSH", fields[1] is MSH-2, so MSH-n is fields[n - 1]
    value = fields[17] if len(fields) > 17 else ""
    return value.split(msh[4] if len(msh) > 4 else "^")[0].strip().upper()


def mllp_wrap(text: str, encoding: str = "utf-8") -> bytes:
    return bytes([VT]) + text.encode(encoding, errors="replace") + bytes([FS, CR])


class Hl7Handler(ProtocolHandler):
    protocol_name = "HL7"

    def __init__(self, ctx: SessionContext):
        super().__init__(ctx)
        self.opts = hl7.Hl7Options.from_dict(ctx.options.get("hl7"))
        # An encoding set on the device wins; otherwise each message's MSH-18 decides (UTF-8 if absent).
        self.fixed_encoding = bool(ctx.options.get("encoding"))
        self.encoding = str(ctx.opt("encoding", "utf-8"))
        self._codec = self.encoding
        self.ack_mode = str(ctx.opt("ack", "always")).lower()  # always | never | msh15
        self.query_style = str(ctx.opt("query_style", "mindray")).lower()  # mindray | none
        self.idle_flush = float(ctx.opt("unframed_idle_seconds", 2.0))
        self.buf = bytearray()
        self.last_data = time.monotonic()

    async def data_received(self, data: bytes) -> None:
        self.buf.extend(data)
        self.last_data = time.monotonic()
        await self._drain()

    async def _drain(self) -> None:
        while True:
            start = self.buf.find(bytes([VT]))
            if start < 0:
                # No MLLP start byte: some devices send bare "MSH|..." over TCP/serial.
                if b"MSH" not in self.buf:
                    if len(self.buf) > MAX_MESSAGE:
                        self.buf.clear()
                    return
                start = self.buf.find(b"MSH")
                end = self.buf.find(bytes([FS]), start)
                if end < 0:
                    return  # wait for FS or the idle flush in tick()
                payload = bytes(self.buf[start:end])
                del self.buf[: end + 1]
            else:
                end = self.buf.find(bytes([FS]), start + 1)
                if end < 0:
                    if start > 0:
                        del self.buf[:start]
                    if len(self.buf) > MAX_MESSAGE:
                        self.log.error("[%s] HL7 message exceeds %d bytes; discarding", self.ctx.device_name, MAX_MESSAGE)
                        self.buf.clear()
                    return
                payload = bytes(self.buf[start + 1 : end])
                del self.buf[: end + 1]
            if self.buf[:1] == bytes([CR]):
                del self.buf[:1]
            await self._handle(payload)

    async def tick(self) -> None:
        # Flush a bare (unframed) HL7 message after a quiet period.
        if self.buf and time.monotonic() - self.last_data > self.idle_flush and b"MSH" in self.buf and bytes([VT]) not in self.buf:
            payload = bytes(self.buf[self.buf.find(b"MSH"):])
            self.buf.clear()
            await self._handle(payload)

    def _codec_for(self, payload: bytes) -> str:
        if self.fixed_encoding:
            return self.encoding
        charset = msh18_charset(payload)
        if charset:
            return CHARSETS.get(charset, self.encoding)
        try:
            payload.decode(self.encoding)
        except (UnicodeDecodeError, LookupError):
            return "latin-1"  # undeclared and not valid UTF-8: Latin-1 keeps every byte readable
        return self.encoding

    async def _handle(self, payload: bytes) -> None:
        codec = self._codec = self._codec_for(payload)
        text = payload.decode(codec, errors="replace")
        try:
            parsed = hl7.parse(text)
        except ValueError as exc:
            self.log.warning("[%s] invalid HL7 message: %s", self.ctx.device_name, exc)
            msg = LabMessage(device_id=self.ctx.device_id, protocol=self.protocol_name, raw=payload,
                             message_type="unknown", warnings=[f"invalid HL7: {exc}"])
            await self.emit(msg)
            return

        try:
            lab = hl7.to_lab_message(parsed, self.ctx.device_id, self.opts)
            ack_code, ack_text = "AA", ""
        except Exception as exc:
            self.log.exception("[%s] failed to interpret HL7 %s", self.ctx.device_name, parsed.message_type)
            lab = LabMessage(device_id=self.ctx.device_id, protocol=self.protocol_name, message_type="unknown",
                             warnings=[f"interpretation failed: {exc}"])
            ack_code, ack_text = "AE", str(exc)
        lab.raw = payload
        mtype = parsed.msh.get(9, 1).upper()

        if mtype in ("QRY", "QBP"):
            lab.message_type = "query"
            lab.queries.append(self._query_from(parsed))
            await self.emit(lab)
            await self._answer_query(parsed, lab.queries[0])
            return

        try:
            await self.emit(lab)
        except Exception as exc:
            # Not stored, so never answer AA: the instrument would discard a result we do not have.
            self.log.error("[%s] message %s not stored: %s", self.ctx.device_name, parsed.msh.get(10), exc)
            if mtype != "ACK" and self.ack_mode != "never":
                await self.write(mllp_wrap(hl7.build_ack(parsed, "AE", "LIS could not store the message; resend"),
                                           codec))
            return
        if mtype == "ACK":
            return
        if self.ack_mode == "never":
            return
        if self.ack_mode == "msh15" and parsed.msh.get(15).upper() in ("NE", "ER"):
            return
        ack = hl7.build_ack(parsed, ack_code, ack_text)
        await self.write(mllp_wrap(ack, codec))

    def _query_from(self, parsed: hl7.Hl7Message) -> Query:
        q = Query()
        qrd = parsed.first("QRD")
        if qrd is not None:
            # QRD-8 "who subject filter" carries the sample barcode on Mindray analyzers.
            sid = qrd.get(8)
            if sid:
                q.specimen_ids.append(sid)
        qpd = parsed.first("QPD")
        if qpd is not None:
            for n in (3, 4):
                v = qpd.get(n)
                if v and v not in q.specimen_ids:
                    q.specimen_ids.append(v)
        q.raw_fields = {"message_type": parsed.message_type}
        return q

    async def _answer_query(self, parsed: hl7.Hl7Message, query: Query) -> None:
        orders = await self.lookup_orders(query)
        mtype = parsed.message_type.upper()
        responses: list[str] = []
        if mtype.startswith("QRY") and self.query_style == "mindray":
            responses.append(hl7.build_qck(parsed, bool(orders)))
            for order in orders:
                responses.append(hl7.build_mindray_dsr(parsed, order))
        else:
            responses.append(hl7.build_ack(parsed, "AA", "no orders" if not orders else ""))
        for text in responses:
            await self.write(mllp_wrap(text, self._codec))
        out = LabMessage(device_id=self.ctx.device_id, protocol=self.protocol_name, message_type="order",
                         raw="\n".join(responses).encode(self._codec, errors="replace"))
        out.meta["direction"] = "out"
        out.meta["orders"] = len(orders)
        await self.record_outbound(out)
