- 工具链：`otool`、`llvm-objdump`、`strings`、`swift-demangle`，REA `rea-agents@7.1.0` 的两条轻量命令（只用 CLI，装在 scratch 目录，没有跑 `rea setup`，没有用 MCP），加自写的 9 个 Python 脚本；没有跑 Ghidra（根盘不足，重活领不到号），没有做动态验证（任务书规定不做）。
- 总耗时：A 阶段约 22 分钟（宿主机时钟 2026-12-10 01:53 到 02:15，时间盒 3.5 小时）；其中盲测预测 9 分钟。
- 每题状态：Q1 完成（17 条，静态加源码核对）｜Q2 完成（7 条）｜Q3 完成（6 条）。

# Context 1.0.9 逆向：MCP 客户端怎样处理图片、资源链接、进度、取消和错误（T-P11-016）

Context 是一个 macOS 原生的 MCP 调试客户端（SwiftUI，开源，MIT）。这份文档回答任务书的 Q1–Q3，目的是弄清一个真实的第三方客户端拿到
nanobanana-mcp-server 的工具结果后会发生什么。配套文件：

| 文件 | 内容 |
|---|---|
| [predictions.md](predictions.md) | 盲测预测 28 条，提交 `31e00e3`，写在读任何源码之前 |
| [gaps.md](gaps.md) | 对 nanobanana-mcp-server 的 8 条差距，按价值排序 |
| [scorecard.md](scorecard.md) | 预测对照源码的一致率、编造检查、REA 可用性、没弄清的题 |
| [evidence/](evidence/README.md) | 13 份证据：9 段反汇编节选、类型字段表、常量表、REA 摘要、本仓库的旧协议实测 |

## 样本和范围

- 样本是 `/Applications/Context.app`（1.0.9，`com.indragie.Context`，2025-07-11 构建）的拷贝，放在 `/Volumes/SSD/scratch/T-P11-016/`，原件没有动过。
  主二进制 arm64 切片的 SHA-256 前 16 位是 `2a63884f29d4e352`。
- 二进制去了符号，函数只有地址（arm64 切片的虚拟地址）。类型名、字段名、枚举 case 名来自 Swift 反射元数据，是原名。
- 授权、更新、崩溃上报相关的代码（OAuth、Keychain、Sparkle、Sentry、反馈）没有分析：属授权逻辑，跳过。
- 没有读 app 的用户数据目录，没有抓网络流量，没有在宿主机上运行或操作 app。
- 源码对照用的是 `github.com/indragiek/Context` 的标签 `v1.0.9`（提交 `3bede38`），克隆在 scratch 目录，在预测提交之后才读；
  没有任何一行源码进入本仓库，下面引用源码时只写文件名和行号。

## 标签

| 标签 | 含义 |
|---|---|
| `[静态]` | 有反汇编或反射元数据证据，后面跟证据位置 |
| `[推断]` | 只有字符串、符号名之类的间接证据 |
| `[源码已核]` | 预测提交之后对照 `v1.0.9` 源码核实，后面跟源码位置 |
| `[被推翻]` | 预测里写过、后来被否定的说法 |

本轮没有 `[动态已验]`，也没有 `[被推翻]`。

## Q1 图片、资源链接、进度、取消

**结论：Context 说的是 2025-03-26 版协议。工具结果里它只认 `text`、`image`、`audio`、`resource` 四种内容块，遇到 `resource_link` 整个响应作废；
它不要进度、不显示进度，请求固定 120 秒超时；它有取消的实现，但工具页没有触发取消的入口。**

### 内容块和图片

1. `[静态]` `[源码已核]` 内容块模型 `ContextCore.Content` 是四个 case 的枚举：`text`、`image(data:mimeType:)`、`audio(data:mimeType:)`、`resource(EmbeddedResource)`，
   按 JSON 的 `type` 字段分派。证据 `evidence/e10-type-fields.txt`、`evidence/e01-content-decoder.txt`（解码函数 `0x100370e8c`）；源码 `Schema.swift:110–152`。
2. `[静态]` `[源码已核]` `type` 是别的值时抛 `DecodingError.dataCorrupted`，说明文字 `Unknown content type: <type>`（`0x1003713e0`、`0x100371464`）。
   数组里一个块失败，整个 `tools/call` 响应解码失败，等待中的请求以 `ClientError.requestInvalidResponse` 结束（源码 `Client.swift:655–664`），
   界面显示 `Invalid Response`（见 Q3 第 2 条）。`resource_link` 就落在这条路径上：这个块类型是 2025-06-18 版协议才加的。
