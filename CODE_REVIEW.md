# 全仓库代码审查（2026-12-28）

最终收尾审查见 [FINAL_REVIEW.md](FINAL_REVIEW.md)：当前完整离线回归为 **64/64 通过**，新增 Git 认证、路径边界与旧提示词保留的验证。以下保留此前各轮审查记录。

补充：后续图片滚轮缩放和完整提示词改进见 [MEDIA_PREVIEW.md](MEDIA_PREVIEW.md)。加入媒体提示词回归后，完整离线测试入口为 **63/63 通过**，日志在 `downloads/review/preview-prompts-full/`；最后的移动布局/复制细节另以浏览器测试复查。原有 62 个入口的审查记录保留如下。

## 结论

本轮发现并修复了明确的协议和资源清理问题。完整离线回归的 **62 个测试入口全部通过**（59 个 Python 脚本、3 个 JavaScript 脚本），后续 Responses 协议修正也通过 4 个相关测试入口。当前审查范围内未发现仍需阻止本阶段收尾的代码问题。

**agy 交叉审查未完成**：本机已找到 agy CLI，检查了其帮助和可用模型，先后使用默认配置及 `gemini-pro-orchestrator` 发起只读审查，两次均返回上游 503，错误码 `gpt_cache_tpm_unavailable`，提示没有满足容量/等级条件的渠道。没有获得可用于核对的独立模型结论。不能把已发起调用记为交叉审查通过。

本轮没有运行真实 Muse 账号的端到端生成验收，没有消耗图片或视频额度，没有重启生产服务、操作个人浏览器资料、迁移账号存储、推送或发布代码。

## 审查范围与方式

- 后端：`app.py` 的 OpenAI/Anthropic 接口、请求校验、任务与账号调度、鉴权、保活、媒体读取与删除、更新/部署行为；`engine.py` 的浏览器隔离、上传、发送、视频等待/取回、Markdown、续旁聊及清理。
- 支撑模块：`store.py`、`cdp.py`、`proxy.py`、`generation_timing.py`、`thumbnails.py`、`html_markdown.py`、`config.py`。
- 前端：`web/` 的工作台、账号池、媒体库、任务、设置、主题、翻译及构建后的 `admin.html`；`extension/` 的 Cookie 存储区隔离与导入。
- 工具与部署：`tools/`、Docker/Compose、systemd/Nginx 配置、Windows 启动脚本；测试脚本和文档。
- 源码检查、独立临时 Chrome 的真实 DOM 交互、实际 ASGI 应用的离线请求、并发/断开连接/失败场景、Tavily 检索及官方文档/SDK 行为核对。生成能力通过模拟上游验证，没有访问用户账号数据。

## 本轮修复

| 优先级 | 问题及触发条件 | 修复与验证 |
| --- | --- | --- |
| P1 | 清理参考附件时在整个 Muse 网页匹配“删除/移除”按钮，可能误点历史旁聊或历史附件 | 限定当前输入区，排除历史消息；真实 Chrome 验证侧栏旁聊与历史素材不受影响 |
| P1 | 流式客户端断开后，后台线程可能永久堵在满的输出队列中，持续占用账号和并发槽位 | 队列写入使用短超时并检查停止事件；模拟满队列断开，验证账号和槽位释放 |
| P2 | 图片编辑 multipart 的 timeout 经请求模型归一化后，实际执行仍读取原始字符串；上传 FormData 没有统一关闭 | 使用模型中的整数 timeout，成功与失败路径均关闭表单；实际 ASGI 上传验证合法/非法超时、错误 MIME 和文件句柄关闭 |
| P2 | 生成页面清理异常可能覆盖已成功的媒体结果或原始生成错误 | 清理异常独立记录，保证代理清理；分别验证成功结果与原始失败不被覆盖 |
| P2 | CDP 单次命令的短超时没有约束底层 socket 读取；连接关闭后还可能循环重试 | 将剩余时限应用到 socket 并恢复原超时，断开立即报错；验证短时限和单次断开处理 |
| P2 | Windows 停止自有 Chrome 时直接终止父进程，可能留下仍持有日志句柄的子进程 | 自有浏览器先接收 Browser.close 并等待，再走终止兜底；浏览器回归和进程回收测试通过。复用外部浏览器不发送 Browser.close |
| P2 | Responses 创建事件提前带输出项；流式失败的最终响应丢掉已发送的部分文本 | created/in_progress 使用空 output，再通过 output_item.added 添加；失败响应保留部分内容且标记 incomplete；验证事件序号、顺序、初始状态和失败文本 |
| P2 | 媒体文件名带单引号时，内联 JavaScript 属性会损坏，无法正常勾选/删除 | 使用事件委托，从卡片 dataset 读取文件名；浏览器验证单双引号文件名的预览、勾选与删除确认 |
| P2 | 扩展导入日志使用 innerHTML，账号标签或服务端错误包含 HTML 字符时会被当作页面内容 | 改为 textContent，保留日志颜色和换行；扩展测试验证 HTML 字符按文字显示 |

