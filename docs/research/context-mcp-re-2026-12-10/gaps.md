# Context 1.0.9 逆向：对 nanobanana-mcp-server 的差距清单

依据见同目录 [README.md](README.md)（Q1–Q3 结论和证据位置）。Context 一侧的每条说法都带着 README 里的标签。
本仓库一侧的行号取自提交 `9ed6351`（`v0.6.0`）的工作树。

任务书给的 B 首选是「图片以资源链接加缩略图返回」。这一条 0.6 已经做了（`nanobanana_mcp_server/tools/image_common.py:358–364`）。
逆向发现的问题正好在它的反面：资源链接发给了不认识它的旧协议客户端。所以 B 阶段改做第 1 条和第 2 条，理由写在各条里。

建议一栏的三种取值：**采纳**、**改造后采纳**（取思路，按本仓库的约束重做）、**不采纳**（写明原因）。
「需创始人」指改定位、非目标、硬约束、默认行为或对外承诺的条目。本仓库没有 `specs/` 目录，代码注释引用的设计文档不在仓库里，
所以「落到哪」一栏写的是仓库内承载这条行为的文档。

## 总览

按价值排序。

| # | 条目 | 建议 | 工作量 | 需创始人 | 状态 |
|---|---|---|---|---|---|
| 1 | 旧协议客户端收到 `resource_link`，整个结果作废 | 采纳 | 小（半天） | 否 | **本任务 B 阶段已实现** |
| 2 | README 说进度通知能防超时，对不要进度的客户端不成立 | 采纳（文档） | 小（1 小时） | 否 | **本任务 B 阶段已实现** |
| 3 | 客户端超时后重试，同一张图生成并计费两次 | 改造后采纳 | 中到大 | **需创始人** | 未做 |
| 4 | `isError` 结果在这类客户端里和成功结果一样，错误正文是一行 JSON | 改造后采纳 | 小 | **需创始人** | 未做 |
| 5 | 多行文本摘要在 Markdown 渲染里并成一段 | 改造后采纳 | 小 | 否 | 未做 |
| 6 | 已生成的图不在 `resources/list` 里，资源页看不到 | 改造后采纳 | 中 | **需创始人** | 未做 |
| 7 | `structuredContent` 被旧客户端丢弃，文本块里没有同样的数据 | 不采纳 | — | 否 | 不立项 |
| 8 | `preview="full"` 的大图在不缩放的客户端里按原始像素铺开 | 不采纳 | — | 否 | 不立项 |

## 逐条说明

### 1. 旧协议客户端收到 `resource_link`，整个结果作废（采纳，已实现）

- **对方怎么做**：Context 握手时发 `2025-03-26`（README Q1 第 10 条）。它的内容块模型只有 `text`、`image`、`audio`、`resource`，
  遇到别的 `type` 抛解码错误，整个 `tools/call` 响应作废，界面显示 `Invalid Response`（Q1 第 1、2 条，Q3 第 2 条，`[静态]` `[源码已核]`）。
  `resource_link` 是 2025-06-18 版协议才加的块类型，2025-03-26 的客户端不认识它是合规的。
- **我们现在怎么做**：不看协商到的协议版本，`generate_image` 和 `edit_image` 每张图发一个 `resource_link`（`nanobanana_mcp_server/tools/image_common.py:359–363`），
  `list_images` 也一样（`nanobanana_mcp_server/tools/list_images.py:191–193`）。实测四个握手版本（`2024-11-05`、`2025-03-26`、`2025-06-18`、`2025-11-25`）收到的内容块完全相同，
  都含 `resource_link`（`evidence/e13-nanobanana-old-protocol-probe.txt`）。后果是：图已经生成、已经计费、已经入库，用户却只看到一个错误，很可能再点一次。
- **建议**：采纳。协商版本早于 `2025-06-18` 时不发 `resource_link`，把每张图的资源 URI 写进文本摘要的对应行；`2025-06-18` 及以后、无状态的 `2026-07-28`、后台任务的行为一点不变。
  `structuredContent` 是结果对象上多出来的顶层字段，旧客户端忽略它没有害处，不动。
