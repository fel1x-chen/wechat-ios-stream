"""Export one group by exact name from an unencrypted, filtered local capture."""

import argparse
import hashlib
import json
import plistlib
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree

import zstandard as zstd
from google.protobuf.empty_pb2 import Empty
from google.protobuf.unknown_fields import UnknownFieldSet
from pymobiledevice3.safe_paths import resolve_device_path

from stream import APP, DB_PATH

TYPES = {1: 0, 3: 1, 34: 2, 42: 27, 43: 3, 47: 5, 48: 8, 49: 24, 50: 23,
         62: 3, 64: 23, 10000: 80, 10002: 80}
APP_TYPES = {"57": 25, "5": 7, "6": 4, "19": 26, "62": 22, "2000": 21,
             "2001": 20, "8": 5, "107": 23}


def read_only(path):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True))


def manifest_files(root):
    folders = [p for p in root.iterdir() if p.is_dir() and (p / "Manifest.db").is_file()]
    if len(folders) != 1:
        raise ValueError("需要唯一的设备目录及其完整 Manifest.db")
    folder = folders[0]
    info = plistlib.loads((folder / "Manifest.plist").read_bytes())
    if info.get("IsEncrypted") is not False:
        raise ValueError("仅支持未加密备份")
    wal = folder / "Manifest.db-wal"
    if wal.exists() and wal.stat().st_size:
        raise ValueError("Manifest.db 仍有未合并的 WAL")
    with read_only(folder / "Manifest.db") as db:
        rows = db.execute("SELECT fileID, relativePath FROM Files WHERE flags=1 AND domain=? "
                          "AND relativePath LIKE 'Documents/%/DB/%'", ("AppDomain-" + APP,))
        for file_id, rel in rows:
            if DB_PATH.fullmatch(rel):
                if not re.fullmatch("[a-f0-9]{40}", file_id):
                    raise ValueError("清单文件标识异常")
                yield rel, resolve_device_path(folder, f"{file_id[:2]}/{file_id}")


def received_files(root):
    index = json.loads((root / "wechat.json").read_text(encoding="utf-8"))
    for rel, item in index.items():
        file = resolve_device_path(root, item["path"])
        if file.stat().st_size != item["size"]:
            raise ValueError("接收后文件大小发生变化")
        yield rel, file


def accounts(root, partial):
    if (root / "finished").exists():
        files = manifest_files(root)
    elif partial:
        print("警告：仅检查已收完的分片，可能缺少消息、账号或未合并的 WAL。")
        files = received_files(root)
    else:
        raise ValueError("备份流没有完成标记。确认已停止后，使用 --partial 读取已有文件。")
    result = {}
    for rel, file in files:
        match = DB_PATH.fullmatch(rel)
        if not match or not file.is_file():
            raise ValueError("微信文件缺失或索引路径异常")
        account, name = match.groups()
        if name.endswith("-wal") and file.stat().st_size:
            raise ValueError("发现非空 WAL，不能按静态数据库安全导出")
        if name.endswith(".sqlite"):
            if file.stat().st_size == 0:
                raise ValueError(f"{name} 是空文件，无法核对消息")
            result.setdefault(account, {})[name] = file
    return result


def find_room(groups, group):
    hits = []
    title = group.encode()
    for files in groups.values():
        contacts = files.get("WCDB_Contact.sqlite") or files.get("MM.sqlite")
        if not contacts:
            continue
        with read_only(contacts) as db:
            rows = db.execute("SELECT userName, CAST(dbContactRemark AS BLOB) FROM Friend "
                              "WHERE userName LIKE '%@chatroom' "
                              "AND instr(CAST(dbContactRemark AS BLOB), ?) > 0", (title,))
            for uid, remark in rows:
                fields = UnknownFieldSet(Empty.FromString(remark))
                if any(f.field_number in (1, 3) and f.data == title for f in fields):
                    hits.append((uid, files))
    if len(hits) != 1:
        raise ValueError(f"精确匹配到 {len(hits)} 个群，请检查群名、重名和联系人库")
    return hits[0]


def decoder(dictionary):
    codecs = {0: zstd.ZstdDecompressor()}
    if dictionary:
        data = zstd.ZstdCompressionDict(dictionary.read_bytes())
        if not data.dict_id():
            raise ValueError("需要带有字典 ID 的 Zstandard 字典")
        codecs[data.dict_id()] = zstd.ZstdDecompressor(dict_data=data)

    def decode(raw):
        if raw is None:
            return ""
        if raw.startswith(b"\x28\xb5\x2f\xfd"):
            key = zstd.get_frame_parameters(raw).dict_id
            if key not in codecs:
                raise ValueError(f"缺少 Zstandard 字典 ID {key}，请用 --dict 指定匹配的本地字典")
            raw = codecs[key].decompress(raw, max_output_size=64 * 1024 * 1024)
        return raw.decode("utf-8")

    return decode