同时修复旧测试的 Windows 浏览器查找、进程清理、动态模块注册和过时的扩展升级断言；补齐 FormData 测试替身。选择器诊断脚本改用跨平台路径和当前输入区的文件选择器，并补齐复用方法所需的常量。

## 核心能力保持

多图/视频/音频素材上传、视频编辑与续拍、继续上次生成所在旁聊、原账号绑定、视频慢生成等待与附件校验、自然语言生图，以及 `n` / `mask` 的兼容接收均保持现有行为。没有引入伪工具调用、强制蒙版控制或多张成品承诺。

## 验证记录与复查命令

完整运行：`python tools/run_tests.py`，结果为 **62/62**；日志位于 `downloads/review/tests/`。Responses 最后修正后复查 `test_openai_contract.py`、`test_chat_tools_ignored.py`、`test_chat_vision.py`、`test_estimated_usage.py`，结果为 **4/4**，日志位于 `downloads/review/protocol-tests/`。

全部 75 个 Python 源文件通过语法解析；10 个 JavaScript 源文件通过 `node --check`。`python tools/build_admin.py --check` 与 `git diff --check` 通过。

```bash
python tools/build_admin.py --check
python tools/run_tests.py
python tools/run_tests.py test_review_regressions.py test_composer_send_browser.py test_workbench_browser.py
```

测试需要 Node.js、Chromium、FFmpeg。可通过 `MUSE2API_TEST_CHROMIUM` 指定独立测试浏览器的可执行文件；测试使用临时 profile。Windows 测试子进程自动使用 UTF-8，避免把源码编码问题误判为业务失败。

## Tavily 与官方资料核对

- [Muse2API #108：Markdown 格式丢失](https://github.com/czg86389-hub/muse2api/issues/108)：核对 HTML 恢复 Markdown 与流式追加行为，相关测试通过。
- [Muse2API #35：视频附件晚到导致提前失败](https://github.com/czg86389-hub/muse2api/issues/35)、[#82：视频生成完成但取回失败](https://github.com/czg86389-hub/muse2api/issues/82)：核对现有等待与懒加载视频查看器逻辑，视频回归通过；未照搬固定时间重复提交的方案。
- [Starlette Request/FormData 文档](https://www.starlette.io/requests)：核对上传资源关闭及表单字段/文件限制。
- [Python Queue 文档](https://docs.python.org/3/library/queue.html)：核对队列写入阻塞与 timeout/Full 语义。
- [OpenAI 流式响应指南](https://platform.openai.com/docs/guides/streaming-responses)及[官方 Python SDK 的 Responses 状态累积逻辑](https://github.com/openai/openai-python/blob/main/src/openai/lib/streaming/responses/_responses.py)：通过 Tavily 和 Context7 核对创建事件、输出项、结束/失败事件及部分文本处理。未把网页端接口描述为官方 API 全能力实现。
- [websocket-client 超时文档](https://websocket-client.readthedocs.io/en/latest/core.html)：通过 Context7 核对 socket 超时读取、设置和恢复。

## 后续可选补充与实际边界

刷新后恢复未完成任务与草稿、媒体库一键复用和短剧标签、视频 Idempotency-Key 去重属于后续增量功能，本轮未扩展实现，不影响本阶段收尾。

真实 Muse 网页和账号额度仍决定最终生成效果；页面选择器后续可能随官网更新变化。当前尚未实现 Responses 持久化/previous_response_id、自主工具调用、蒙版区域控制、每次返回多张成品图和视频自动拼接；这些限制已在兼容性文档说明。

本轮后端修复需在方便时手动重启服务生效；管理页刷新即可加载最新前端。若使用修改后的 Cookie 扩展，需要更新本地扩展目录并在扩展管理页重新加载。
