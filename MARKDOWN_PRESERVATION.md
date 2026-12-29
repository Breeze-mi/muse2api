# Markdown 输出与工具边界

问题来源：[muse2api #108](https://github.com/czg86389-hub/muse2api/issues/108)。该 Issue 描述 Muse 返回文本丢失 Markdown 格式；读取时暂无补充评论。

## 格式丢失的原因与修复

Muse 网页将 Markdown 渲染成 HTML。旧的 `_POLL_CHAT_JS` 读取 `innerText`，取到的是渲染后的纯文字，因此 `##`、列表标记、反引号围栏、表格分隔线和链接地址都会丢失。

现在读取当前回复中各个助手气泡的 `innerHTML`，由 `html_markdown.py` 转回 Markdown。转换器基于参考项目 www222fff/muse2api 的 MIT 实现，保留版权与许可声明，并补充了硬换行、删除线、任务列表、表格对齐、代码字符保留和流式稳定块处理。

| 网页结构          | API 返回                                                       |
| ----------------- | -------------------------------------------------------------- |
| h1–h6             | 对应数量的 `#` 标题                                            |
| ul / ol           | 无序、有序、嵌套列表；保留有序列表起始编号                     |
| pre / code        | 带语言的代码围栏、原有缩进；代码包含反引号时延长外层围栏       |
| table             | Markdown 表头、分隔线、单元格、列对齐；单元格换行保留为 `<br>` |
| blockquote        | `>` 引用及引用中的换行                                         |
| strong / em / del | 加粗、斜体、删除线                                             |
| a / img           | 链接与图片地址                                                 |
| br / hr           | 硬换行与分隔线                                                 |
| checkbox          | `[x]` / `[ ]` 任务状态                                         |

复制按钮、SVG、隐藏内容不会混入正文。普通文本中的渲染器 U+200B / U+FEFF 噪声被移除；有语义的 Unicode 连接符、组合 emoji 和代码内容保留。

真实官网代码块使用 `data-hatch-code-block="true"` 包裹工具栏与 `pre`，语言放在外层 `data-lang`。现在整块转换并读取外层语言，避免单独的“python”工具栏文本混入正文，同时保留代码行的换行与空格。

## 流式输出

网页生成中的最后一个格式块会被继续修改，例如 `**Hel**` 变成 `**Hello**`，或段落变成代码块。旧实现遇到非前缀更新会再次追加整个文本，造成重复。

现在先发送已经稳定的格式块，保留最后一个正在变化的块，待回复稳定结束后发送完整尾段。多个助手气泡按本轮回复聚合，不再丢掉前面的气泡。Chat Completions 的 `delta.content`、Responses 的 `output_text.delta` 和普通正文共同使用这条提取路径。

真实实测还发现官网格式化消息加载期间会放入隐藏的纯文本尺寸占位（`data-hatch-loading-state="chat_message"`），其中代码已经失去围栏。现在跳过整个消息占位，并将本轮消息加载与 `data-hatch-markdown-streaming="true"` 视为未完成，即使 Stop 按钮消失也继续等待真正正文。语法高亮期间暂时隐藏的真实代码行仍保留；全部等待仍受对话总超时限制。

这仍然是流式协议，但段落或代码块可能在完成后才发送，不承诺逐字到达。格式恢复以网页实际 HTML 为依据，不承诺与模型原始 Markdown 字节完全一致；字体、配色和表格样式由下游客户端渲染器决定。

## 工具调用

按上游作者已实测的能力边界，Muse 网页助手不支持自主 Agent 需要的结构化工具调用。有效的 `tools`、`tool_choice` 请求参数仍可传入，但不会注入到提示词，也不会影响普通问答。

此前的伪工具协议、工具定义提示词与 JSON 解析路径已移除。回答里的 JSON 原样作为正文返回，不会被改成 `tool_calls`。`MUSE2API_TOOL_PROTOCOL=1` 也不会重新启用该实验功能。

## 验证

- `tests/test_chat_markdown.py`：HTML 转换、代码缩进、围栏、表格、Unicode、稳定块与流式重渲染。
- `tests/test_chat_tools_ignored.py`：带 tools/required tool_choice 的同步与流式 Chat Completions、Responses，以及历史工具消息；JSON 始终作为正文。
- `tests/test_workbench_browser.py`：独立临时 Chrome 中执行真实 DOM 提取脚本，验证标题、列表和代码块；同时验证太阳/月亮按钮。

验证使用离线替身和本地页面，不使用真实 Muse 账号，不消耗生成额度。
