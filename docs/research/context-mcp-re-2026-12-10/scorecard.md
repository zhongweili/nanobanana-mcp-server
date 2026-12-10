# Context 1.0.9 逆向：评分表（T-P11-016）

这张表衡量的是这次逆向做得有多准，供下次同类任务参考。结论本身见 [README.md](README.md)。

## 一览

| 项目 | 结果 |
|---|---|
| 盲测预测 | 28 条，提交 `31e00e3`（2026-12-10 02:02），早于读任何源码 |
| 预测对照 `v1.0.9` 源码 | 一致 28，冲突 0，源码没覆盖 0；其中 2 条一致但说得不全 |
| 预测里的 6 项未知 | 对照源码后全部有了答案 |
| 动态验证 | 没做（任务书规定不做）：验了 0 条，证实 0 条，推翻 0 条 |
| 编造检查 | 随机抽 5 条静态结论，5 条的地址和内容都真实存在；其中 2 条表述不完整，已更正 |
| Q1–Q3 | 全部完成：Q1 17 条，Q2 7 条，Q3 6 条 |
| 差距清单 | 8 条；2 条在 B 阶段实现，3 条需创始人，1 条待排，2 条不采纳 |

## 1. 预测对照源码

对照材料是 `github.com/indragiek/Context` 的标签 `v1.0.9`（提交 `3bede38`，和样本同一天发布），在 `31e00e3` 之后才克隆和阅读。
OAuth、Keychain、反馈、更新相关的文件没有读。

| 编号 | 预测 | 源码位置 | 对照 |
|---|---|---|---|
| P1 | 内容块四种，按 `type` 分派 | `Schema.swift:110–114` | 一致 |
| P2 | 其他类型抛 `Unknown content type`，整个响应失败 | `Schema.swift:145–150`，`Client.swift:655–664` | 一致 |
| P3 | `data` 解码时变 `Data`，`mimeType` 必填 | `Schema.swift:134–137` | 一致 |
| P4 | `NSImage(data:)`，失败时 100 × 100 占位 | `MessageThreadView.swift:151–161` | 一致 |
| P5 | 结果只有 `content`、`isError` | `Schema.swift:1026–1038` | 一致 |
| P6 | Raw 是重新编码的模型 | `ToolDetailView.swift:308–317` | 一致（预测标推断；A1 用类型元数据升成了静态） |
| P7 | 嵌入资源 `text` / `blob`，都没有时报错 | `Schema.swift:80–88` | 一致 |
| P8 | 资源条目、弹出层、按 MIME 预览 | `MessageThreadView.swift:261–267`，`PreviewView.swift:15–34` | 一致 |
| P9 | `Resource`、`Tool` 的字段 | `Schema.swift:458–468、977–989` | 一致 |
| P10 | 不带 `progressToken` | `Schema.swift:1013–1022` | 一致 |
| P11 | 进度通知只打日志 | `Client.swift:691` | 一致 |
| P12 | 进度字段 `id`、`progress`、`message`；按规范的通知解码失败 | `Schema.swift:368–380`，`Client.swift:655–656` | 一致（失败后去了哪预测里是未知，源码：静默丢弃） |
| P13 | 加载中只有转圈 | `ToolResponseView.swift:56–62` | 一致 |
| P14 | 固定 120 秒超时，进度不延长 | `Client.swift:94、500–517` | 一致 |
| P15 | 取消实现和触发点 | `Client.swift:485–490、522–530` | 一致 |
| P16 | 工具页没有取消入口 | `ToolDetailView.swift:65–76、302` | 一致 |
| P17 | 服务器发来的取消 | `Client.swift:719–732` | 一致 |
| P18 | 9 种通知方法 | `Transport.swift:227–235` | 一致 |
| P19 | stdio 水位和 128 MiB 上限 | `StdioTransport.swift:474–502` | 一致 |
| P20 | 不缩放、不落盘，LRU 25 条 | `ToolCacheDependency.swift:47`，`LRUCache.swift:10` | 一致 |
| P21 | 文本预览 5,000,000 和 1,000,000 两个阈值 | `PreviewView.swift:54、162` | 一致 |
| P22 | Raw 不截断 | `JSONContentView.swift:70` | 一致（漏了超过 10,000 字符延后高亮这一点） |
| P23 | 只在预览音视频、保存、分享、QuickLook 时写临时文件 | `ResourceOperations.swift:72–108`，`PreviewView.swift:309–316` | 一致但不全：文件名取自 URI，`resource.txt` / `resource.bin` 只是兜底 |
| P24 | `Request Failed`、`Error <code>`、`Details:`、`... and N more` | `JSONRPCErrorView.swift:20–62` | 一致 |
| P25 | 解码失败显示 `Invalid Response` | `JSONRPCErrorView.swift:81–92` | 一致 |
| P26 | `isError` 没有区别对待 | app 目录里只有 `ToolDetailView.swift` 读它 | 一致 |
| P27 | `ClientError` 文案 | `Client.swift:59–80` | 一致 |
| P28 | 连接错误进带时间戳的列表，横幅显示 | `ServerFeature.swift:10–13`，`ServerView.swift:14、162` | 一致 |

