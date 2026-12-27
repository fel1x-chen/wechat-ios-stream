"""Offline tests using synthetic iOS transfer frames and tiny SQLite databases."""

import asyncio
import hashlib
import io
import json
import plistlib
import sqlite3
import struct
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock

import zstandard as zstd
from pymobiledevice3.services.device_link import DeviceLink
from pymobiledevice3.services.mobilebackup2 import Mobilebackup2Service

from export_group import decoder, export
from stream import Transfer

APP = "AppDomain-com.tencent.xin"
CONTAINER = "/private/var/mobile/Containers/Data/Application/TEST-ID"
DOC = "Documents/" + "a" * 32 + "/DB/"
ROOM = "123@chatroom"
GROUP = "桌游小组"


def frame(content):
    return struct.pack(">I", len(content)) + content


async def feed(root, items, keep=2**20, wire=2**24, reserve=0):
    data = io.BytesIO()
    for source, local, payload in items:
        data.write(frame(source.encode()) + frame(local.encode()))
        for pos in range(0, len(payload), 8192):
            data.write(frame(b"\x0c" + payload[pos:pos + 8192]))
        data.write(frame(b"\x00"))
    data.write(frame(b""))
    data.seek(0)
    connection = AsyncMock()
    connection.recvall.side_effect = data.read
    meter = Transfer(root, CONTAINER, wire, keep, reserve)
    link = DeviceLink(connection, root, preserve_file=lambda name, src:
                      Mobilebackup2Service.should_preserve_backup_file(name, src, meter.select))
    meter.attach(link)
    await link._dl_handlers["DLMessageGetFreeDiskSpace"]([])
    try:
        await link.upload_files([])
        assert link._reported_free_space == wire
        assert data.tell() == meter.received == len(data.getbuffer())
        assert all(not (root / p).stat().st_size for p in link._discarded_files)
    finally:
        link.cleanup_discarded_files()
    return meter


def sample_databases():
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE Friend(userName, dbContactRemark)")
        for room, name in [(ROOM, GROUP), ("456@chatroom", GROUP + "二群")]:
            raw = name.encode()
            db.execute("INSERT INTO Friend VALUES(?, ?)", (room, b"\x0a" + bytes([len(raw)]) + raw))
        db.commit()
        contact = db.serialize()
    with closing(sqlite3.connect(":memory:")) as db:
        table = "Chat_" + hashlib.md5(ROOM.encode(), usedforsecurity=False).hexdigest()
        db.execute(f"CREATE TABLE {table}(MesSvrID, CreateTime, Type, Des, Message, MesLocalID)")
        db.execute("CREATE TABLE Chat_unused(unrelated)")
        reply = "<msg><appmsg><title>周六</title><type>57</type>" \
                "<refermsg><svrid>101</svrid></refermsg></appmsg></msg>"
        db.executemany(f"INSERT INTO {table} VALUES(?,?,?,?,?,?)", [
            (102, 1700000100, 49, 0, reply, 2),
            (101, 1700000000, 1, 1, zstd.ZstdCompressor().compress("member:\n几点开局".encode()), 1),
        ])
        db.commit()
        return {"WCDB_Contact.sqlite": contact, "message_1.sqlite": db.serialize()}