- **工作量**：小。一个判断协议版本的函数，两处调用，文本行加 URI，加测试，改 README 和迁移文档里描述结果的那两句。不改工具的名字、参数、描述和注解，快照不变。
- **落到哪**：`README.md` 的「Structured results」一条（第 26 行）和 `docs/MIGRATION-0.6.md` 第 61 行；`CHANGELOG.md` 的 Unreleased。
- **是否需创始人**：否。这是协议一致性修复，只影响协商到旧版本的客户端，而它们现在拿到的是不合规的输出。

### 2. README 说进度通知能防超时，对不要进度的客户端不成立（采纳，已实现）

- **对方怎么做**：Context 发 `tools/call` 从不带 `progressToken`，收到进度通知也只打日志（Q1 第 8、10 条）；每个请求固定 120 秒超时，进度不延长它，
  超时后不发取消通知（Q1 第 11 条，`[静态]` `[源码已核]`）。
- **我们现在怎么做**：只有客户端给了 `progressToken` 才发进度（`nanobanana_mcp_server/progress.py:66` 经 `ctx.report_progress`），这一点没问题。
  但 `README.md:233` 写的是「Inline calls send a progress notification … which keeps clients from timing out」，没有说前提。
  而 `nb3` 档的上游超时是 300 秒（`nanobanana_mcp_server/models.toml:50`），`pro` 档 90 秒（`models.toml:60`），多图和重试叠加后会超过 120 秒。
  这类客户端超时的时候，服务器这边的调用会继续跑完，图照常入库。
- **建议**：采纳，只改文档。把那句话写准：进度只发给要了进度的客户端，有的客户端有固定超时且不理会进度；超时不等于失败，图在库里，用 `list_images` 找回来，不要直接重试。Skill 里给代理加同样的一条指引。
- **工作量**：小。`README.md` 一段，`skills/nanobanana-images/SKILL.md` 一条。
- **落到哪**：`README.md` 的「Long calls: MCP Tasks and progress」，Skill 的错误处理部分。
- **是否需创始人**：否。纠正一句不准确的说明，不改行为。

### 3. 客户端超时后重试，同一张图生成并计费两次（改造后采纳，需创始人）

- **对方怎么做**：超时后不发取消，界面显示 `Request 'tools/call' timed out`，用户能做的只有再点一次运行（Q1 第 11、14 条，Q3 第 6 条）。
- **我们现在怎么做**：`README.md:233` 自己写明了「Without Tasks a dropped connection means the client resends and the images are generated, and paid for, again」。
  MCP Tasks 能解决这个问题，但只对声明了任务扩展和 elicitation 的 2026-07-28 客户端开启（`README.md:229–231`），旧协议客户端一律同步执行。
- **建议**：改造后采纳。对同步调用做短时间窗口的幂等：同一调用方、参数完全相同、上一次还在跑或刚跑完，就把那一次的结果（或已入库的图）还回去，不再向 Gemini 发请求。
  要定的事：窗口多长、「同一调用方」在 STDIO 和 HTTP 下各是什么、用户确实想要第二张图时怎么表达。
- **工作量**：中到大。动引擎、存储和计费三处，测试面大。
- **落到哪**：设计文档的计费与长调用部分；`README.md` 的「Long calls」。
- **是否需创始人**：**需创始人**。改默认行为（相同参数的第二次调用不再生成新图）和计费语义。

### 4. `isError` 结果和成功结果长得一样，错误正文是一行 JSON（改造后采纳，需创始人）

- **对方怎么做**：除了取值和重新编码，界面不读 `isError`；错误结果的文本块和成功结果一样进普通气泡，按 Markdown 渲染（Q3 第 3 条，`[源码已核]`）。
- **我们现在怎么做**：错误结果只有一个文本块，内容是 `{"error": {"code", "message", "retryable", "details"}}` 的 JSON 串（`nanobanana_mcp_server/tools/image_common.py:145–150`），
  格式写在 `README.md:154` 里，是对外承诺。在不区分 `isError` 的客户端里，用户看到的是一行没有换行的 JSON，要自己从里面找 `message`。
