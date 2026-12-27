"""Receive a trusted iPhone's local backup and keep WeChat databases plus backup metadata."""

import argparse
import asyncio
import json
import logging
import re
import shutil
import time
from contextlib import asynccontextmanager
from pathlib import Path

from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.safe_paths import resolve_device_path
from pymobiledevice3.services.installation_proxy import InstallationProxyService
from pymobiledevice3.services.mobilebackup2 import Mobilebackup2Service
from pymobiledevice3.usbmux import list_devices

GIB = 1024**3
APP = "com.tencent.xin"
DB_PATH = re.compile(
    r"Documents/([0-9a-fA-F]{32})/DB/"
    r"((?:MM|WCDB_Contact|message_\d+)\.sqlite(?:-wal|-shm)?)\Z"
)


def matcher(container):
    folder = Path(container).name
    if not folder:
        raise ValueError("微信容器路径为空")
    prefix = (rf"(?:/?(?:AppDomain-)?com\.tencent\.xin[-/]|"
              rf"(?:(?:/private)?/var/mobile/Containers/Data/Application/)?{re.escape(folder)}/)")
    return re.compile(prefix + DB_PATH.pattern).fullmatch


class Transfer:
    def __init__(self, root, container, wire, keep, reserve):
        self.root = root
        self.match = matcher(container)
        self.wire = wire
        self.keep = keep
        self.reserve = reserve
        self.received = self.written = 0
        self.last = time.monotonic()
        self.files = {}

    def select(self, entry):
        source = entry.device_name
        match = self.match(source)
        if match:
            rel = f"Documents/{match[1]}/DB/{match[2]}"
            if rel in self.files:
                raise ValueError("收到重复的微信文件，停止以免覆盖已完成的内容")
            return True
        if source.endswith("/DB/WCDB_Contact.sqlite") and DB_PATH.search(source) and (
            APP in source or "/Containers/Data/Application/" in source
        ):
            raise ValueError("联系人库与已知微信容器不符，停止以免遗漏")
        return False

    def report(self):
        print(f"已接收 {self.received/GIB:.3f} GiB | 累计写入 {self.written/GIB:.3f} GiB"
              f" | 已收完微信文件 {len(self.files)} 个", flush=True)

    def charge(self, size):
        if self.written + size > self.keep:
            raise OSError("超过 --keep-gib 允许的累计写入量")
        if shutil.disk_usage(self.root).free < self.reserve + size:
            raise OSError("剩余空间不足，已触发 --reserve-gib")
        self.written += size

    def completed(self, name, source):
        match = self.match(source)
        if not match:
            return
        file = resolve_device_path(self.root, name)
        rel = f"Documents/{match[1]}/DB/{match[2]}"
        self.files[rel] = {"path": file.relative_to(self.root).as_posix(), "size": file.stat().st_size}
        temp = self.root / "wechat.tmp"
        temp.write_text(json.dumps(self.files, indent=2), encoding="utf-8")
        temp.replace(self.root / "wechat.json")
        print(f"收到 {match[2]} ({file.stat().st_size:,} 字节)", flush=True)

    def attach(self, link):
        # These hooks depend on pymobiledevice3's pinned DeviceLink implementation.
        read = link._recvall
        consume = link._consume_file_transfer

        async def capacity(_):
            self.charge(0)
            remaining = self.wire - self.received
            link._reported_free_space = remaining
            await link.status_response(0, status_dict=remaining)

        async def metered_read(size):
            if size < 0 or self.received + size > self.wire:
                raise OSError("读取长度异常或超过 --wire-gib 接收预算")
            chunk = await read(size)
            self.received += len(chunk)
            if time.monotonic() - self.last >= 5:
                self.charge(0)
                self.report()
                self.last = time.monotonic()
            return chunk

        async def write_limited(size, code, destination=None):
            if destination is None:
                return await consume(size, code)

            class Writer:
                def write(_, data):
                    self.charge(len(data))
                    return destination.write(data)

            return await consume(size, code, Writer())

        async def copy_limited(message):
            source = resolve_device_path(link.root_path, message[1])
            if source.is_file():
                self.charge(source.stat().st_size)
            elif source.is_dir():
                self.charge(sum(p.stat().st_size for p in source.rglob("*") if p.is_file()))
            await link.copy_item(message)

        link._recvall = metered_read
        link._consume_file_transfer = write_limited
        link.post_file_receive = self.completed
        link._dl_handlers["DLMessageGetFreeDiskSpace"] = capacity
        link._dl_handlers["DLMessageCopyItem"] = copy_limited


