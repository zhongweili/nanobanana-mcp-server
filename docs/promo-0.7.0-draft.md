# Announcement draft for 0.7.0 (not published)

Draft texts in Chinese and English, for the maintainer to edit and post by hand. Post only after
0.7.0 is on PyPI and its live smoke test has passed.

## What the texts may claim

Everything listed is implemented in 0.7.0 and covered by offline tests. "Tried" means a request
of the same kind was sent once or twice to the live Gemini Developer API on 2026-12-12 from a
separate script, not through this server.

| Claim | Tried | Keep in mind |
|---|---|---|
| Transparent background | 1K, PNG with alpha | |
| Exact pixel size | 1200×800 | Sizes above about 1 megapixel not tried |
| Up to 14 input images | 14 references in one request | |
| Edit inside a mask | 1024×1024, inline images | The rest keeps its content, not its exact pixels |
| Upscale | 512→1024, 1024→2048, 2048→8192 | The result can be smaller than asked; 4K not tried |
| Layered SVG with editable text | From a prompt, 1K | Opening it loads fonts from Google Fonts; 2K and converting an image not tried |
| Split a picture into layers | 1K, a background and 3 subjects | Number, position and scale of the layers are not guaranteed |
| Google Image Search | One request | Sources and search suggestions must be shown with the image |
| Spend guard | Offline tests only | Its amounts are estimates, not Google's bill |

Do not write: "verified" or "production-tested" about the server's new tools before the smoke
test; "pixel-perfect" or "lossless" about masks and upscales; "rebuilds the original" about
layers; any comparison of quality or speed, because none was measured.

## 中文

### 短文

Nano Banana MCP Server 0.7.0 发布，完整支持 Nano Banana 3。

在 Claude Code、Cursor、Codex 等 MCP 客户端里，一句话就能让 agent：

- 出透明背景 PNG，或指定精确像素
- 一次参考最多 14 张图
- 用蒙版只改一块区域
- 把图放大，最高 8K
- 做一张文字还能改的分层 SVG 海报
- 把一张图拆成背景和透明图层

调用前先估价，贵的先问你，每日限额 agent 改不了。MIT 开源。

`uvx nanobanana-mcp-server@latest`
https://github.com/zhongweili/nanobanana-mcp-server

### 长文

**让 agent 用上完整的 Nano Banana 3**

Nano Banana 3 不只是出图更便宜（官方标价 1K 每张 0.0336 美元，另收少量输入和思考费用）。它还能输出透明背景、按蒙版改图、放大到 8K，把海报做成文字可编辑的 SVG。Nano Banana MCP Server 0.7.0 把这些能力都接进了 MCP，agent 可以直接调用。

几个用法：

1. **做贴纸和图标**：`background="transparent"`，拿到带透明通道的 PNG。
2. **只换一扇窗**：给一张黑白蒙版，白色的地方改，黑色的地方保持原来的内容。整张图会重新编码，所以黑色区域的像素值会有细微变化。
3. **海报要反复改字**：`layer_image(format="svg")` 返回分层 SVG，标题和正文是真正的文字，用矢量软件就能改。打开时会从 Google Fonts 加载字体。
4. **拆图做动效**：`layer_image(format="png")` 返回补全的背景和一张张透明前景，按从后到前排列。层数和位置由模型决定，叠回去不一定和原图完全重合。
5. **成图再放大**：先用 1K 试稿，选定后用 `upscale_image` 放大，最高 8K。实际尺寸可能小于请求的档位，结果里会写明。

花钱的事不交给运气：每次调用前先估价，超过 0.5 美元先问你，默认每天最多 10 美元，agent 传什么参数都改不了这个上限。请求发出后超时或取消，也按预估额计入，避免反复重试悄悄花钱。

默认模型仍是 Nano Banana 2，原有的工具和参数照旧。要用 Nano Banana 3，告诉 agent 用 `nb3` 即可。

安装（Claude Code）：

```bash
claude mcp add nanobanana -e GEMINI_API_KEY=你的密钥 -- uvx nanobanana-mcp-server@latest
```

项目地址：https://github.com/zhongweili/nanobanana-mcp-server

## English

### Short

Nano Banana MCP Server 0.7.0 is out, with the full Nano Banana 3 feature set.

From Claude Code, Cursor, Codex or any MCP client, your agent can now:

- make transparent PNGs, or images at an exact pixel size
- use up to 14 input images in one request
- edit only what a mask marks
- upscale, up to 8K
- draw a poster as a layered SVG with text you can still edit
- split a picture into a background and transparent layers

It estimates the cost first, asks you before expensive calls, and keeps a daily limit the agent cannot lift. MIT licensed.

`uvx nanobanana-mcp-server@latest`
https://github.com/zhongweili/nanobanana-mcp-server

### Long

**All of Nano Banana 3, from your agent**

Nano Banana 3 does more than generate images at a lower price ($0.0336 per 1K image on Google's price list, plus a little for input and thinking). It can return transparent backgrounds, edit inside a mask, upscale to 8K, and draw a poster as an SVG whose text stays text. Nano Banana MCP Server 0.7.0 makes all of that available over MCP.

What you can do with it:

1. **Stickers and icons.** `background="transparent"` gives you a PNG with an alpha channel.
2. **Replace one window.** Pass a black and white mask: white may change, black keeps its content. The whole image is encoded anew, so pixel values in the black area shift slightly.
3. **Posters whose text keeps changing.** `layer_image(format="svg")` returns a layered SVG with real text that you can edit in a vector editor. Opening it loads its fonts from Google Fonts.
4. **Parts for motion work.** `layer_image(format="png")` returns the background with the subjects removed and one transparent PNG per subject, back to front. The model decides how many there are and where they sit, so stacking them may not match the original exactly.
5. **Draft small, deliver large.** Try ideas at 1K, then enlarge the winner with `upscale_image`, up to 8K. The result can be smaller than you asked for, and it tells you its real size.

Spending is guarded. Every call is estimated first, anything above $0.50 asks you, and the default limit of $10 a day cannot be lifted by anything the agent sends. A request that times out or is cancelled after it went out counts at its estimate, so silent retries cannot run up a bill unnoticed.

Nano Banana 2 stays the default and the existing tools keep working as they did. Ask your agent for `nb3` to use Nano Banana 3.

Install in Claude Code:

```bash
claude mcp add nanobanana -e GEMINI_API_KEY=your-key -- uvx nanobanana-mcp-server@latest
```

https://github.com/zhongweili/nanobanana-mcp-server