class Tests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def test_stream(self):
        files = [
            (APP + "/" + DOC + "WCDB_Contact.sqlite", "one", b"contact"),
            (APP + "-" + DOC + "message_2.sqlite", "two", b"message"),
            (CONTAINER + "/" + DOC + "MM.sqlite", "three", b"main"),
            (APP + "/" + DOC + "message_2.sqlite-wal", "wal", b"wal"),
            (APP + "/" + DOC + "message_2.sqlite-shm", "shm", b"shm"),
            ("Manifest.db", "Manifest.db", b"catalog"),
            (APP + "/" + DOC + "extra.sqlite", "other", b"skip"),
            (APP + "/" + DOC + "MM.sqlite.bak", "copy", b"skip"),
            (APP + "/" + DOC + "Img/1.jpg", "image", b"skip"),
            ("CameraRollDomain/Media/DCIM/1.mov", "movie", b"x" * 2**20),
            ("AppDomain-com.example/" + DOC + "MM.sqlite", "foreign", b"skip"),
            ("AppDomain-com.example/Documents/com.tencent.xin/" + DOC + "MM.sqlite", "nested", b"skip"),
        ]
        limit = sum(len(item[2]) for item in files[:6])
        meter = asyncio.run(feed(self.root, files, keep=limit))
        self.assertEqual(meter.written, limit)
        self.assertEqual(len(meter.files), 5)
        self.assertGreater(meter.received, 2**20)
        actual = {p.name: p.read_bytes() for p in self.root.iterdir() if p.name != "wechat.json"}
        self.assertEqual(actual, {name: content for _, name, content in files[:6]})

    def test_guards(self):
        items = [(APP + "/" + DOC + "message_1.sqlite", "truncated", b"abc")]
        with self.assertRaisesRegex(OSError, "keep-gib"):
            asyncio.run(feed(self.root, items, keep=2))
        self.assertEqual((self.root / "truncated").stat().st_size, 0)
        self.assertFalse((self.root / "wechat.json").exists())
        with self.assertRaisesRegex(OSError, "wire-gib"):
            asyncio.run(feed(self.root, items, wire=10))
        with self.assertRaisesRegex(OSError, "reserve-gib"):
            asyncio.run(feed(self.root, items, reserve=2**62))

    def test_partial(self):
        items = [(APP + "/" + DOC + name, f"file-{i}", content)
                 for i, (name, content) in enumerate(sample_databases().items())]
        asyncio.run(feed(self.root, items))
        output = self.root / "chat.json"
        with self.assertRaisesRegex(ValueError, "partial"):
            export(self.root, GROUP, output)
        export(self.root, GROUP, output, partial=True)
        data = json.loads(output.read_text(encoding="utf-8"))
        self.assertTrue(data["meta"]["partial"])
        first, reply = data["messages"]
        self.assertEqual((first["sender"], first["content"]), ("member", "几点开局"))
        self.assertEqual((reply["sender"], reply["content"], reply["replyToMessageId"]),
                         ("SELF", "周六", "101"))
        with self.assertRaises(FileExistsError):
            export(self.root, GROUP, output, partial=True)
        with self.assertRaisesRegex(ValueError, "匹配到 0"):
            export(self.root, "桌游", self.root / "other.json", partial=True)

    def test_manifest(self):
        device = self.root / "device"
        device.mkdir()
        (self.root / "finished").touch()
        (device / "Manifest.plist").write_bytes(plistlib.dumps({"IsEncrypted": False}))
        with closing(sqlite3.connect(device / "Manifest.db")) as db:
            db.execute("CREATE TABLE Files(fileID, relativePath, domain, flags)")
            for name, payload in sample_databases().items():
                rel = DOC + name
                fid = hashlib.sha1(f"{APP}-{rel}".encode(), usedforsecurity=False).hexdigest()
                (device / fid[:2]).mkdir(exist_ok=True)
                (device / fid[:2] / fid).write_bytes(payload)
                db.execute("INSERT INTO Files VALUES(?,?,?,1)", (fid, rel, APP))
            db.commit()
        output = self.root / "result.json"
        export(self.root, GROUP, output)
        self.assertFalse(json.loads(output.read_text(encoding="utf-8"))["meta"]["partial"])
        (device / "Manifest.plist").write_bytes(plistlib.dumps({"IsEncrypted": True}))
        with self.assertRaisesRegex(ValueError, "加密"):
            export(self.root, GROUP, self.root / "unexpected.json")

    def test_dictionary(self):
        samples = [f"example payload {n} for testing messages".encode() for n in range(100)]
        data = zstd.train_dictionary(1024, samples)
        frame = zstd.ZstdCompressor(dict_data=data).compress(samples[0])
        with self.assertRaisesRegex(ValueError, "Zstandard"):
            decoder(None)(frame)
        path = self.root / "synthetic.zdict"
        path.write_bytes(data.as_bytes())
        self.assertEqual(decoder(path)(frame), samples[0].decode())

    def test_nonempty_wal(self):
        items = [(APP + "/" + DOC + "message_1.sqlite-wal", "wal", b"pending")]
        asyncio.run(feed(self.root, items))
        output = self.root / "ignored.json"
        with self.assertRaisesRegex(ValueError, "WAL"):
            export(self.root, GROUP, output, partial=True)
        self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
