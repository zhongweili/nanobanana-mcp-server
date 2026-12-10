# Context 1.0.9 逆向：盲测预测（A0）

本文件只凭二进制写成，在读取 Context 的任何源码、文档和网上文章之前提交。写作时没有打开过
Context / ContextCore 的源码仓库、README、发布说明，也没有搜索过关于它实现方式的文章。

- 样本：`/Applications/Context.app`（1.0.9，`com.indragie.Context`）的拷贝，放在 `/Volumes/SSD/scratch/T-P11-016/`，原件没有动过。
  主二进制 arm64 切片的 SHA-256 前 16 位是 `2a63884f29d4e352`。
- 工具：`otool`、`llvm-objdump`、`strings`、`swift-demangle`，REA 7.1.0 的轻量命令（`inspect-native-dispatch-metadata`、
  `inspect-macho-function-starts`），以及自写的三个脚本（解析 `__swift5_fieldmd` 得到类型和字段、交叉引用索引、
  还原代码里的 Swift 小字符串立即数）。没有跑 Ghidra（根盘不足，重活领不到号）。
- 二进制去了符号，下面的函数只有地址，都是 arm64 切片的虚拟地址。类型名和字段名来自 Swift 反射元数据，是原名。
- 授权、更新、崩溃上报相关的代码（OAuth、Keychain、Sparkle、Sentry、反馈）没有分析：属授权逻辑，跳过。
- 没有做动态验证（任务书规定不做）。

标签含义：`[静态]` 有反汇编或元数据证据；`[推断]` 只有字符串、符号名或「没找到」之类的间接证据。

## 可核对预测一览

对照源码时逐条打分。

