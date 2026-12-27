"""Unit tests for bin/wechat_wal.py edge cases (pure stdlib unittest)."""
from __future__ import annotations

import hashlib
import hmac
import struct
import sys
import tempfile
import unittest
from pathlib import Path

BIN_DIR = Path(__file__).resolve().parents[1] / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import wechat_publish  # noqa: E402
import wechat_wal  # noqa: E402

PAGE_SIZE = 4096
MAGIC_LE = 0x377F0682
MAGIC_BE = 0x377F0683


def _make_wal(
    frames: list[tuple[int, int, bytes]],
    *,
    magic: int = MAGIC_LE,
    salt: bytes = b"\x01\x02\x03\x04\x05\x06\x07\x08",
    page_size: int = PAGE_SIZE,
    trailing: bytes = b"",
    frame_salts: list[bytes] | None = None,
) -> bytes:
    endian = "<" if magic == MAGIC_LE else ">"
    hdr_prefix = struct.pack(">IIII", magic, 3007000, page_size, 0) + salt
    state = wechat_wal._checksum(hdr_prefix, endian)
    out = bytearray(hdr_prefix + struct.pack(">II", *state))

    for idx, (pgno, db_size, page) in enumerate(frames):
        assert len(page) == page_size
        f_salt = frame_salts[idx] if frame_salts else salt
        fh_prefix = struct.pack(">II", pgno, db_size)
        if f_salt == salt:
            state = wechat_wal._checksum(page, endian, wechat_wal._checksum(fh_prefix, endian, state))
            cksum = state
        else:
            cksum = (0, 0)
        out.extend(fh_prefix + f_salt + struct.pack(">II", *cksum) + page)

    out.extend(trailing)
    return bytes(out)


def _page(tag: int) -> bytes:
    return bytes([tag & 0xFF]) * PAGE_SIZE


