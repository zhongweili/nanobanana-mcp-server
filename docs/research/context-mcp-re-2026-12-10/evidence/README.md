# 证据索引

样本：`/Applications/Context.app` 1.0.9 的拷贝，arm64 切片，SHA-256 前 16 位 `2a63884f29d4e352`。地址都是这个切片的虚拟地址。
反汇编节选来自 `llvm-objdump`，分号后面的存根名和字符串是自写脚本加的注释；每段不超过 30 行。

| 文件 | 内容 | 支撑的结论 |
|---|---|---|
| [e01-content-decoder.txt](e01-content-decoder.txt) | `Content.init(from:)` 的类型分派和未知类型的抛错 | Q1 第 1–3 条 |
| [e02-progress-keys.txt](e02-progress-keys.txt) | 进度通知参数的三个键名 | Q1 第 9 条 |
| [e03-progress-handler.txt](e03-progress-handler.txt) | 通知处理函数的进度分支只打日志 | Q1 第 8 条 |
| [e04-request-timeout.txt](e04-request-timeout.txt) | `requestTimeout` 初值 120 和超时任务 | Q1 第 11 条 |
| [e05-cancel-request.txt](e05-cancel-request.txt) | `cancelRequest`：先让等待方失败，再发 `notifications/cancelled` | Q1 第 13 条 |
| [e06-stdio-buffer.txt](e06-stdio-buffer.txt) | stdio 读取的水位和 128 MiB 上限 | Q2 第 1 条 |
| [e07-text-thresholds.txt](e07-text-thresholds.txt) | 文本预览的两个长度阈值 | Q2 第 5 条 |
| [e08-image-bubble.txt](e08-image-bubble.txt) | 图片气泡：`NSImage(data:)` 和 100 × 100 占位 | Q1 第 4 条 |
| [e09-raw-tab-and-debounce.txt](e09-raw-tab-and-debounce.txt) | Raw 标签的重新编码；工具页唯一的 `Task.cancel()` 是防抖 | Q1 第 6、14 条 |
| [e10-type-fields.txt](e10-type-fields.txt) | 12 个类型的字段表（Swift 反射元数据，不是伪代码） | Q1 第 1、5、10、16 条 |
| [e11-constants-and-tables.txt](e11-constants-and-tables.txt) | LRU 容量 25、通知方法表、错误视图文案、base64 策略、协议版本串 | Q1 第 3、10、16 条，Q2 第 3 条，Q3 第 1 条 |
| [e12-rea-summary.txt](e12-rea-summary.txt) | REA 两条命令的输出摘要和不可用的命令 | 评分表第 5 节 |
| [e13-nanobanana-old-protocol-probe.txt](e13-nanobanana-old-protocol-probe.txt) | 本仓库对四个握手协议版本各返回什么内容块 | 差距清单第 1 条 |

分析脚本留在 `/Volumes/SSD/scratch/T-P11-016/tools/`（`common.py`、`prep.py`、`xidx.py`、`dis.py`、`xr.py`、`fl.py`、`swiftmeta.py`、`imm.py`、`meta.py`、`mkevidence.sh`），没有入库。
Context 的源码克隆在 `/Volumes/SSD/scratch/T-P11-016/src/Context`（标签 `v1.0.9`，提交 `3bede38`），只用来打分，没有任何一行进入本仓库。
