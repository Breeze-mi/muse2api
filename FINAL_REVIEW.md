# 最终代码审查（2026-12-28）

项目维护者：**Breeze-mi**。许可证继续使用 **MIT**。

## 结论

本次完成前述全部改动的收尾复查，修复确认的问题。完整离线回归 **64/64 通过**（61 个 Python 测试入口、3 个 JavaScript 测试入口）。当前审查范围内没有发现仍需阻止本阶段收尾的未解决问题。

生成能力采用模拟上游、实际 ASGI 接口请求、独立临时 Chromium 和本地 Git/HTTP 服务验证；没有使用真实 Muse 账号提交生成，没有消耗媒体生成额度。后端、浏览器驱动、存储、鉴权、OpenAI/Anthropic 格式、前端、扩展、工具及部署文件均纳入复查，结果结合此前 [CODE_REVIEW.md](CODE_REVIEW.md) 的全仓库记录。

## 本轮修复

| 问题 | 修复与证据 |
| --- | --- |
| Windows 的 `C:文件名`、冒号数据流名称可能绕过仅检查斜杠的媒体校验；符号链接可能指向媒体目录外 | 媒体读取、取片、列表、删除与缩略图校验补齐文件名和实际路径边界；正常文件、越界名称和可用时的符号链接场景通过测试 |
| Git 初始化会把既有远程地址改为 HTTPS，并覆盖用户身份；Token 可能被写进远程 URL | 只补齐缺失配置，保留既有远程和身份；使用临时 askpass 与子进程环境传递认证，本地真实 Git/HTTP 验证认证成功、参数与 `.git/config` 无 Token、临时助手已清理 |
| 私有仓库的 raw 文件和归档请求没有统一携带鉴权 | 下载统一添加授权头，仍保留更新代理的凭据保护；离线请求验证通过 |
| 更新归档和前端构建的路径边界不够完整 | 归档限制在指定源码路径内，拒绝运行数据、Git 元数据、Windows 盘符和越界路径；构建脚本拒绝名称前缀相同的相邻目录，真实临时归档与构建验证通过 |
| 旧媒体只从任务关联提示词，删除任务后可能失去记录 | 删除/清空任务前，为仍存在的对应媒体保存独立提示词；单项删除、批量清空、重启和特殊字符验证通过 |
| 异步图片测试用 0.2 秒硬阈值，整套并发测试时容易误判 | 改成生成线程保持阻塞、接口必须先返回的事件顺序验证；保留异步语义约束，完整回归通过 |
| 镜像未携带许可证与完整前端构建源码 | Docker 加入 LICENSE、第三方许可声明和 `web/`；源码构建一致性通过 |
| 默认更新源、页面和文档仍指向旧维护仓库 | 默认来源、版本元数据、安装说明、页面与油猴脚本统一为 Breeze-mi/muse2api；历史问题链接作为资料来源保留 |

多图片/视频/音频参考、自然语言图片编辑、视频编辑和续拍、继续上次成功生成所在旁聊及原账号绑定保持现有行为；`n` / `mask` 继续兼容接收，`tools` / `tool_choice` 继续忽略。图片缩放与完整提示词入口保留，协议能力边界仍见 [OPENAI_COMPATIBILITY.md](OPENAI_COMPATIBILITY.md)。

## 验证与边界

完整结果在本机 `downloads/review/final-tests/results.json`。新增 `tests/test_final_review.py` 和扩展的 `tests/test_media_prompts.py` 验证本轮确认问题。Python 源码语法、JavaScript 语法、前端构建一致性、依赖检查与 `git diff --check` 均通过。最终源码包额外校验 ZIP 完整性、文件内容、清单 SHA-256 和本地凭据排除。

```powershell
.\venv\Scripts\python.exe tools\build_admin.py --check
.\venv\Scripts\python.exe -X utf8 tools\run_tests.py
```

此前 Tavily 已核对 Muse 上游问题、OpenAI 流式事件、浏览器交互与 MIT 条款；Git 认证实现另核对 Context7 的 Git 官方文档。[Git 凭据文档](https://git-scm.com/docs/gitcredentials)、[MIT](https://opensource.org/license/mit)。

**agy 独立复查仍未完成**：此前两次调用返回上游 503。本次仅向排除凭据和运行数据的源码快照发起复查，50 秒后超时，未取得完整结论。没有把调用记录当作独立审查通过。真实 Muse 网页端生成的最终效果仍需在实际账号下验收；本次未进行此项测试。

## 仓库、署名与发布状态

目标 Git 远程地址：`git@github.com:Breeze-mi/muse2api.git`。项目页面、README、版本元数据与油猴脚本署名使用 Breeze-mi。MIT 原有第三方版权与许可声明保存在 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)，对应源文件的许可声明也保留。

没有替用户创建提交、推送仓库、发布 Release 或重启生产服务。当前修改保留在工作区，供用户手动上传。后端修改需手动重启服务生效，管理页刷新后加载新前端；已加载的 Cookie 扩展需更新文件并重新加载。