3. `[静态]` `[源码已核]` `image` 块的 `data` 在 JSON 解码时由 `JSONDecoder` 的默认策略从 base64 变成 `Data`（`0x100371128`；
   `dataDecodingStrategy` 的 setter 在 Context 和 ContextCore 的代码段里没有调用点，`evidence/e11-constants-and-tables.txt`）；`mimeType` 用 `decode` 而不是 `decodeIfPresent`（`0x10037116c`），缺了就解码失败。
   源码 `Schema.swift:134–137`。
4. `[静态]` `[源码已核]` 图片气泡用 `NSImage(data:)` 再包成 SwiftUI `Image`，不看 `mimeType`；建不出 `NSImage` 时显示 `photo` 图标占位，100 × 100。
   证据 `evidence/e08-image-bubble.txt`（`0x1001fbc04`）；源码 `MessageThreadView.swift:151–161`。
   `[源码已核]` 补充两点预测里标成未知的：气泡里的图片只调了 `scaledToFit()`，没有 `resizable()`，所以按图片原始尺寸显示，没有上限；
   点图片会弹出一个最小 600 × 400 的面板，图片被包成 `uri` 为 `image://message` 的二进制资源交给预览视图，在那里才缩放到适合窗口（`MessageThreadView.swift:66–74、175–184`，`PreviewView.swift:244–245`）。
5. `[静态]` `[源码已核]` `CallToolResponse.Result` 只有 `content` 和 `isError` 两个字段，`structuredContent` 和 `_meta` 在解码时被丢掉。
   `Tool` 只有 `name`、`description`、`inputSchema`、`annotations`，没有 `title`、`outputSchema`；`Resource` 只有 `uri`、`name`、`description`、`mimeType`。
   证据 `evidence/e10-type-fields.txt`；源码 `Schema.swift:1026–1038、977–989、458–468`。
6. `[静态]` `[源码已核]` 工具页的 Raw 标签不是线上的原始 JSON：`0x1001053c0` 用 `JSONEncoder`（`prettyPrinted`、`sortedKeys`、`withoutEscapingSlashes`）把
   `CallToolResponse.Result` 重新编码，再解成 `JSONValue` 显示（`evidence/e09-raw-tab-and-debounce.txt`；预测里标推断，后来用类型元数据确认了被编码的类型）。
   所以模型不认识的字段在 Raw 里也看不到；`isError` 缺省时会显示成 `false`（源码 `Client.swift:429`、`ToolDetailView.swift:306–317`，那里有一条 TODO 说明原因是拿不到原始响应）。
7. `[静态]` `[源码已核]` 嵌入资源（`type: "resource"`）分 `text` 和 `blob`，按有没有 `text` / `blob` 键判断，都没有时报 `Missing text or blob data for resource`（`0x100370b20`；`Schema.swift:80–88`）。
   气泡里是一个带 `doc.richtext` 图标的条目，点开弹出预览。预览按 MIME 分：二进制资源以 `image/` 开头用 `NSImage`，以 `video/`、`audio/` 开头写临时文件后用 `AVPlayer`，其余交给 QuickLook；
   文本资源是 `text/html` 用 WebKit，其余当文本（`PreviewView.body` 在 `0x1000c5258`；`PreviewView.swift:15–34`）。
   本仓库的 `nanobanana://images/{image_id}` 资源读回来是带 `image/*` MIME 的二进制内容，在它的资源模板页里能正常预览。

### 进度和超时

8. `[静态]` `[源码已核]` 收到 `notifications/progress` 只打一条日志 `Progress notifications are not yet supported`，然后丢弃；`Client` 没有任何进度相关的状态或通道。
   证据 `evidence/e03-progress-handler.txt`（`0x100306ebc`）；源码 `Client.swift:691`。
9. `[静态]` `[源码已核]` 它的进度通知模型字段是 `id`、`progress`、`message`，和规范的 `progressToken`、`progress`、`total` 不一样（`evidence/e02-progress-keys.txt`；`Schema.swift:368–380`）。
   `[源码已核]` 按规范发来的进度通知因为缺 `id` 解码失败，而通知的解码失败被静默丢弃，不进错误列表（`Client.swift:655–656` 的 `guard let request`）。
10. `[静态]` `[源码已核]` `tools/call` 的参数只有 `name` 和 `arguments`，从不带 `_meta.progressToken`（`evidence/e10-type-fields.txt`；`Schema.swift:1013–1022`）。
    握手时发的协议版本是 `2025-03-26`（字符串在 `0x100ab37e0`，唯一引用在 `0x100352ea0`；`ProtocolVersion.swift:4`）。