小计：一致 28，冲突 0，未覆盖 0。

预测里列的 6 项未知，对照后的答案：

| 未知项 | 答案 | 源码位置 |
|---|---|---|
| HTTP 的 `responseTimeout`，app 是否改 `requestTimeout` | 30 秒，只用于 `initialize`；app 不改 | `StreamableHTTPTransport.swift:83、311–315` |
| 图片气泡的最大尺寸，点击行为 | 没有上限，按原始尺寸；点击弹出预览面板 | `MessageThreadView.swift:151–184` |
| Raw 的输入是不是重新编码的模型 | 是（静态阶段已确认） | `ToolDetailView.swift:308–317` |
| 超时后会不会发取消通知 | 不会 | `Client.swift:503–529` |
| `annotations` 怎么显示 | 鼠标悬停提示里的 `Audience:` 和 `Priority:` | `MessageThreadView.swift:49–65` |
| 进度通知解码失败去了哪 | 静默丢弃 | `Client.swift:655–656` |

源码里有、预测没有覆盖的内容，共 4 条，都已写进 README：文本块用 Markdown 渲染且不保留单个换行（Q1 第 17 条）；
`isError` 缺省时被补成 `false` 再进 Raw（Q1 第 6 条）；超时等其他错误走标题为 `Error` 的通用视图（Q3 第 6 条）；`error.data` 超过 5 行才收起（Q3 第 1 条）。

一致率高的原因要说清楚，免得高估方法：这个二进制虽然去了符号，但 Swift 反射元数据完整，类型名、字段名、枚举 case 名都是原名，
日志和报错字符串也都在，协议模型几乎可以直接读出来。界面层的预测只挑了能用「有没有某个调用」判断的说法，布局细节（尺寸、间距）基本没有预测。

## 2. 动态验证

没有做。任务书对这个目标写的是「动态验证：不做」。所有结论停在 `[静态]` 和 `[源码已核]`。
没有领 `berth-vm`，没有启动访客机，宿主机上没有运行或操作 Context。

## 3. 编造检查

从 README 里带 `[静态]` 标签的 24 条结论中随机抽 5 条（`random.seed(20261210)`），不看自己的笔记，重新从二进制取证：

| 结论 | 重开的证据 | 结果 |
|---|---|---|
| Q1 第 8 条：进度通知只打日志 | `0x100306ebc` 处取字符串 `Progress notifications are not yet supported` | 无误 |
| Q1 第 10 条：不带 `progressToken`，协议版本 `2025-03-26` | 字段表里 `CallToolRequest.Params` 只有 `name`、`arguments`；字符串 `0x100ab37e0` 的唯一引用在 `0x100352ea0` | 无误 |
| Q1 第 16 条：9 种通知，服务器请求认哪几种 | `0x1003ba820` 引用 9 个通知方法名；`0x100307b58` 里有 `sampling/createMessage`、`roots/list` 和 `PingRequest` | 地址和内容无误，但初稿写「只认两种」，漏了 `ping`，已更正 |
| Q2 第 2 条：图片不缩放、不落盘 | `ToolState` 字段表；`nm -u` 里有 `CGImageSourceCreateImageAtIndex` 等 6 个 ImageIO 符号 | 结论成立，但初稿写「没有 ImageIO 调用」说宽了：二进制导入了 ImageIO，三个调用点都不在图片显示的代码段里。已改写 |
| Q3 第 1 条：`JSONRPCErrorView` 的文案 | `0x1002e39ec`、`0x1002e3f94`、`0x1002e42f0`、`0x1002e54fc` 的立即数，`0x1002e5ad4` 的字符串 | 无误 |

5 条里没有编造的地址或内容；2 条的表述比证据宽，属于「没找到就写成没有」的毛病。

## 4. 工作量分布

