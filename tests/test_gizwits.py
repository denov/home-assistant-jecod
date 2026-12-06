import pytest

from custom_components.jecod.gizwits import (
    HEADER,
    MAX_FRAME_LENGTH,
    Cmd,
    Frame,
    FrameAssembler,
    HardwareInfo,
    ProtocolError,
    decode_frame,
    encode_frame,
    encode_varint,
    parse_advert,
)

from .fake_pump import FRESH_STATUS, HARDWARE_INFO, PASSCODE, chunks


def test_frames_match_capture():
    assert encode_frame(Cmd.GET_PASSCODE) == bytes.fromhex("0000000303000006")
    assert encode_frame(Cmd.LOGIN, PASSCODE) == bytes.fromhex("000000030f000008000a4142434445464748494a")
    read = encode_frame(Cmd.CONTROL, bytes.fromhex("0000000102"))
    assert read == bytes.fromhex("00000003080000930000000102")
    assert decode_frame(read) == Frame(Cmd.CONTROL, bytes.fromhex("0000000102"))


def test_a_frame_claiming_to_be_huge_is_not_buffered():
    """A device (or one spoofing it) can't make the assembler hold megabytes."""
    asm = FrameAssembler()
    huge = HEADER + encode_varint(MAX_FRAME_LENGTH + 1) + bytes((0, 0, 0x93)) + bytes(13)
    assert asm.feed(huge) == []
    assert asm.dropped == 1
    read = encode_frame(Cmd.CONTROL, bytes.fromhex("0000000102"))
    assert asm.feed(read) == [decode_frame(read)]  # the next real frame still comes through


def test_hardware_info_text_is_printable():
    """It comes from the device and ends up in logs and terminals: no escape sequences."""
    info = HardwareInfo.parse(b"\x1b[2J" + HARDWARE_INFO[4:])
    assert info.module_hardware.startswith("\ufffd[2J")


def test_varint():
    assert encode_varint(3) == b"\x03"
    assert encode_varint(416) == b"\xa0\x03"  # the length of a pump write
    assert encode_varint(128) == b"\x80\x01"


def test_decode_frame_rejects_bad_length():
    with pytest.raises(ProtocolError):
        decode_frame(bytes.fromhex("00000003090000930000000102"))


def test_assembler_long_frame_in_20_byte_chunks():
    reply = encode_frame(Cmd.CONTROL_REPLY, bytes.fromhex("0000000103") + FRESH_STATUS)
    asm = FrameAssembler()
    out = []
    for c in chunks(reply):
        out += asm.feed(c)
    assert out == [decode_frame(reply)]
    assert len(chunks(reply)[-1]) == 15  # as captured
    assert asm.dropped == 0


def test_assembler_several_frames_in_one_notification():
    a, b = encode_frame(Cmd.LOGIN_RESULT, b"\x00"), encode_frame(Cmd.NEED_RESET, b"\x01")
    assert FrameAssembler().feed(a + b) == [decode_frame(a), decode_frame(b)]


def test_assembler_drops_stray_chunks():
    asm = FrameAssembler()
    assert asm.feed(b"\xee" * 20) == []
    assert asm.dropped == 1
    assert asm.feed(encode_frame(Cmd.LOGIN_RESULT, b"\x00")) == [Frame(Cmd.LOGIN_RESULT, b"\x00")]


def test_assembler_frame_starting_mid_notification():
    """A short frame and the start of a long one in one notification, the rest in full chunks."""
    ack = encode_frame(Cmd.CONTROL_REPLY, bytes.fromhex("00000002"))
    report = encode_frame(Cmd.REPORT, b"\x04" + FRESH_STATUS)
    asm = FrameAssembler()
    out = []
    for c in chunks(ack + report):
        out += asm.feed(c)
    assert out == [decode_frame(ack), decode_frame(report)]
    assert asm.dropped == 0


@pytest.mark.parametrize("lost", [1, 10, 19, 20])
def test_assembler_drops_a_frame_with_a_lost_chunk(lost):
    """What a busy ESPHome proxy does: one notification never arrives. The frame is dropped,
    and the next frame comes through whole."""
    report = encode_frame(Cmd.REPORT, b"\x04" + FRESH_STATUS)
    reply = encode_frame(Cmd.CONTROL_REPLY, bytes.fromhex("0000000303") + FRESH_STATUS)
    asm = FrameAssembler()
    out = []
    for n, c in enumerate(chunks(report)):
        if n != lost:
            out += asm.feed(c)
    for c in chunks(reply):
        out += asm.feed(c)
    assert out == [decode_frame(reply)]
    assert asm.dropped == 1


def test_assembler_never_emits_a_mixed_frame():
    """A report and a read reply sent at once, chunks alternating: nothing corrupt comes out."""
    report = encode_frame(Cmd.REPORT, b"\x04" + FRESH_STATUS)
    reply = encode_frame(Cmd.CONTROL_REPLY, bytes.fromhex("0000000303") + FRESH_STATUS)
    mixed = [c for pair in zip(chunks(report), chunks(reply), strict=False) for c in pair]
    asm = FrameAssembler()
    out = []
    for c in mixed:
        out += asm.feed(c)
    assert all(f in (decode_frame(report), decode_frame(reply)) for f in out)
    assert asm.dropped >= 1


def test_hardware_info():
    info = HardwareInfo.parse(HARDWARE_INFO)
    assert info.module_hardware == "0ESP32C3"
    assert info.module_software == "04X3JB0S"
    assert info.mcu_hardware == "00000001"
    assert info.mcu_software == "00000001"
    assert info.product_key == "54114ccdac1e41c0bb17e222887c07ba"
    assert info.module_info == ""


def test_parse_advert():
    adv = parse_advert(
        {
            0xF806: bytes.fromhex("5b1b123456"),
            0x5410: bytes.fromhex("114ccdac1e41c0bb17e222887c07ba0109"),
        }
    )
    assert adv is not None
    assert adv.wifi_mac == "F8:5B:1B:12:34:56"
    assert adv.product_key == "54114ccdac1e41c0bb17e222887c07ba"
    assert adv.flags == b"\x01\x09"
    assert parse_advert({0x004C: b"\x10\x06"}) is None
