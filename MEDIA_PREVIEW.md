# 图片缩放与完整提示词

## 使用方式

- 工作台：点击生成的图片，或点击图片/视频结果下的完整提示词按钮。
- 媒体库：点击图片或视频封面，在同一弹窗中预览成品和查看提示词。
- 任务记录：点击提示词或“查看结果”，打开对应成品和完整提示词；失败/待处理任务也可查看原始文字。

图片的滚轮缩放以鼠标位置为中心，范围为适应窗口尺寸的 25%–800%。放大后按住拖动，可用缩小/放大按钮或 + / − 键；双击、0 键或“适应窗口”回到初始尺寸。切换成品或改变预览窗口尺寸时重置，避免沿用上一张图的位置。边界限制保证图片不会被拖到视野外。视频继续使用原生播放器，提示词区域的滚轮保持正常阅读行为。

右侧显示完整原始提示词，支持换行与复制；“实际发送给 Muse 的提示词”展示服务端构建后的文字，仅在有记录且与原始文字不同的情况下显示。这些文字来自保存的请求，不代表 Muse 模型内部未公开的提示词，也不是从成品猜测的反推结果。移动端上下排列，长文字在有限高度内滚动，复制按钮保持可见。

## 数据与兼容性

同步生图、图片编辑、异步图片任务及视频任务成功后，将原始/实际提示词、模型、比例或尺寸、视频秒数、旁聊和任务 ID 保存至 `data/media-prompts.json`。不保存账号 Cookie、上传素材内容或代理凭据；记录采用原子 JSON 写入，仍由管理接口鉴权。写入失败仅记录日志，不把成功的生成改为失败。

新媒体的提示词记录独立于任务历史，清空任务后仍可查看；删除媒体或自动清理超期媒体时同步删除记录。旧文件可按任务的 result.filename 或媒体 URL 关联历史提示词；删除或清空旧任务前，也会为仍存在的对应媒体保存提示词。没有任务记录且没有独立元数据的旧文件显示“未保存提示词”，无法准确补回。本次没有更改提示词构建、多参考素材上传、视频编辑/续拍或继续旁聊的逻辑，也没有改变 OpenAI 风格生成响应结构。

## 验证与来源

`tests/test_media_prompts.py` 覆盖同步生图/编辑、异步图片/视频保存、实际提示词与发送文本一致、重启/清空任务、旧 URL 关联、鉴权、删除和写入失败保持成功。真实临时 Chromium 的 `tests/test_workbench_browser.py` 覆盖缩放中心、像素/行单位滚轮、真实鼠标拖动与捕获、缩放范围、切换重置、长提示词与特殊字符、弹窗内复制兜底、工作台/任务入口、视频控件和移动布局；不提交真实 Muse 生成。

通过 Tavily 搜索并核对：

- [MDN wheel event](https://developer.mozilla.org/en-US/docs/Web/API/Element/wheel_event)：使用可取消事件与 `{passive:false}`，处理不同 deltaMode。
- [MDN setPointerCapture](https://developer.mozilla.org/en-US/docs/Web/API/Element/setPointerCapture)：拖动越过图片边界仍保持捕获，并在释放/取消时清理。
- [TYPO3 图片缩放交互](https://docs.typo3.org/m/typo3/docs-how-to-document/main/en-us/Reference/ReStructuredText/Graphics/ImageZoom.html)：参考滚轮、拖动、重置和图库切换的操作方式。
- [生成媒体图库详情设计](https://medium.com/@MedPostFusionAI/the-content-gallery-never-lose-another-ai-generated-image-or-video-again-2df0e2ec82e5)：参考预览与完整提示词/复制、生成参数并列的布局。

实现直接使用现有原生浏览器 API，没有引入外部预览依赖。