| 编号 | 题 | 预测 | 标签 |
|---|---|---|---|
| P1 | Q1 | 内容块模型 `ContextCore.Content` 只有四种：`text`、`image`、`audio`、`resource`，按 JSON 的 `type` 字段分派 | [静态] |
| P2 | Q1 | `type` 是其他值（包括 `resource_link`）时解码抛 `DecodingError.dataCorrupted`，说明文字是 `Unknown content type: <type>`；一个块失败，整个 `tools/call` 响应解码失败 | [静态] |
| P3 | Q1 | `image` 块的 `data` 在 JSON 解码时就由 `JSONDecoder` 的默认策略从 base64 变成 `Data`；`mimeType` 是必填字符串，缺了就解码失败 | [静态] |
| P4 | Q1 | 图片显示用 `NSImage(data:)` 再包成 SwiftUI `Image`，不看 `mimeType` 选解码器；`NSImage` 建不出来时显示 `photo` 图标占位（100 × 100） | [静态] |
| P5 | Q1 | `CallToolResponse.Result` 只有 `content` 和 `isError` 两个字段；`structuredContent`、`_meta` 被丢弃 | [静态] |
| P6 | Q1 | 工具页的 Raw 标签显示的是把解码后的模型重新编码出来的 JSON（`prettyPrinted`、`sortedKeys`、`withoutEscapingSlashes`），不是线上的原始字节，所以模型不认识的字段在 Raw 里也看不到 | [推断] |
| P7 | Q1 | 嵌入资源 `resource` 块分 `text` 和 `blob` 两种，按有没有 `text` / `blob` 键判断，都没有时报 `Missing text or blob data for resource` | [静态] |
| P8 | Q1 | 嵌入资源在消息气泡里是一个带 `doc.richtext` 图标和右箭头的条目，点开是弹出层；预览按 MIME 前缀分：`image/` 走 `NSImage`，`text/html` 走 WebKit，`audio/`、`video/` 写临时文件后用 `AVPlayer`，其余当文本或交给 QuickLook | [静态] |
| P9 | Q1 | `Resource` 模型只有 `uri`、`name`、`description`、`mimeType`，没有 `size`、`title`、`annotations`；`Tool` 模型只有 `name`、`description`、`inputSchema`、`annotations`，没有 `outputSchema`、`title`、`_meta` | [静态] |
| P10 | Q1 | 客户端发 `tools/call` 时参数只有 `name` 和 `arguments`，从不带 `_meta.progressToken` | [静态] |
| P11 | Q1 | 收到 `notifications/progress` 时只打一条日志 `Progress notifications are not yet supported`，然后丢弃；界面没有进度条、百分比或进度文字 | [静态] |
| P12 | Q1 | 进度通知的模型字段是 `id`、`progress`、`message`，没有 `progressToken` 和 `total`；按规范发来的进度通知（只有 `progressToken`）会解码失败 | [静态]（字段）/[推断]（失败） |
| P13 | Q1 | 工具调用进行中，界面只把运行按钮（`play.fill`）换成不定量的转圈 `ProgressView()` | [静态] |
| P14 | Q1 | 每个请求固定 120 秒超时（`Client.requestTimeout` 初值 120，`ContinuousClock` 睡够后抛 `ClientError.requestTimedOut`）；进度通知不会延长它 | [静态]（120 秒）/[推断]（不延长） |
| P15 | Q1 | `Client` 有取消实现：把等待中的请求以 `requestCancelled(id)` 结束、从表里删掉，再发 `notifications/cancelled`（带 `requestId`，`reason` 可选）；触发点是发送请求时挂的任务取消回调 | [静态] |
| P16 | Q1 | 工具页没有「取消」按钮；`ToolDetailView.swift` 里唯一的 `Task.cancel()` 是参数输入的 0.5 秒防抖。用户在界面上取消不了正在跑的工具调用 | [推断] |
| P17 | Q1 | 服务器发来 `notifications/cancelled` 时，客户端记日志 `Request %s cancelled with reason: %s` 并让对应的等待请求失败；没有 `requestId` 时只记错误 | [静态] |
| P18 | Q1 | 客户端认识 9 种通知方法（initialized、cancelled、progress、message、stderr、resources/list_changed、resources/updated、prompts/list_changed、tools/list_changed），其余的报 `unsupportedNotification` | [静态] |
| P19 | Q2 | stdio 读取用 `DispatchIO` 流：低水位 1 字节、高水位 16 MiB，按换行切消息；累计缓冲超过 128 MiB 还没凑成一条消息就报 `bufferLimitExceeded`。128 MiB 以下没有单条消息大小限制 | [静态] |
| P20 | Q2 | 图片不缩放、不生成缩略图、不落盘：解码后的 `Data` 整个留在内存的 `ToolState` 里，另有一份重新编码的 JSON；工具、资源、提示词各有一个容量 25 条的 LRU 缓存 | [静态]（25 条、`NSImage(data:)`）/[推断]（不缩放不落盘） |
| P21 | Q2 | 文本预览超过 5,000,000 个 UTF-8 字节时不显示，改成 `File Too Large` 占位和「用保存按钮」的提示；达到 1,000,000 字节时关掉语法高亮 | [静态] |
| P22 | Q2 | Raw 标签不截断长 base64 字符串 | [推断] |
| P23 | Q2 | 只有预览音视频、保存、分享、QuickLook 时才把内容写进临时目录（文件名 `resource` 加 `.txt` 或 `.bin` 之类的扩展名） | [推断] |
| P24 | Q3 | JSON-RPC 错误响应用 `JSONRPCErrorView` 显示：标题 `Request Failed`，正文是加粗的 `Error <code>` 和 message，`error.data` 列在 `Details:` 下面，条目多了收成 `... and N more` | [静态] |
| P25 | Q3 | 响应解码失败（例如遇到不认识的内容块）显示标题 `Invalid Response` | [静态] |
| P26 | Q3 | `isError: true` 的工具结果在 Preview 里和正常结果长得一样（工具响应视图和消息气泡的代码里没有红色或错误图标的调用），只有 Raw 里能看到 `isError` | [推断] |
| P27 | Q3 | `ClientError` 的文案：`Request … failed`、`Request … timed out`、`Request with ID '…' was cancelled`、`Client is not connected to server`、`Server doesn't support capability: …`、`Invalid response for request '…'` | [静态] |
| P28 | Q3 | 连接层面的错误进一个带时间戳的列表（`ConnectionError { id, error, timestamp }`），以横幅和详情面板显示，不弹模态框 | [推断] |

## 依据

### Q1 图片、资源、进度、取消

**内容块（P1–P4、P7）。** `__swift5_fieldmd` 里 `ContextCore.Content` 是多负载枚举，四个 case：
`text(String, annotations:)`、`image(data: Data, mimeType: String, annotations:)`、
`audio(data: Data, mimeType: String, annotations:)`、`resource(EmbeddedResource, annotations:)`；
它的 `CodingKeys` 是 `type`、`text`、`data`、`mimeType`、`annotations`、`resource`。解码函数在 `0x100370e8c`：
先 `decode(String, forKey: .type)`，再依次和立即数 `text`（`0x100370fcc`）、`image`（`0x1003710b8`）、
`audio`（`0x1003711d0`）、`resource`（`0x1003712d0`）比较；都不匹配时在 `0x1003713e0` 取字符串
`Unknown content type: `，拼上类型名，调 `DecodingError.dataCorruptedError(forKey:in:debugDescription:)`（`0x100371464`）后抛出。
`image` 分支用泛型的 `decode(_:forKey:)` 取 `Data`（`0x100371128`），再用 `decode(String…)` 取 `mimeType`（`0x10037116c`），不是 `decodeIfPresent`。
`JSONDecoder.dataDecodingStrategy` 的 setter 存根（`0x100a3c950`）只有三处调用，都在 `0x1004f7000` 之后的第三方库代码里，
Context 和 ContextCore 的地址段（`0x100000000`–`0x1003bb000`）里没有，所以用的是默认的 base64。

