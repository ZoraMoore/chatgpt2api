# 图片生成流终态与结果恢复实施计划

> **For agentic workers:** Implement this plan directly, task-by-task, in the current session. No separate execution sub-skill is required. Steps use checkbox (`- [x]`) syntax for tracking.

**Goal:** 修复主站和测试站已完成图片仍占槽、生成流超时丢失成品的问题，保留原账号、原会话和最终产物语义。

**Architecture:** 给普通会话图片生成增加独立、可主动关闭的异步 HTTP 会话。同步图片工作线程通过自己的事件循环逐条交付事件；无进展时及生成流失败时只读回原会话。完整最终回复确认后关闭整个异步会话，再等待读取任务退出，确保释放连接，不重新发送生成请求。

**Tech Stack:** Python 3.13、curl_cffi 0.15、unittest、Docker Compose。

## 范围与约束

- 主站 `chatgpt2api`、测试站 `chatgpt2api-image` 均实际使用相同 WebImage 传输模块。
- 仅修改 `services/webimage_conversation_transport.py`，新增 `services/image_generation_stream.py` 和对应回归测试。
- 新 helper 接口：`stream_image_generation(backend, payload, headers, timeout_secs)`，输出原有 SSE payload 字符串。
- 只克隆原会话 headers/cookies/代理/TLS 参数；生成 POST 严格一次。恢复 GET 必须匹配原 conversation ID 和本次 submitted message ID，拒绝分页、不完整分支、后续用户轮次、工具未完成或失败状态。
- 终态是最终 assistant 回复 `finished_successfully`、`end_turn=true`，且已观察到生成图片或合法最终文件引用；图片下载及文件校验仍由现有交付层完成。
- 没有终态时，保留原生成预算。无进展时读回；流超时允许一次有界最终读回，不无限延长请求。
- 不修改账号、额度、API Key、站点配置、全局并发或其他已存在的源码改动。

## 实施与验证

- [x] 在隔离工作树保留当前运行源码，执行现有 WebImage/最终图片/执行队列基线测试。
- [x] 先增加失败回归：final 无 DONE、只收到 CID 后静默、超时但历史已完成、历史未完成、错会话/错轮次、取消后无残留连接，断言生成 POST 一次。
- [x] 实现独立 AsyncSession，保留一个 pending 读取任务；无进展读回不取消该任务。关闭顺序为 session.close、response.aclose、pending task/iterator 回收、事件循环回收。
- [x] 恢复会话结构复用当前分支校验，成功时重放已验证本轮消息和 DONE，沿用原最终图片下载/校验与成功额度结算。
- [x] 跑新增故障注入、现有 WebImage、最终交付、图片工作池和背压测试；确认后处理不会被首张中间图截断。
- [x] 基于两站现有镜像构建精确模块覆盖镜像；先在测试站完成真实图片和恢复路径验证，再平滑替换主站。
- [x] 核对两站健康、运行文件哈希、独立数据挂载、账号与密钥身份保留，并观察实际请求结束和执行名额释放。

## 发布与回滚

保留原镜像 ID 和 compose 文件于本次备份目录。只更新各自 compose 的 image 值，沿用原配置 bind、数据 volume、端口和资源限制。容器替换前停止接收新连接并等待原任务排空，不同时启动共享同一 JSON 数据目录的两个写入实例。回滚时恢复该站原镜像引用与 compose，再创建服务。

## 实施结果

主站 117 项、测试站 111 项测试通过。测试站真实编辑 39.527 秒返回有效蓝色方块 PNG；旧 607 秒失败会话的实际原账号读回和图片下载验证 1.95 秒完成，未重新发送生成 POST。两站均已发布；主站按用户后续授权强制中断旧请求后切换。主站新生成验收遇上游 429 并在原轮询预算内返回 502；当时账号池 124 限流、2 异常、1 可用，尚需另行处理账号可用性。测试站公网 Cloudflare 403 限制本机公网验收，源站 TLS 入口已验证。