- **建议**：改造后采纳。在 JSON 前面加一个文本块，写一句给人读的话（错误码加 message），原来的 JSON 块保留在后面。按「第一个文本块是 JSON」解析的调用方会受影响，所以要先定兼容策略。
- **工作量**：小（代码），但要过一遍 README、Skill 和所有断言错误正文的测试。
- **落到哪**：`README.md` 的 Errors 段，Skill 的错误表。
- **是否需创始人**：**需创始人**。改对外承诺的错误格式。

### 5. 多行文本摘要在 Markdown 渲染里并成一段（改造后采纳）

- **对方怎么做**：文本块用 MarkdownUI 渲染，没有设置软换行模式，单个换行按空格处理（Q1 第 17 条，`[源码已核]`，库的默认行为没有运行验证）。
- **我们现在怎么做**：摘要用 `\n` 把首行、每张图一行、导入说明和警告连起来（`nanobanana_mcp_server/tools/image_common.py:344–358`，`nanobanana_mcp_server/tools/list_images.py:180–190`）。
  在这类客户端里会显示成一整段。
- **建议**：改造后采纳。每张图一行改成 Markdown 列表项（行首加 `- `），警告行同样处理；纯文本里照样可读，Markdown 里成为列表。首行不动。
- **工作量**：小，但有十来处测试断言文本内容。
- **落到哪**：`README.md` 第 26 行只承诺了「a short text summary」，不用改；`CHANGELOG.md` 记一条。
- **是否需创始人**：否。没有做，是因为价值低于前两条，而第 1 条已经要动同一段文本，分开改更容易审。

### 6. 已生成的图不在 `resources/list` 里（改造后采纳，需创始人）

- **对方怎么做**：资源页列 `resources/list` 的结果，资源模板要手填变量才能读（`ResourcesFeature` 的状态里资源和模板是两个列表，`[静态]`）；
  读回来的二进制内容按 MIME 预览，`image/*` 能直接看图（Q1 第 7 条）。
- **我们现在怎么做**：图只以模板 `nanobanana://images/{image_id}` 暴露（`nanobanana_mcp_server/resources/image_handles.py:52–57`），不出现在 `resources/list`。
  在调试类客户端里想看一张已生成的原图，要先从工具结果里抄 `image_id` 再填进模板。
- **建议**：改造后采纳。加一个默认关闭的开关，把最近 N 张图列进 `resources/list`（带 `mimeType` 和 `size`）。
- **工作量**：中。要处理分页、远程 profile 下的调用方隔离、列表变更通知。
- **落到哪**：`README.md` 的资源一节。
- **是否需创始人**：**需创始人**。扩大默认可枚举的内容，远程 profile 下涉及隔离。

### 7. `structuredContent` 被旧客户端丢弃（不采纳）

- **对方怎么做**：结果模型只有 `content` 和 `isError`，`structuredContent` 在解码时丢掉，Raw 标签里也看不到（Q1 第 5、6 条）。
- **我们现在怎么做**：句柄、路径、费用、警告的完整数据在 `structuredContent` 里（`nanobanana_mcp_server/tools/image_common.py:366–377`），文本块只是摘要。
  2025-06-18 版规范建议返回结构化内容时在文本块里再放一份序列化的 JSON。
- **建议**：不采纳全量重复。文本块是给人和旧客户端看的，再塞一份 JSON 会让每次调用的上下文占用翻倍，也让第 5 条更糟。
  旧客户端真正缺的是资源 URI，第 1 条已经把它写进文本行；`image_id`、尺寸、路径、警告本来就在文本里。
- **是否需创始人**：否。

### 8. `preview="full"` 的大图按原始像素铺开（不采纳）

- **对方怎么做**：气泡里的图片不缩放，按原始尺寸显示；解码后的字节和重新编码的 base64 各留一份在内存，最近 25 个工具的结果都缓存着（Q1 第 4 条，Q2 第 2、3 条）。
- **我们现在怎么做**：默认是 512 像素的 JPEG 缩略图；`full` 要调用方明确指定，且有 8 MiB（本地）和 2 MiB（远程）的上限，超了退回缩略图
  （`nanobanana_mcp_server/tools/image_common.py:53、84–87、295–308`）。
- **建议**：不采纳改动。默认值已经是对这类客户端最合适的选择，参数说明也写了回退规则。
- **是否需创始人**：否。
