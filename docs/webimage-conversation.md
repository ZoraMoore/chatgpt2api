# WebImage 普通会话协议

普通会话现在由 `services/webimage_conversation_transport.py` 实现，参考 [WebImage 固定提交](https://github.com/239573049/WebImage/tree/c414463237e172796a62f82b521410b1023520df)。参考项目 MIT 许可保存在 `third_party/webimage/LICENSE`。

| 模式 | 提交链路 | 模型与消息 |
| --- | --- | --- |
| 普通会话 | files 创建 / PUT / uploaded（有参考图时）→ Sentinel prepare / finalize → f/conversation/prepare → 单次 f/conversation SSE | `auto`、`picture_v2`、`file-service://` 附件、`mimeType` |
| 语音 | 原上传 / 图库处理 → realtime/wm → WebRTC relay_message | 原模型映射、原消息构造和连接生命周期 |

在 `OpenAIBackendAPI._stream_picture_conversation` 中，两个分支分别延迟导入自己的 transport。普通会话不调用语音上传、语音消息构造、语音模型映射或实时连接，不携带 Codex Browser 专用头与正文。语音不会调用新 transport，两者错误均不跨模式回退。每个 backend 独占 HTTP Session，普通模式清理自己的头不会修改语音实例。现有账号池、低层 HTTP、Sentinel 求解、文件下载、最终图片交付仍作为基础能力使用。

已有公开模型 `gpt-image-2`、`gpt-image-2.5` 在普通模式都映射到 `auto + picture_v2`，属于本项目兼容选择，不表示上游内部图片工具的版本。Codex 专用模型和 Firefly 不受影响。后台开关、受理时的模式快照、n 张图片各用新会话、明确续轮询只读原账号原会话等规则保留。

采用本地已验证的 Sentinel 求解与出口时区，无需另部署参考项目的 solver 服务。普通流程不强制要求网页 sessionToken。没有移植参考项目的全 POST 自动重试、整段上传重试或最近会话猜测。仅允许现有同文件幂等传输重试；生成 POST 尝试后设置提交标记，账号层不能因令牌错误或文本回复而重发生图。SSE 保留墙钟超时、取消关闭及错误体的 64 KiB 上限。

## 2026-10-16 验证

运行代码基于 `chatgpt2api:example`。仅修改两个既有运行文件并新增一个 transport；语音实现文件及其依赖的上传、消息和模型函数经 AST 比较保持不变。

170 项针对性离线回归通过，包括普通协议、模式路由、混合并发、任务快照、语音生命周期、最终图片交付、文件传输和工作池。测试使用隔离配置、临时账号数据和 `--network none`，没有挂生产数据卷。旧 HAR 测试原本在 prepare 的 `browser_context` 断言失败；现将 HAR 合约限定到仍服务语音的消息构造，并将普通分支断言改为新协议。

真实测试通过独立容器调用 `/v1/images/generations` 和 `/v1/images/edits`，最终图片均下载并完整解码：

| 场景 | 账号类型 | 耗时 | 图片 | 提交证据 |
| --- | --- | --- | --- | --- |
| 普通文生图 | edu_plus | 38.492 秒 | 1254×1254 PNG | 1 次 f/conversation，0 次 realtime |
| 普通参考图编辑 | plus | 36.421 秒 | 1254×1254 PNG | 1 次 f/conversation，0 次 realtime |
| 语音文生图回归 | plus | 56.956 秒 | 1254×1254 PNG | 1 次 realtime/wm、1 次 relay_message，0 次 f/conversation |

语音会话正常关闭，三次样本的账号在途数均回到 0。测试是单请求证据，不代表全部账号、所有内容、40 并发容量或固定耗时承诺。

脱敏 HTTP 记录、结果图片及报告保存在 `/tmp/chatgpt2api-validation/` 的对应场景目录。临时凭据在测试完成后删除。生产运行状态与发布结果见同目录发布记录；代码完成和隔离实测不等同于生产已经切换。

## 生产发布

用户明确授权中断在途请求后，主站于 2026-10-16 13:07:22（北京时间）重建为 `chatgpt2api:example`。停止前有 40 个生图任务在途，旧进程以退出码 137 结束。全局仍为 `conversation`；148 个账号身份、密钥、配置文件、数据挂载及 40 个工作线程上限均校验保留。Image、语音实验站和其他容器未重启。三个运行模块哈希与已验证源码一致。

回退镜像：`chatgpt2api:example`。部署和核验记录：`/tmp/chatgpt2api-validation/deployment.json`。旧容器日志及含凭据的原配置保存在该目录的受保护 `private` 子目录，不得公开或提交。

发布后公网 `/api/image-tasks/edits` 新建独立参考图编辑任务成功：生成阶段 34.013 秒，轮询至成功 36.261 秒；实际下载并完整解码为 1254×1254 PNG（1,950,524 字节）。任务记录 `image_transport=conversation`，执行记录 `result_source=image_tool`、`stream_complete=true`，未使用语音结果保留逻辑。报告位于 `/tmp/chatgpt2api-validation/public-verification/report.json`。