class WeChatWalTests(unittest.TestCase):
    def test_empty_wal_returns_empty(self) -> None:
        frames, final_pages = wechat_wal.parse_committed_frames(b"")
        self.assertEqual(frames, [])
        self.assertIsNone(final_pages)

    def test_invalid_header_raises(self) -> None:
        bad_cases = [
            b"\x00" * 10,  # truncated header
            struct.pack(">III", 0x12345678, 3007000, PAGE_SIZE) + b"\x00" * 20,  # bad magic
            struct.pack(">III", MAGIC_LE, 999, PAGE_SIZE) + b"\x00" * 20,  # bad version
            struct.pack(">III", MAGIC_LE, 3007000, 1024) + b"\x00" * 20,  # page size mismatch
        ]
        for bad_wal in bad_cases:
            with self.subTest(bad_wal=bad_wal[:12]):
                with self.assertRaises(wechat_wal.WalFormatError):
                    wechat_wal.parse_committed_frames(bad_wal)

    def test_bad_header_checksum_raises(self) -> None:
        wal = bytearray(_make_wal([]))
        wal[31] ^= 0xFF
        with self.assertRaisesRegex(wechat_wal.WalFormatError, "头部校验"):
            wechat_wal.parse_committed_frames(bytes(wal))

    def test_bad_frame_checksum_raises(self) -> None:
        wal = bytearray(_make_wal([(1, 1, _page(1))]))
        wal[-1] ^= 0xFF
        with self.assertRaisesRegex(wechat_wal.WalFormatError, "帧校验"):
            wechat_wal.parse_committed_frames(bytes(wal))

    def test_zero_pgno_raises(self) -> None:
        wal = _make_wal([(0, 1, _page(1))])
        with self.assertRaisesRegex(wechat_wal.WalFormatError, "页号无效"):
            wechat_wal.parse_committed_frames(wal)

    def test_uncommitted_frames_are_ignored(self) -> None:
        wal = _make_wal([
            (1, 0, _page(10)),  # uncommitted
            (2, 2, _page(20)),  # commits both 1 and 2
            (3, 0, _page(30)),  # dangling uncommitted tail
        ])
        frames, final_pages = wechat_wal.parse_committed_frames(wal)
        self.assertEqual(final_pages, 2)
        self.assertEqual([p for p, _ in frames], [1, 2])
        self.assertEqual(frames[0][1], _page(10))
        self.assertEqual(frames[1][1], _page(20))

    def test_salt_change_stops_reading_previous_generation(self) -> None:
        wal = _make_wal(
            [(1, 1, _page(1)), (2, 2, _page(2))],
            frame_salts=[
                b"\x01\x02\x03\x04\x05\x06\x07\x08",
                b"\xaa\xbb\xcc\xdd\xee\xff\x00\x11",
            ],
        )
        frames, final_pages = wechat_wal.parse_committed_frames(wal)
        self.assertEqual(final_pages, 1)
        self.assertEqual([p for p, _ in frames], [1])

    def test_db_size_shrink_truncates_committed_pages(self) -> None:
        wal = _make_wal([
            (1, 0, _page(1)),
            (2, 0, _page(2)),
            (3, 3, _page(3)),
            (1, 2, _page(9)),  # vacuum/shrink back to 2 pages
        ])
        frames, final_pages = wechat_wal.parse_committed_frames(wal)
        self.assertEqual(final_pages, 2)
        self.assertEqual(dict(frames), {1: _page(9), 2: _page(2)})

    def test_big_endian_checksum_supported(self) -> None:
        wal = _make_wal([(1, 1, _page(7))], magic=MAGIC_BE)
        frames, final_pages = wechat_wal.parse_committed_frames(wal)
        self.assertEqual(final_pages, 1)
        self.assertEqual(frames, [(1, _page(7))])

    def test_truncated_trailing_bytes_ignored(self) -> None:
        wal = _make_wal([(1, 1, _page(3))], trailing=b"\xde\xad\xbe\xef")
        frames, final_pages = wechat_wal.parse_committed_frames(wal)
        self.assertEqual(final_pages, 1)
        self.assertEqual(frames, [(1, _page(3))])

    def test_merge_into_and_merge_into_file_match(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            base_db = _page(1) + _page(2) + _page(3)
            wal = _make_wal([
                (2, 0, _page(22)),
                (1, 2, _page(11)),  # shrink from 3 -> 2 pages
            ])

            merged_bytes, info_mem = wechat_wal.merge_into(base_db, wal)

            db_file = tmp_path / "msg.db"
            db_file.write_bytes(base_db)
            info_file = wechat_wal.merge_into_file(db_file, wal)

            expected = {"frames": 2, "patched_pages": 2, "final_pages": 2}
            self.assertEqual(info_mem, expected)
            self.assertEqual(info_file, expected)
            self.assertEqual(db_file.read_bytes(), merged_bytes)
            self.assertEqual(len(merged_bytes), 2 * PAGE_SIZE)
            self.assertEqual(struct.unpack(">I", merged_bytes[28:32])[0], 2)

    def test_merge_into_file_bad_decrypt_length_leaves_file_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base_db = _page(5) + _page(6)
            db_file = Path(td) / "msg.db"
            db_file.write_bytes(base_db)
            wal = _make_wal([(1, 2, _page(9))])

            with self.assertRaisesRegex(wechat_wal.WalFormatError, "解密后页长度异常"):
                wechat_wal.merge_into_file(db_file, wal, decrypt_page=lambda _r, _p: b"short")

            self.assertEqual(db_file.read_bytes(), base_db)

    def test_sqlcipher4_hmac_verify_and_tamper_detection(self) -> None:
        enc_key = b"\x42" * 32
        db_salt = b"\x11" * 16
        mac_key = wechat_publish.derive_sqlcipher4_mac_key(enc_key, db_salt)
        self.assertEqual(len(mac_key), 32)

        page = bytearray(PAGE_SIZE)
        page[:16] = db_salt
        page[16 : PAGE_SIZE - 80] = b"\xab" * (PAGE_SIZE - 96)
        page[PAGE_SIZE - 80 : PAGE_SIZE - 64] = b"\xcd" * 16
        mac = hmac.new(mac_key, digestmod=hashlib.sha512)
        mac.update(page[16 : PAGE_SIZE - 64])
        mac.update(struct.pack("<I", 1))
        page[PAGE_SIZE - 64 :] = mac.digest()

        self.assertTrue(wechat_publish.verify_sqlcipher4_page_hmac(bytes(page), 1, mac_key))

        tampered = bytearray(page)
        tampered[20] ^= 0x01
        self.assertFalse(wechat_publish.verify_sqlcipher4_page_hmac(bytes(tampered), 1, mac_key))
        self.assertFalse(wechat_publish.verify_sqlcipher4_page_hmac(bytes(page), 2, mac_key))


if __name__ == "__main__":
    unittest.main()
