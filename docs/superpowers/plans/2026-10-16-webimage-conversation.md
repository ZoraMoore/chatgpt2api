# WebImage 普通会话实现计划

> **For agentic workers:** Implement this plan directly, task-by-task, in the current session. No separate execution sub-skill is required.

**Goal:** 普通图片模式使用 WebImage 协议，与现有语音提交链路隔离。

**Architecture:** 独立普通会话 transport，主入口仅分流，保留语音帮助函数；生成提交标记阻止账号层重复提交。

**Tech Stack:** Python、curl_cffi、unittest、Docker 隔离验证。

- [x] 研究固定提交及本地语音调用链；隔离工作区运行现有路由测试，8 项通过。
- [x] 新建 `tests/test_webimage_conversation_transport.py`，以假 HTTP 返回驱动真实路由，先验证 auto/picture_v2、独立上传、失败无回退、请求头隔离和单次提交，确认旧实现失败。
- [x] 实现 `services/webimage_conversation_transport.py`，接口为 `stream_webimage_conversation(backend, prompt, model, images)`；仅普通分支调用。上传 URL、文件 ID、conduit 严格校验，POST 不重试。
- [x] 修改 `services/openai_backend_api.py#_stream_picture_conversation`，语音提前返回，普通分支调用新模块；原语音依赖函数不改。
- [x] 修改 `services/protocol/conversation.py` 的两处账号重试条件：只有 `_webimage_generation_sent` 为假时允许重试。
- [x] 更新旧路由测试的普通分支 mock 位置，保留 HAR 帮助函数作为语音消息构造契约；运行普通、语音、终态交付与任务快照回归。
- [x] 在隔离数据和配置下实际测试普通文生图及图生图；记录路径/次数、终态、图片解码与耗时，不输出凭据。
- [x] 将最小差异同步回主站源码，生成固定基线镜像和部署说明；记录已验证范围和上游限制。

验证命令：使用当前运行镜像 `/app/.venv/bin/python -m unittest discover -s tests -p 'test_webimage_conversation_transport.py' -v`；源码挂载到 `/workspace`，`PYTHONPATH=/workspace`，工作目录同此，单测 `--network none`，不挂生产数据卷。

生产切换：用户明确要求中断在途请求后，2026-10-16 13:07:22（北京时间）以 1 秒停止宽限期重建主站，旧进程退出码 137；停止前 40 个账号在途。148 个账号身份、密钥、配置、挂载和工作线程上限 40 校验保留，其他容器未重启。公网真实编辑验证结果以验证报告为准。

发布后公网图生图已完成，34.013 秒产图，下载并解码为 1254×1254 PNG；任务模式 conversation，stream_complete=true。