def message(mid, ts, kind, direction, body):
    sender = "SELF" if direction == 0 else "UNKNOWN"
    if kind in (10000, 10002):
        sender = "SYSTEM"
    elif direction != 0:
        prefix = re.match(r"^([^:\s<>]+):\r?\n", body)
        if prefix:
            sender, body = prefix[1], body[prefix.end():]
    label = {"SELF": "我", "SYSTEM": "系统", "UNKNOWN": "发送者未识别"}.get(sender, sender)
    row = dict(sender=sender, accountName=label, timestamp=int(ts), type=TYPES.get(kind, 99),
               content=body, wechatType=kind)
    if mid and str(mid) != "0":
        row["platformMessageId"] = str(mid)
    if kind == 49:
        try:
            doc = ElementTree.fromstring(body)
        except ElementTree.ParseError:
            return row  # Keep the original XML if the app message is not well-formed.
        app = doc if doc.tag == "appmsg" else doc.find("appmsg")
        if app is not None:
            subtype = app.findtext("type")
            row["type"] = APP_TYPES.get(subtype, 24)
            title = app.findtext("title")
            if title:
                row.update(content=title, wechatContent=body)
            target = app.findtext("refermsg/svrid")
            if subtype == "57" and target:
                row["replyToMessageId"] = target
    if kind == 10002 and "revokemsg" in body:
        row["type"] = 81
    return row


def read_messages(room, files, decode):
    table = "Chat_" + hashlib.md5(room.encode(), usedforsecurity=False).hexdigest()
    messages, seen = [], {}
    for name, path in sorted(files.items()):
        if name == "WCDB_Contact.sqlite":
            continue
        with read_only(path) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                continue
            if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise ValueError(f"{name} 未通过 SQLite 完整性检查")
            rows = db.execute(f'SELECT MesSvrID, CreateTime, Type, Des, CAST(Message AS BLOB) '
                              f'FROM "{table}" ORDER BY CreateTime, MesLocalID')
            for mid, ts, kind, des, raw in rows:
                row = message(mid, ts, kind, des, decode(raw))
                key = row.get("platformMessageId")
                if key:
                    if key in seen:
                        if row != seen[key]:
                            raise ValueError("同一消息编号的内容不同，停止合并")
                        continue
                    seen[key] = row
                messages.append(row)
    if not messages:
        raise ValueError("没有找到该群的可读消息，确认消息分片已传完")
    messages.sort(key=lambda row: row["timestamp"])
    return messages


def export(root, group, output, dictionary=None, partial=False):
    if output.exists():
        raise FileExistsError("请指定尚不存在的新输出文件")
    room, files = find_room(accounts(root, partial), group)
    rows = read_messages(room, files, decoder(dictionary))
    labels = {r["sender"]: r["accountName"] for r in rows if r["sender"] != "SYSTEM"}
    result = dict(chatlab=dict(version="0.0.2", exportedAt=int(time.time())),
                  meta=dict(name=group, platform="wechat", type="group", groupId=room,
                            partial=not (root / "finished").exists()),
                  members=[dict(platformId=k, accountName=v) for k, v in labels.items()],
                  messages=rows)
    with output.open("x", encoding="utf-8") as dest:
        json.dump(result, dest, ensure_ascii=False, separators=(",", ":"))
    print(len(rows), "条消息，UTC 时间范围",
          *(datetime.fromtimestamp(r["timestamp"], tz=timezone.utc).isoformat() for r in (rows[0], rows[-1])))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="capture --out 指定的目录")
    parser.add_argument("--group", required=True, help="完全匹配的群名或备注")
    parser.add_argument("--out", type=Path, required=True, help="新 JSON 文件")
    parser.add_argument("--dict", type=Path, help="可选，匹配的 Zstandard 字典")
    parser.add_argument("--partial", action="store_true", help="确认接受不完整快照")
    args = parser.parse_args()
    try:
        export(args.root.resolve(), args.group, args.out, args.dict, args.partial)
    except (ValueError, OSError, sqlite3.Error, zstd.ZstdError) as error:
        raise SystemExit(str(error)) from None