11. `[静态]` `[源码已核]` 每个请求固定 120 秒超时：`Client.init` 把 120 写进 `requestTimeout`（`0x1002f6b34`），超时任务睡够这么多秒后抛 `ClientError.requestTimedOut`（`0x1003025d0`、`0x1003026fc`）。
    证据 `evidence/e04-request-timeout.txt`；源码 `Client.swift:94、500–517`。
    `[源码已核]` 补充三点预测里标成未知的：app 层没有改这个值（整个 app 目录里没有 `requestTimeout`）；进度通知不会延长它；
    超时之后客户端**不会**发 `notifications/cancelled`，服务器那边的调用继续跑到结束（取消回调只在外层任务被取消时触发，`Client.swift:503–529`）。
12. `[静态]` 工具调用进行中，界面只把运行按钮（`play.fill`）换成不定量的转圈 `ProgressView()`（`0x10014f440`、`0x10014f4ec`；源码 `ToolResponseView.swift:56–62`）。

### 取消

13. `[静态]` `[源码已核]` `Client` 有取消实现（`0x1002f9e4c`）：先让等待中的请求以 `requestCancelled(id)` 失败并从表里删掉，再发 `notifications/cancelled`，带 `requestId`，`reason` 可选。
    它挂在发送请求时的任务取消回调上，有 5 个调用点。证据 `evidence/e05-cancel-request.txt`；源码 `Client.swift:485–490、522–530`。
14. `[静态]` `[源码已核]` 工具页没有取消入口。`ToolDetailView.swift` 的代码段里唯一的 `Task.cancel()`（`0x100102d34`）是参数输入的 500 毫秒防抖（`evidence/e09-raw-tab-and-debounce.txt`）；
    发起调用的任务没有被保存下来（源码 `ToolDetailView.swift:302` 的 `Task { @MainActor in … }`），所以用户取消不了，也不会因此发出取消通知。
15. `[静态]` `[源码已核]` 服务器发来 `notifications/cancelled` 时，客户端让对应的等待请求失败并记日志 `Request %s cancelled with reason: %s`；没有 `requestId` 只记一条警告（`0x1003072b8`；`Client.swift:719–732`）。
16. `[静态]` `[源码已核]` 它认识 9 种通知方法（表在 `0x1003ba820`，`evidence/e11-constants-and-tables.txt`；`Transport.swift:227–235`）：
    `initialized`、`cancelled`、`progress`、`message`、`stderr`、`resources/list_changed`、`resources/updated`、`prompts/list_changed`、`tools/list_changed`。
    服务器主动发来的请求认三种：`sampling/createMessage`、`roots/list`、`ping`（`0x100307b58`；`Client.swift:777–784`），其余记 `Received unsupported server request`；
    它声明的能力只有 `roots` 和 `sampling`，没有 `elicitation`。初稿这里漏了 `ping`，编造检查时发现并更正（见评分表第 3 节）。

### 文本块

17. `[源码已核]`（预测里没有这一条）文本块用 MarkdownUI 的 `Markdown(text)` 渲染，没有设置软换行模式（`MessageThreadView.swift:128–131`，整个 app 目录里没有 `softBreak`）。
    MarkdownUI 默认把单个换行当空格，所以用 `\n` 分行的纯文本摘要在这里会并成一段。库的这个默认行为没有在本轮运行验证。

## Q2 大图和 base64 的体积

**结论：没有针对大图的处理。整条消息读进内存，base64 解码成 `Data` 留在内存里，Raw 标签再编码一份；唯一的硬上限是 stdio 的 128 MiB 缓冲。**

1. `[静态]` `[源码已核]` stdio 用 `DispatchIO` 流读取：低水位 1 字节、高水位 16 MiB，按换行切消息；累计缓冲超过 128 MiB 还没凑成一条消息就报
   `Buffer size exceeded the maximum allowed limit (128MB)`。128 MiB 以下没有单条消息的大小限制。证据 `evidence/e06-stdio-buffer.txt`；源码 `StdioTransport.swift:474–502`。
2. `[静态]` `[源码已核]` 图片不缩放、不生成缩略图、不落盘：解码后的 `Data` 留在 `ToolState.toolResponse` 里，`responseJSON` 里还有一份重新编码后的 base64 文本。
   图片路径上只有 `NSImage initWithData:`。二进制导入了 ImageIO，但 app 代码里的调用点只有三处（`0x1001ef75c`、`0x1001f24e0`、`0x10008b89c`），
   都不在消息气泡和预览视图的地址段里，也没有导入 `CGImageSourceCreateThumbnailAtIndex`；源码里这些调用都在反馈功能的文件里（属跳过的范围，没有分析）。