class FilteredBackup(Mobilebackup2Service):
    @asynccontextmanager
    async def device_link(self, backup_directory, **options):
        async with super().device_link(backup_directory, **options) as link:
            self.transfer.attach(link)
            yield link


async def run(args):
    devices = [d for d in await list_devices() if d.connection_type == "USB"]
    if len(devices) != 1:
        raise SystemExit("请用数据线连接且只连接一台 iPhone，然后解锁并信任此电脑。")
    async with await create_using_usbmux(
        serial=devices[0].serial, connection_type="USB", autopair=False
    ) as device:
        if not device.paired:
            raise SystemExit("请先在 Apple 设备和 iPhone 上完成信任。")
        encrypted = await device.get_value("com.apple.mobile.backup", "WillEncrypt")
        async with InstallationProxyService(device) as apps:
            result = await apps.lookup({
                "BundleIDs": [APP], "ReturnAttributes": ["Container", "CFBundleShortVersionString"]
            })
        wechat = result.get(APP, {})
        print("iOS", device.product_version, "| 微信", wechat.get("CFBundleShortVersionString"),
              "| 备份加密", encrypted)
        if encrypted is not False:
            raise SystemExit("仅支持明确为未加密的本地备份。未修改手机设置。")
        if not wechat.get("Container"):
            raise SystemExit("未找到微信或无法读取其容器信息。")
        if args.command == "check":
            print("USB 信任与容器检查通过。")
            return
        root = args.out.resolve()
        root.mkdir(parents=True, exist_ok=False)
        meter = Transfer(root, wechat["Container"], args.wire_gib * GIB,
                         args.keep_gib * GIB, args.reserve_gib * GIB)
        meter.charge(0)
        print("开始全量备份流。请留意手机口令提示，保持 USB 连接。Ctrl+C 可中止。", flush=True)
        pct = -1

        def progress(value):
            nonlocal pct
            if int(value) > pct:
                pct = int(value)
                print(f"设备进度 {pct}%", flush=True)

        try:
            async with FilteredBackup(device) as service:
                service.transfer = meter
                await service.backup(full=True, backup_directory=root, filter_callback=meter.select,
                                     progress_callback=progress)
        finally:
            meter.report()
        if not meter.files:
            raise SystemExit("备份流结束，但没有收完任何微信数据库文件。请核对微信版本和路径。")
        (root / "finished").touch()
        print("备份流结束。请用 export_group.py 读取最终清单并导出指定群。")


def positive(text):
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("请填写正整数 GiB")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="检查 USB 信任、微信和备份加密状态")
    capture = commands.add_parser("capture", help="接收全量流，按文件路径过滤")
    capture.add_argument("--out", type=Path, required=True, help="必须是不存在的新目录")
    capture.add_argument("--wire-gib", type=positive, default=256, help="接收预算，默认 256 GiB")
    capture.add_argument("--keep-gib", type=positive, default=20, help="传入文件写入预算，默认 20 GiB")
    capture.add_argument("--reserve-gib", type=positive, default=5, help="剩余空间保护，默认 5 GiB")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        raise SystemExit("已中止。已收完的文件仍在，缺少最终清单时只能尝试 --partial。") from None
    except (OSError, ValueError) as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