图片气泡在 `0x1001fbc04`（`MessageThreadView.swift`）：`objc_allocWithZone(NSImage)` → `initWithData:`（`0x1001fbcc0`）→
`SwiftUI.Image(nsImage:)`（`0x1001fbcf8`）；另一个分支是 `Image(systemName: "photo")` 加 `frame(width: 100, height: 100)`
（`0x1001fbdb0`–`0x1001fbe04`，立即数 `0x4059000000000000` 是 100.0）。预览面板里的 `ImagePreview`（`0x1000c8af0`）同样是 `initWithData:`，
失败文案 `Unable to load image`。

`EmbeddedResource` 是 `text(TextResourceContents)` / `blob(BlobResourceContents)`，解码函数 `0x100370b20` 引用
`Missing text or blob data for resource`。

**结果模型（P5、P6、P9）。** `CallToolResponse.Result` 的字段：`content: [Content]`、`isError: Bool?`，`CodingKeys` 也只有这两个。
`ToolDetailView.swift` 的 `0x1001053c0` 里先建 `JSONEncoder`，设 `prettyPrinted`、`sortedKeys`、`withoutEscapingSlashes`，
`encode` 之后再用 `JSONDecoder.decode` 解成别的类型并写进 `@State`（视图有 `_responseJSON: JSONValue?`）。
被编码的是不是响应模型本身没有逐条指令确认，所以 P6 标推断。
`Resource`、`Tool`、`ToolAnnotations` 的字段表见 `evidence/`（A1 阶段补）。

**嵌入资源预览（P8）。** `PreviewView.body` 在 `0x1000c5258`：`starts(with:)` 比较 `image/`（`0x1000c56e0`）、整串比较 `text/html`（`0x1000c58f4`）、
`starts(with:)` 比较 `video/` 和 `audio/`（`0x1000c5cd0`、`0x1000c5d0c`）。`MediaPreview` 有 `_player: AVPlayer?` 和 `_tempURL: URL?`，
`0x1000c9834` 往 `temporaryDirectory` 写文件。气泡里的资源条目在 `0x1001fcc9c`（`doc.richtext`、`chevron.right`），
`ThreadMessageBubble` 有 `_showingResourcePopover`。

**进度（P10–P14）。** `CallToolRequest.Params` 的字段：`name: String`、`arguments: [String: JSONValue]?`，没有 `_meta`。
`ProgressNotification.Params` 的字段：`id: JSONRPCRequestID`、`progress: Double?`、`message: String?`；
它的 `CodingKeys.stringValue`（`0x100359d7c`）返回的立即数是 `id`（`0x6469`）、`progress`、`message`，对应的 `init(stringValue:)` 在 `0x1003738d8`。
整个二进制里没有 `progressToken` 这个字符串，代码立即数里也没有。
`Client` 的通知处理函数 `0x100306888` 是一串 `swift_dynamicCast`，进度分支在 `0x100306ebc` 调 `os_log`，文案
`Progress notifications are not yet supported`，随后直接跳到函数尾（`0x100306f80`）。`Client` 的存储属性里没有进度相关的通道
（只有 `connectionState`、`errors`、`streamErrors`、`logs`、`requestChannels`、`resourceSubscriptions`）。
`ToolDetailView` 的状态只有 `_isLoading: Bool`，`ToolResponseView` 在 `0x10014f4ec` 调无参的 `ProgressView()`，旁边是 `play.fill`（`0x10014f440`）。

超时：`Client` 的初始化函数 `0x1002f6af8` 在 `0x1002f6b34` 把 `0x78`（120）写进偏移 `0x70`，就是第一个存储属性 `requestTimeout: Int`；
这个值是常量，不来自参数。超时任务在 `0x1003025d0`：把这个整数乘 `0x0de0b6b3a7640000`（10^18，即秒换成 `Duration` 的阿秒），
调 `ContinuousClock` 睡眠，醒来后在 `0x1003026fc` 构造 `ClientError`，case 标号 2（`requestTimedOut`）并抛出。
app 层会不会在建好 `Client` 之后改这个值，没有查。

