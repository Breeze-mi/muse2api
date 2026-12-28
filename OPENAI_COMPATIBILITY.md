# Muse 网页 2API：OpenAI 兼容检查

本项目把 Muse 网页能力转换成 OpenAI 风格接口。**主要请求、返回与流式格式兼容，但参数执行能力并不等同于 OpenAI 官方服务。** 本次保留原有多图参考、生视频、视频编辑、续拍和旁聊逻辑，没有替换上游或改变账号资料。

核对依据：[OpenAI OpenAPI](https://github.com/openai/openai-openapi)、[OpenAI API 文档](https://developers.openai.com/api/docs/)。其他上游的 2API 实现不作为本次修改依据。

## 主要接口

| 接口 | 格式与能力 |
| --- | --- |
| `GET /v1/models`、`GET /v1/models/{id}` | OpenAI 模型对象，包含 id / object / created / owned_by |
| `POST /v1/chat/completions` | messages、普通正文、图片输入、流式 delta.content / finish_reason / [DONE]；仅支持问答，不支持自主 Agent |
| `POST /v1/responses` | 文本/图片 input、instructions、metadata、普通 output_text；流式事件包含 sequence_number 与 content_part.done |
| `POST /v1/images/generations` | 同步图片结果 created / data；url 与 b64_json |
| `POST /v1/images/edits` | 文件上传与 JSON 素材引用；自然语言编辑，mask 不具备实际蒙版控制能力 |
| `POST /v1/videos` | JSON / multipart；prompt、seconds、size、input_reference；异步任务 |
| `GET /v1/videos` | limit / after / order 分页，list / data / first_id / last_id / has_more |
| `GET /v1/videos/{id}` | object=video，queued / in_progress / completed / failed，字符串 seconds、像素 size、结构化 error |
| `GET /v1/videos/{id}/content` | 下载成品，按文件类型返回视频 MIME；variant 仅支持 video |
| `POST /v1/videos/edits`、`POST /v1/videos/{id}/remix` | 修改参考视频或已完成视频任务 |
| `POST /v1/videos/extensions` | 以视频结尾生成新片段；本项目不自动拼接成官方延伸接口所描述的完整长视频 |

`/v1/messages` 是 **Anthropic** 兼容接口。`/admin/*`、`/v1/media/*`、`/v1/images/tasks` 属于项目自定义接口，并不是 OpenAI 原生端点。

## 参数实际行为

| 参数 | 实际行为 |
| --- | --- |
| model | 兼容客户端的模型标识；Muse 网页自动路由，无法通过它强制切换底层模型 |
| messages / input / instructions | 转换为当前轮请求及历史上下文；支持图片素材 |
| temperature / top_p | 接收并校验范围，但 Muse 网页没有对应采样设置，不能保证生效 |
| max_tokens / max_completion_tokens / max_output_tokens | 接收正整数；无法在网页端精确实施 token 上限 |
| tools / tool_choice | 按上游作者的能力边界忽略工具声明，始终返回普通正文，不伪造工具调用 |
| Chat response_format | 兼容接收；没有原生 JSON Schema 强约束，不应依赖它保证结构化输出 |
| Image response_format | 支持 url / b64_json，影响实际返回形式 |
| Image n | 保留旧接收行为；目前每次仍实际返回一张成品图。**不是参考图数量** |
| Image mask | 保留旧接收行为；不会控制具体蒙版区域，不代表支持 OpenAI mask 编辑 |
| Image stream | 尚不支持媒体流式响应，返回明确错误；可用图片任务端点查询进度 |
| Video seconds | 接受数字字符串或整数；Muse 时长按 4–30 秒收紧，返回的 seconds 表示本次片段时长 |
| Video duration | 旧版本时长别名，保留原优先级；同时传入时优先采用 duration |
| size | 支持比例及像素尺寸；生成通过提示词引导，无法承诺与请求像素尺寸严格一致；有实际尺寸时回填成品尺寸 |
| input_reference | 支持上传文件、URL、data URL、image_url 对象；file_id 尚未实现 |
| metadata | Responses 中接收并回显 |
| store | 没有实现 Responses 资源持久化；返回 store=false |
| previous_response_id | 尚不支持，返回明确错误；请提交完整对话历史 |

有效的 `n>1`、`mask` 请求没有新增强制拒绝，避免改变旧客户端调用行为；它们的实际限制在上表说明。新添加的事件序号与结束事件只修正协议数据，不改变 Muse 生成过程。

## 多图生视频与旁聊仍然可用

多图参考生视频使用 **images 数组**，不是 n。以下请求会依次上传两张参考图：

```json
{
  "model": "muse-video",
  "prompt": "@Image1 的角色走进 @Image2 的场景，面部与服装保持一致",
  "seconds": "10",
  "size": "9:16",
  "images": ["https://example.com/character.png", "https://example.com/scene.png"]
}
```

images / videos / audios / files、video_mode、aspect_ratio、duration、timeout、async、account_id、thread_id、previous_task_id 是项目扩展参数或别名。支持 SDK 的客户端可以通过 extra_body 传入这些字段。素材上限保留：最多 10 个，单个 40 MiB、总计 100 MiB；参考视频最长 120 秒。

媒体的 previous_task_id 继续旁聊，与 Responses 的 previous_response_id 是不同功能。前者保留原实现；后者尚未实现。视频编辑 / 续拍保留原实现。

无参考素材的图片请求现在从用户原始提示词开始，不再拼接“全新文生图创作……”或“在当前旁聊中继续生图/编辑……”前缀。比例、直接生成要求及参考素材对照保留；新建/继续旁聊由浏览器导航控制。

## 本次页面改动

图片与视频分为可切换的面板，保留各自输入；桌面左侧放提示词、模板与素材，右侧集中放生成设置与按钮。结果区独立显示，响应 JSON 收进详情，手机端自动改成上下排列。主题继续使用太阳/月亮按钮。

## 验证

`tests/test_openai_contract.py` 检查请求参数、错误对象、模型列表、视频分页、Responses 事件顺序与失败对象，并确认 n / mask 的旧调用行为仍可用。

`tests/test_video_api_compat.py` 与已有素材测试验证多图上传、视频编辑、续拍、旁聊绑定、文件取回；`tests/test_workbench_browser.py` 用独立临时 Chrome 验证面板切换、按钮与素材位置、主题及手机布局。测试不调用真实 Muse 账号，不消耗生成额度。