3. `[静态]` `[源码已核]` 工具、资源、提示词各有一个容量 25 条的 LRU 缓存，存的是整个状态（含响应）；
   三处初始化把 25 写进 `maxSize`（`0x1001f6158`、`0x10023e298`、`0x1002a24ac`，`evidence/e11-constants-and-tables.txt`；`ToolCacheDependency.swift:47`、`LRUCache.swift:10`）。
   也就是说最近 25 个工具各自的最后一次结果连同图片字节一直占着内存。
4. `[源码已核]` Raw 标签不截断长字符串；内容超过 10,000 个字符时先显示纯文本，语法高亮推迟到下一轮（`JSONContentView.swift:70`）。预测只说了不截断，10,000 这个阈值是对照时才看到的。
5. `[静态]` `[源码已核]` 文本预览有两个阈值：超过 5,000,000 个 UTF-8 字节不显示，改成 `File Too Large` 占位；达到 1,000,000 字节关掉语法高亮。
   证据 `evidence/e07-text-thresholds.txt`（`0x1000c6514`、`0x1000c70f4`）；源码 `PreviewView.swift:54、162`。图片预览没有类似的上限。
6. `[静态]` `[源码已核]` 只有预览音视频、保存、分享、QuickLook 时才往临时目录写文件；文件名取自资源 URI，取不到时用 `resource.txt` 或 `resource.bin`
   （`0x10018e114`、`0x10018e6c0`、`0x1000c9834`；`ResourceOperations.swift:72–108`）。
7. `[源码已核]` HTTP transport 的 `responseTimeout` 默认 30 秒，只用在 `initialize` 这一步（`StreamableHTTPTransport.swift:83、311–315`）；之后的请求仍然是 Q1 第 11 条的 120 秒。静态阶段这一项是未知。

对本仓库的含义：默认的 `preview="thumbnail"`（512 像素 JPEG）在这个客户端里显示正常、体积小；`preview="full"` 的大图会按原始像素铺开，并在内存里多存几份。

## Q3 错误展示

**结论：协议层的错误有专门的视图；`isError: true` 的工具结果没有任何区别对待，和成功结果长得一样。**

1. `[静态]` `[源码已核]` JSON-RPC 错误响应用 `JSONRPCErrorView` 显示：标题 `Request Failed`，正文是加粗的 `Error <code>:` 和 message，`error.data` 列在 `Details:` 下面，
   超过 5 行收成 `... and N more`（立即数和字符串在 `0x1002e3980`–`0x1002e6100`，`evidence/e11-constants-and-tables.txt`；`JSONRPCErrorView.swift:20–62`）。
2. `[静态]` `[源码已核]` 响应解码失败显示标题 `Invalid Response`，下面是解码错误的描述和原始响应数据（`0x1002e5ad4`；`JSONRPCErrorView.swift:81–92`）。
   服务器返回 `resource_link` 时用户看到的就是这个视图。
3. `[源码已核]`（预测标推断）`isError: true` 的结果在 Preview 里和正常结果一样渲染：工具响应视图和消息气泡的代码里没有红色、没有错误图标（静态阶段统计过两处调用到的 `SwiftUI.Color`），
   app 目录里除了取值和重新编码之外没有任何地方读 `isError`。只有 Raw 标签能看到 `"isError": true`。
   本仓库的错误结果是一段 JSON 文本，在这里会被当成 Markdown 显示在一个普通气泡里。
4. `[静态]` `[源码已核]` `ClientError` 的文案（`0x1002f560c`；`Client.swift:59–80`）：`Request '<method>' failed: …`、`Request '<method>' timed out`、
   `Request with ID '<id>' was cancelled`、`Invalid response for request '<method>': …`、`Client is not connected to server`、`Server doesn't support capability: …`。
5. `[推断]` `[源码已核]` 连接层面的错误进一个带时间戳的列表（`ConnectionError { id, error, timestamp }`），在服务器页顶部显示横幅，可以展开详情；不弹模态框（`ServerView.swift:14、162`）。
6. `[源码已核]` 其余错误（包括超时）走通用视图：标题 `Error`，正文是 `localizedDescription`（`JSONRPCErrorView.swift:117–121`）。

## 未知

- 图片气泡按原始尺寸显示时，一张 4K 图在窗口里实际是被裁掉还是撑开滚动区，没有运行验证。
- MarkdownUI 的软换行默认行为（Q1 第 17 条）来自对该库的了解，没有在这个版本上运行验证。
- 1.0.10 及之后的版本有没有改上面这些行为，没有逐项核对；只确认过仓库当前主线的 `Schema.swift` 里仍然没有 `resource_link`、`structuredContent`、`progressToken`、`outputSchema`。