**取消（P15–P18）。** `0x1002f9e4c`：按 id 查 `requestChannels`；查到就用 case 标号 3（`requestCancelled`）的 `ClientError` 让通道失败并删掉表项；
然后构造 `CancelledNotification`（`jsonrpc` 为立即数 `2.0`，方法名 `notifications/cancelled` 在 `0x1002f9fe4`，带 id 和一个可选字符串）交给 transport 发送。
它的入口 `0x1002f9e28` 有 5 个调用点（`0x100303638`、`0x1003038ec`、`0x100303b70`、`0x100303c18`、`0x100303cc0`），都在一组同构的小闭包里，
闭包失败时拼 `Failed to cancel request <id>`（`0x1003036b0`、`0x100303964`）。
`ToolDetailView.swift` 的地址段（`0x1000ffc00`–`0x100106200`）里 `Task.cancel()` 只出现一次（`0x100102d34`），
紧跟着新建任务，任务体 `0x100102fac` 先 `Task.sleep(nanoseconds: 0x1dcd6500)`（500 ms），是防抖。`ToolsFeature.Action` 里也没有取消相关的 case。
服务器发来的取消在 `0x1003072b8`：`Received cancelled notification without requestId`、`Request %s cancelled with reason: %s`、`No pending request`。
方法名到通知类型的表在 `0x1003ba820`，共 9 项。

### Q2 大图和 base64 的体积

**stdio（P19）。** `0x10039e1fc`：`DispatchIO(type: .stream, fileDescriptor:queue:cleanupHandler:)`，`dispatch_io_set_low_water(1)`（`0x10039e550`）、
`dispatch_io_set_high_water(0x1000000)`（`0x10039e55c`），队列名 `com.context.stdio.read`；`0x10039e5d0` 把 `0x8000000`（128 MiB）存进读取上下文。
`0x10039ecbc` 里在 `0x10039ee70` 比较缓冲区长度和这个上限，超过就在 `0x10039ee90` 分配 `StdioTransportError`；分隔符是 `0x0a`（`0x10039efa8`）。
对应文案 `Buffer size exceeded the maximum allowed limit (128MB)`。

**内存与缓存（P20、P22、P23）。** `ToolState` 的字段：`parameterValues`、`toolResponse: CallToolResponse.Result?`、`hasLoadedOnce`、`responseJSON: JSONValue?`、`responseError`。
三处 `LRUCache` 初始化把 `0x19`（25）写进 `maxSize`（偏移 `0x70`）：`0x1001f6158`、`0x10023e298`、`0x1002a24ac`，
分别落在 `PromptCacheDependency.swift`、`ToolCacheDependency.swift`、`ResourceCacheDependency.swift` 的引用范围内。
图片路径上只看到 `NSImage initWithData:`，没有看到 ImageIO 缩略图调用；这一点没有穷尽核对，标推断。
`ResourceOperations.swift`（`0x10018e114`、`0x10018e6c0`）里有 `….txt`、`….bin` 的文件名立即数。

**文本预览阈值（P21）。** `TextPreview`（`0x1000c63f4`）：`0x1000c6514` 把 `0x4c4b41`（5,000,001）和字符串的 UTF-8 长度比较，小于才正常显示，
否则是 `File Too Large` 和 `This file is too large to preview. Use the Save button to view it in an external editor.`。
`HighPerformanceTextView`（`0x1000c7008`）：`0x1000c70f4` 和 `0xf423f`（999,999）比较，大于就跳过高亮任务。

### Q3 错误展示

`JSONRPCErrorView.swift`（`0x1002e3980`–`0x1002e6100`）里的立即数和字符串：`Request Failed`（`0x1002e39ec`）、`**Error `（`0x1002e3f94`）、
`Details:`（`0x1002e42f0`）、`... and `、` more`（`0x1002e54fc`）、`Invalid Response`（`0x1002e5ad4`）、图标 `exclamationmark.triangle`。
`ClientError` 的描述函数在 `0x1002f560c`，九个 case 的文案见 P27。
`ToolResponseView.swift`（`0x10014d800`–`0x10014fb80`）调到的 `SwiftUI.Color` 只有 `accentColor` 和一个 `NSColor`；
`MessageThreadView.swift`（`0x1001f6b00`–`0x1001fd600`）是 `blue`、`secondary`、`primary`、`white`。两处都没有 `red`，也没有错误图标的立即数，所以 P26 标推断。
`ToolResponseView` 的空状态文案：`Enter arguments and click the ▶ button to call the tool`、`No Response`、`Tool call completed but no response was returned`。

## 未知

- HTTP transport 的 `responseTimeout` 默认值，以及 app 层是否改 `Client.requestTimeout`。
- 图片气泡的最大显示尺寸，点图片之后的行为。
- Raw 标签的输入到底是不是重新编码的模型（P6）。
- 请求超时之后客户端会不会顺带发 `notifications/cancelled`。
- `annotations`（`audience`、`priority`）在界面上怎么显示。
- 进度通知解码失败时错误去了哪里（日志、错误横幅还是静默）。
