# WeChat iOS Stream

用 USB 接收 iPhone 的全量本地备份流，在电脑端筛选微信数据库，按群名离线导出 JSON。适合手机备份很大、电脑放不下完整副本的情况。整个过程在本地运行，无需滚动微信窗口。

**节省的是电脑磁盘空间。** iPhone 仍会发送其他应用的备份数据，耗时取决于整个备份流。过滤后保留微信数据库和 iOS 备份元数据，不能拿来恢复整机。

```text
iPhone → USB → MobileBackup2
                  ├─ 微信联系人和消息库 → 保留 → 按群名选表 → JSON
                  ├─ 备份清单、设备信息和状态 → 保留
                  └─ 相册、媒体原件、其他 App 的文件正文 → 接收后丢弃
```

## 适用条件

- Windows 电脑、Python 3.13 和能传数据的 USB 线。安装或更新 [Apple 设备](https://support.apple.com/zh-cn/108967)，确认它能识别 iPhone。
- 仅在自己拥有或获授权的设备上操作。解锁 iPhone，在手机和电脑上完成[信任确认](https://support.apple.com/zh-cn/109054)。无需在 Apple 设备里点“立即备份”。
- 仅处理明确关闭本地备份加密的设备。程序不更改设置，也不读取密码。如果设备要求加密，请停止使用此工具。
- 消息必须存在于 iOS 备份流中。按群导出依赖微信的数据库结构，部分正文还需要相应的 Zstandard 压缩字典。**仅采集数据库不需要字典。**

## 1. 安装并检查

在 PowerShell 执行以下命令。下面使用虚拟环境中的 Python，不需要修改系统脚本执行策略。

```powershell
git clone https://github.com/fel1x-chen/wechat-ios-stream.git
Set-Location wechat-ios-stream
py -3.13 -m venv .venv
$py = ".\.venv\Scripts\python.exe"
& $py -m pip install -r requirements.txt
& $py stream.py check
```

只连接一台 iPhone。检查通过时会显示 iOS 版本、微信版本及备份加密状态。手机没有出现时先看 [Apple 的 USB 排查说明](https://support.apple.com/zh-cn/108643)。如果重新打开 PowerShell，请回到项目目录并重新设置 `$py`。

## 2. 接收备份流

选择本机的非同步盘目录。以下示例每次都创建新的子目录，避免覆盖上一次采集。请关闭正在运行的其他备份任务。

```powershell
$dest = Join-Path $env:LOCALAPPDATA ("WeChatStream\" + (Get-Date -Format yyyyMMdd-HHmmss))
& $py stream.py capture --out $dest
```

保持连接，按手机提示在手机上输入锁屏密码。终端会在接收数据时约每 5 秒报告接收量、累计写入量和已收完的微信文件数。设备百分比独立显示。刚开始命中为零很正常，文件传输顺序由手机决定。

| 参数 | 默认 | 作用 |
| --- | ---: | --- |
| `--wire-gib` | 256 | 告知手机的可接收容量，程序同时限制实际读取的 DeviceLink 数据量 |
| `--keep-gib` | 20 | 对所有保留的传入文件分块和协议内复制累计计费，包含传入的清单 |
| `--reserve-gib` | 5 | 下个数据块或复制操作会使可用磁盘低于该值时停止 |

以上取正整数，单位为 GiB。程序按**接收预算**回答 iOS 的容量查询。它可以大于实际剩余空间，真实磁盘保护由后两项单独执行。写入预算不包含本机生成的 plist、索引、文件系统开销和后续 JSON。请留足余量。

遇到空间预检错误 `MBErrorDomain/105` 时，参考报错中的所需字节数，按需增加接收预算，换新目录重跑。例如允许接收 512 GiB，传入文件累计写入最多 20 GiB，预留 10 GiB。

```powershell
$dest = Join-Path $env:LOCALAPPDATA ("WeChatStream\" + (Get-Date -Format yyyyMMdd-HHmmss))
& $py stream.py capture --out $dest --wire-gib 512 --keep-gib 20 --reserve-gib 10
```

## 3. 离线导出一个群

优先等到终端显示“备份流结束”且目录有 `finished` 标记。结束后可以拔线。将示例群名替换为完整群名或本地备注。

```powershell
& $py export_group.py $dest --group "桌游小组" --out "$dest\board-games.json"
```

导出程序只读打开清单和 SQLite，查找 `Friend.dbContactRemark` 的字段 1 或 3，要求恰好匹配一个群。它只查询该群的 `Chat_*` 消息表，按时间排序，按非零服务端消息编号去重。结果使用 ChatLab 风格的 `meta`、`members`、`messages` 结构。可解析的引用保留目标消息编号，非文字消息保留数据库正文或 XML，不含图片、语音等媒体原件。自己标记为 `SELF`，其他人优先使用消息里的标识，不自动猜昵称。

- **需要压缩字典**时，程序会显示缺失的 ID 并停止。用你已获授权使用、与该 ID 对应的本地 Zstandard 字典重跑。仓库不含微信字典，程序不会下载它。示例中的路径需自行替换。仅修改文件名无法匹配字典。
- **更换群名或字典**只需重跑离线导出。输出文件必须是新文件。请核对消息条数及起止时间，终端显示 UTC 时间。

```powershell
& $py export_group.py $dest --group "桌游小组" --dict "D:\Private\ios-5.zdict" --out "$dest\board-games.json"
```

### 提前停止后能不能导出

可以尝试。按一次 Ctrl+C，等程序退出再拔线。只有程序确认收完的微信文件才会登记在 `wechat.json`。检查是否同时有联系人库和消息分片，再明确选择部分导出。

```powershell
Get-Content -LiteralPath "$dest\wechat.json" -Encoding UTF8
& $py export_group.py $dest --partial --group "桌游小组" --out "$dest\partial.json"
```

缺字典时同样追加 `--dict`。提前结束的 JSON 会标记 `meta.partial = true`。命中若干个数据库、找到目标群、进度长时间没有变化，都无法证明所有分片到齐。未完成时可能漏掉其他账号、最新消息或 WAL。若缺文件、文件已移动、群名重复或检测到非空 WAL，请保留原目录，重新完整采集到新目录。没有断点续传功能。

## 数据范围和验证

- 按 `com.tencent.xin` 或设备报告的微信容器匹配 `Documents/<32 位十六进制账号目录>/DB/` 下的 `WCDB_Contact.sqlite`、`MM.sqlite`、`message_<数字>.sqlite` 及对应的 `-wal`、`-shm`。
- **采集范围是整个微信库。** 可能包含多个账号、私聊和其他群。备份元数据可能记录设备标识、已安装应用和其他文件的路径。未选文件在传输期间可能有零字节占位，第三方库在退出时尝试清理。请勿上传采集目录、日志、字典或导出结果。
- `wechat.json` 记录文件接收时的位置。iOS 收尾阶段可能移动文件，正常结束后以最终 `Manifest.db` 为准。显式 `--partial` 仅在没有 `finished` 标记时生效。使用 `finished` 的正常导出仍限于当前备份中可读的内容。
- 基于 [pymobiledevice3](https://github.com/doronz88/pymobiledevice3) 的 MobileBackup2 和 DeviceLink。容量计量依赖内部接口，安装时请使用 [11.84.0](https://pypi.org/project/pymobiledevice3/11.84.0/) 及本仓库锁定的直接依赖版本。

无需手机即可运行合成测试。测试覆盖文件过滤、流量和磁盘预算、完整清单与提前停止两种导出路径、压缩字典、消息引用和非空 WAL。测试只使用临时目录内生成的模拟数据。

```powershell
& $py -m unittest -v
```

原型在 Windows 上接收过真实 iPhone 备份流，并在提前停止后读出了指定群。整理后的导出核心已用保留的数据库离线回放。完整清单路径用合成数据验证，尚未在第二次真机全程传输中验证。