| 阶段 | 宿主机时钟 | 说明 |
|---|---|---|
| 搭工具、读元数据、写预测 | 01:53–02:02 | 反汇编全量导出 4 秒；类型字段表一次解析出 2,066 个类型 |
| 补静态未知项、克隆源码、逐条对照 | 02:02–02:06 | |
| 本仓库实测旧协议、写证据和三份文档、编造检查 | 02:06–02:15 | |

## 5. REA 在这类二进制上好不好用

目标是去了符号的 Swift / SwiftUI 二进制，没有 Ghidra。

- **能用的**：`inspect-native-dispatch-metadata` 一秒内给出 347 个 ObjC 类和 616 个 ivar，其中包括以 ObjC 类形式存在的 Swift actor（`Client`、`StdioTransport`、`StreamableHTTPTransport`）及其属性名；
  `inspect-macho-function-starts`、`inspect-binary-hardening` 不需要分析引擎。
- **不够用的**：同一条命令的 Swift 部分全是 0（`swift_decls`、`swift_conformances`、`swift_symbols`），因为它依赖符号表；而这个样本的 Swift 信息都在反射元数据里。
  `inspect-macho-function-starts` 每页最多 4,096 条，55,032 个函数要翻 14 页，不如自己解析 `LC_FUNCTION_STARTS`。
  `search` 实测报 `provider_unavailable`，要 Ghidra、Hopper、IDA 之一；`decompile`、`function`、`trace` 的帮助文本写的是同样的依赖，没有试。
- **实际靠的是**：自写脚本。解析 `__swift5_fieldmd` 得到类型和字段（回答了一半的题）、`adrp`+`add` 交叉引用索引（含 Swift 字符串的 `-0x20` 偏置）、
  还原 `mov`/`movk` 拼出来的 Swift 小字符串立即数（15 字节以内的字符串不进 `__cstring`，`strings` 看不到，键名 `id`、`text`、`image`、`roots/list` 都是这么找到的）。
- **给下次的建议**：没有 Ghidra 时，Swift 目标先跑反射元数据解析，再用字符串引用定位函数；REA 如果能加一个不依赖分析引擎的 Swift 反射元数据读取和小字符串立即数搜索，这类任务基本不用自己写脚本。

## 6. 没弄清的题和原因

| 项 | 原因 |
|---|---|
| 大图在气泡里实际是裁掉还是撑开 | 要运行才能看到，任务书规定不做动态验证 |
| MarkdownUI 把单个换行当空格 | 这是第三方库的默认行为，没有在这个版本上运行验证，也没有去读库的源码 |
| 1.0.10 之后有没有改这些行为 | 只查了主线的 `Schema.swift` 里仍然没有 `resource_link` 等四个关键字，没有逐项核对 |
| ImageIO 的三个调用点具体做什么 | 落在反馈功能的代码里，属跳过的范围 |

## 7. 披露

1. **任务书的前提有一处不成立。** 目标卡写的 B 首选是「图片以资源链接加缩略图返回」，这在 0.6.0 里已经实现。逆向发现的是反方向的问题
   （资源链接发给了不认识它的旧协议客户端），B 阶段因此改做差距清单的第 1、2 条。
2. **源码仓库的账号名和任务书写的不一样。** 任务书写 `indragie`，这个账号下没有公开仓库；实际仓库是 `indragiek/Context`。
   为了找到它，在预测提交之后做了一次网页搜索；另有一次搜索用来核实 `resource_link` 是 2025-06-18 版规范加的。两次搜索都没有带本项目的信息。
3. **读过跳过范围内的文件名。** 编造检查时用 `grep -l` 在源码里找 ImageIO 的使用位置，命中了反馈功能的两个文件名；没有打开这两个文件。
4. **在仓库里建过一个临时测试文件。** `tests/contract/test_tmp_probe_old_protocol.py` 用来实测四个握手版本的返回内容，跑完就删了，从未提交；输出抄在 `evidence/e13-nanobanana-old-protocol-probe.txt`。
5. **REA 的安装。** 用 mise 里已有的 Node 24.22.3，把 `rea-agents@7.1.0` 装进 `/Volumes/SSD/scratch/T-P11-016/rea/`；没有全局安装，没有跑 `rea setup`，没有用 MCP，没有写任何全局配置。
6. **租约。** 没有领 `build-heavy`、`berth-vm`、`screen-ui`。`build-light` 领过两次（建虚拟环境、B 阶段跑测试），都已归还。
   第 4 点那次旧协议实测（4 个用例，0.49 秒）跑的时候没有领号，是疏漏。
