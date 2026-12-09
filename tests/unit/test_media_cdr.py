from data_collect_dag.media_cdr import read_standard_media
import pytest


@pytest.mark.parametrize("endian,packet", [
    ("big", bytes.fromhex("00000000 00000001 00000002 00000002 7800 0000 00000001 00000002"
                          " 00000006 6d6f6e6f3800 01 00 00000003 00000003 030409")),
    ("little", bytes.fromhex("00010000 01000000 02000000 02000000 7800 0000 01000000 02000000"
                             " 06000000 6d6f6e6f3800 01 00 03000000 03000000 030409")),
])
def test_image_payload_references_serialized_buffer(endian, packet):
    image = read_standard_media("image", packet)
    assert (image.header.stamp.sec, image.header.stamp.nanosec, image.header.frame_id) == (1, 2, "x")
    assert (image.height, image.width, image.encoding, image.is_bigendian, image.step) == (1, 2, "mono8", True, 3)
    assert image.data.obj is packet
    assert image.data.tobytes() == b"\x03\x04\x09"
    with pytest.raises(ValueError, match="truncated"):
        read_standard_media("image", packet[:-1])


def test_unrecognized_representation_leaves_decoding_to_ros():
    assert read_standard_media("image", b"\x00\x06\x00\x00") is None
