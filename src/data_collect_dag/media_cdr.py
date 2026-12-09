"""Read standard ROS2 media metadata while retaining the DDS payload as a view."""
from __future__ import annotations

import struct
from types import SimpleNamespace
from typing import Optional


STANDARD_MEDIA = {
    "image": "sensor_msgs/msg/Image",
    "pointcloud": "sensor_msgs/msg/PointCloud2",
}


class _Cdr:
    def __init__(self, packet: bytes) -> None:
        self.data = memoryview(packet)
        self.offset = 4
        self.u32 = struct.Struct("<I" if packet[1] == 1 else ">I")
        self.i32 = struct.Struct("<i" if packet[1] == 1 else ">i")

    def _word(self, codec: struct.Struct) -> int:
        # Alignment is relative to the body following the four-byte header.
        offset = (self.offset + 3) & ~3
        self.offset = offset + 4
        return codec.unpack_from(self.data, offset)[0]

    def uint(self) -> int:
        return self._word(self.u32)

    def integer(self) -> int:
        return self._word(self.i32)

    def octet(self) -> int:
        value = self.data[self.offset]
        self.offset += 1
        return value

    def sequence(self) -> memoryview:
        length = self.uint()
        start = self.offset
        self.offset += length
        if self.offset > len(self.data):
            raise ValueError("truncated CDR string or sequence")
        return self.data[start:self.offset]

    def string(self) -> str:
        data = self.sequence()
        if not data or data[-1] != 0:
            raise ValueError("CDR string is missing its terminator")
        return data[:-1].tobytes().decode("utf-8")


def read_standard_media(role: str, packet: bytes) -> Optional[SimpleNamespace]:
    """Decode CDR1 metadata. Other representations use ROS type support."""
    if len(packet) < 4:
        raise ValueError("missing CDR encapsulation")
    if packet[:2] not in (b"\x00\x00", b"\x00\x01"):
        return None
    cdr = _Cdr(packet)
    stamp = SimpleNamespace(sec=cdr.integer(), nanosec=cdr.uint())
    header = SimpleNamespace(stamp=stamp, frame_id=cdr.string())
    height, width = cdr.uint(), cdr.uint()
    if role == "image":
        encoding, bigendian, step = cdr.string(), cdr.octet(), cdr.uint()
        return SimpleNamespace(header=header, height=height, width=width, encoding=encoding,
                               is_bigendian=bool(bigendian), step=step, data=cdr.sequence())
    count = cdr.uint()
    if count > (len(packet) - cdr.offset) // 12:
        raise ValueError("invalid PointCloud2 fields sequence")
    fields = [SimpleNamespace(name=cdr.string(), offset=cdr.uint(), datatype=cdr.octet(), count=cdr.uint())
              for _ in range(count)]
    bigendian, point_step, row_step = cdr.octet(), cdr.uint(), cdr.uint()
    data, dense = cdr.sequence(), cdr.octet()
    return SimpleNamespace(header=header, height=height, width=width, fields=fields, point_step=point_step,
                           row_step=row_step, data=data, is_bigendian=bool(bigendian), is_dense=bool(dense))
