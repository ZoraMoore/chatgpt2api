# chatgpt2api 统一功能开发文档

最近维护：2026-12-07（北京时间）。维护基线：测试站最新源码的 GitHub 发布副本，已补齐跨站账号归属后端和配套前端。两站已部署归属及临时图片交付逻辑；图像空间清理另含尚未部署的工作区修复，源码发布与线上部署分别管理。

本文面向后续开发、排障和交接，统一记录本项目的模块、功能、接口及开发约束。源码定位使用“文件 / 类或函数 / 行号”；行号是本次核对位置，修改后需同步维护。运行配置、账号数量、模型可用性、镜像和测试结果会变化，不把历史发布记录当作当前运行结论。

**维护要求：新增、修改、删除或重构任何模块，必须在同一次交付中同步更新本文受影响的正文和维护记录；未同步的变更不算完成。** 具体执行要求见 [AGENTS.md](../AGENTS.md) 和本文第 12 节。

## 目录

- [1. 项目定位与能力](#overview)
- [2. 目录与总体架构](#architecture)
- [3. 模块职责与开发入口](#modules)
- [4. 核心业务流程](#flows)
- [5. 接口公共约定与关键契约](#contracts)
- [6. 配置与环境变量](#configuration)
- [7. 数据存储与后台任务](#storage)
- [8. 前端开发](#frontend)
- [9. 本地开发与构建](#development)
- [10. 验证、发布与排障](#verification)
- [11. 当前边界与专项参考](#boundaries)
- [12. 模块变更与文档同步流程](#maintenance)
- [13. 完整接口清单](#routes)
- [14. 管理请求模型速查](#schemas)
- [15. 维护记录](#history)

<a id="overview"></a>
## 1. 项目定位与能力

后端是 FastAPI 服务，前端是 Next.js / React 静态导出应用。后端通过账号池连接上游，转换成兼容接口，同时提供账号、图片任务和运维管理能力。服务入口为 [main.py](../main.py)，应用装配入口为 [api/app.py](../api/app.py) 的 `create_app:23`。

| 能力 | 用户入口 | 实现范围 |
| --- | --- | --- |
| 文本与搜索 | `/v1/chat/completions`、`/v1/responses`、`/v1/messages`、`/v1/search` | 多种协议包装、流式输出、文本消息处理、搜索结果；兼容范围以适配层为准 |
| 文生图与图生图 | `/v1/images/*`、网页图片页、Chat/Responses 图片分支 | 普通会话、静音语音、Codex 专用模型、Adobe Firefly 分流 |
| 异步图片任务 | `/api/image-tasks*` | 持久化任务、按用户隔离、进度、幂等任务 ID、原会话续查 |
| 可编辑文件 | `/v1/ppt/generations`、`/v1/psd/generations` | 异步导出 PPT/PSD 及 ZIP、任务查询和结果下载 |
| 账号池 | 后台账号页 | 导入、刷新、重新登录、OAuth、状态、额度、账号级代理与并发槽 |
| 外部账号来源 | 后台 CPA / Sub2API | 配置连接、选中导入、导入进度、Sub2API 同步与二次验证 |
| 图片管理 | 后台图片管理页 | 本地/远端存储、标签、下载、压缩、清理、上游图像空间预览和删除 |
| 系统管理 | 后台设置与日志页 | 用户密钥、参数设置、代理、内容审核、备份、日志和健康信息 |

这是兼容服务，不承诺实现相关官方 API 的所有字段和语义。请求模型中允许额外字段，不代表后端一定使用这些字段。`usage` 中有本地估算值，不能直接作为上游真实计费证明。

<a id="architecture"></a>
## 2. 目录与总体架构

```text
main.py                      ASGI 入口
api/                         HTTP 路由、请求模型、鉴权、异常和输入解析
services/                    业务服务、账号、任务、上游访问、配置和存储
services/protocol/           对外协议转换、会话状态与最终图片交付
services/firefly/            Adobe Firefly 独立提供方
services/storage/            账号及访问密钥的存储后端
utils/                       图片输入、令牌估算、指纹及协议辅助
frontend/src/                Next.js 页面、组件、状态与 API 客户端
web_dist/                    后端实际提供的前端静态构建产物
web/                         后端加载的页面扩展脚本与辅助页面
tests/                       Python unittest 回归与 fixtures
scripts/                     维护、迁移、协议探测及辅助程序
docs/                        本文与专项说明、历史计划/发布记录
experiments/                 独立实验代码，不能据此推断生产入口
docker/                      专项发布/验证镜像构建材料
config.example.json          配置示例；实际 config.json 不纳入版本管理
data/                        运行数据；不纳入版本管理
```

```mermaid
flowchart TD
    Client[网页或 API 客户端] --> API[api 路由与鉴权]
    API --> Adapter[services/protocol 协议适配]
    API --> Tasks[图片与文件任务服务]
    Tasks --> Adapter
    Adapter --> Pool[账号选择与并发控制]
    Pool --> Backend[OpenAIBackendAPI]
    Backend --> Web[普通会话 transport]
    Backend --> Voice[WebRTC 语音 transport]
    Backend --> Codex[Codex 专用图片链路]
    Adapter --> Firefly[Firefly provider]
    Web --> Delivery[终态确认与产物下载]
    Voice --> Delivery
    Codex --> Output[响应转换与图片存储]
    Delivery --> Output
    Firefly --> Output
    API --> Admin[账号、配置、日志、备份管理]
    Admin --> Storage[账号存储后端与本地运行文件]
```

`api/app.py#create_app` 注册六组业务路由：`ai`、`accounts`、`account_operations`、`image_space`、`image_tasks`、`system`。`lifespan` 负责后台任务启动和关闭。FastAPI 同时提供 `/docs`、`/redoc`、`/openapi.json`；静态页面由 `serve_web:70` 从 `web_dist/` 解析，`/api/` 下不存在的路径返回 JSON 404。

<a id="modules"></a>
## 3. 模块职责与开发入口

| 模块 | 源码入口 | 主要职责与修改边界 |
| --- | --- | --- |
| 应用装配 | [api/app.py](../api/app.py) `create_app:23` | 生命周期、路由注册、CORS、交付跟踪中间件、静态资源 |
| HTTP 业务入口 | [api/ai.py](../api/ai.py)、[api/image_tasks.py](../api/image_tasks.py) | 校验请求、鉴权、捕获生图模式、审核、线程池调用与任务提交 |
| 管理入口 | [api/accounts.py](../api/accounts.py)、[api/system.py](../api/system.py) | 账号、密钥、配置、外部来源、图片和备份等管理接口 |
| 鉴权 | [api/support.py](../api/support.py) `require_identity:31`、[services/auth_service.py](../services/auth_service.py) | Bearer 密钥解析、管理员/用户权限、普通密钥哈希存储和撤销 |
| 配置 | [services/config.py](../services/config.py) `ConfigStore:350` | 默认值、环境覆盖、规范化、持久化、存储后端创建 |
| 账号池 | [services/account_service.py](../services/account_service.py) `AccountService:66` | 账号标准化、凭据刷新、候选选择、并发槽、额度和运行统计 |
| 跨站账号归属 | [services/cross_site_account_ownership.py](../services/cross_site_account_ownership.py) | 只读对站身份摘要、测试站优先、主站新调度与刷新阻断；通过环境角色区分站点 |
| 账号批量操作 | [services/account_operations.py](../services/account_operations.py)、[api/account_operations.py](../api/account_operations.py) | 不透明账号引用、偏好更新、异步刷新作业 |
| OAuth 与网页会话 | [services/oauth_login_service.py](../services/oauth_login_service.py)、[services/openai_oauth.py](../services/openai_oauth.py)、[services/web_session.py](../services/web_session.py) | OAuth 开始/完成、令牌交换、Session 导入及会话信息处理 |
| CPA | [services/cpa_service.py](../services/cpa_service.py) | CPA 连接配置、远程文件列表、选中账号导入和进度 |
| Sub2API | [services/sub2api_service.py](../services/sub2api_service.py)、[services/sub2api_session_service.py](../services/sub2api_session_service.py)、[services/sub2api_totp.py](../services/sub2api_totp.py) | 连接、登录、分组/账号查询、导入、同步与 TOTP |
| 上游访问 | [services/openai_backend_api.py](../services/openai_backend_api.py) `OpenAIBackendAPI:155` | HTTP 会话、模型、文件上传下载、会话提交、图片传输分流及文件导出 |
| 普通生图传输 | [services/webimage_conversation_transport.py](../services/webimage_conversation_transport.py) | WebImage 上传、准备和单次会话提交；与语音协议隔离 |
| 语音生图传输 | [services/voice_image_transport.py](../services/voice_image_transport.py) `VoiceImageSession:95`、`stream_voice_image:515` | WebRTC 生命周期、静音音轨、数据通道提交、超时与受限断线恢复 |
| 语音协议辅助 | [services/voice_protocol.py](../services/voice_protocol.py)、[services/voice_delta.py](../services/voice_delta.py) | 会话参数、SDP 兼容、事件编解码和增量合并 |
| Firefly | [services/firefly/provider.py](../services/firefly/provider.py)、[services/firefly/pool.py](../services/firefly/pool.py)、[services/firefly/client.py](../services/firefly/client.py) | 独立提供方选号、鉴权、请求和结果统计；型号见 `models.py` |
| 协议适配 | [services/protocol/](../services/protocol/) | Chat、Responses、Messages、Images、Search 的输入输出转换 |
| 会话与图片执行 | [services/protocol/conversation.py](../services/protocol/conversation.py) `ConversationRequest:343`、`_generate_single_image_impl:1982` | 统一请求上下文、选号、生成、分支判断、计数与资源释放 |
| 图片工作池 | [services/image_execution.py](../services/image_execution.py) `ImageWorkPool:15` | 各图片入口共享工作线程；内层调用原地执行，避免重复占槽死锁 |
| 流恢复 | [services/image_generation_stream.py](../services/image_generation_stream.py) | 有限流读取、原会话 GET 恢复、提交身份和工具完成检查 |
| 最终交付 | [services/protocol/final_image.py](../services/protocol/final_image.py)、[terminal_image_delivery.py](../services/protocol/terminal_image_delivery.py)、[image_delivery.py](../services/protocol/image_delivery.py) | 跟踪本轮最终结果、选择终末产物、保留完成证据、排除中间图及输入图 |
| 异步图片任务 | [services/image_task_service.py](../services/image_task_service.py) `ImageTaskService:173` | 任务幂等、持久化、状态、所有者隔离、原账号续查和重启处理 |
| 自动恢复策略 | [services/image_recovery_policy.py](../services/image_recovery_policy.py) | 可恢复原因白名单、次数、截止时间、退避和恢复计划校验 |
| 图片额度 | [services/image_quota.py](../services/image_quota.py)、[services/image_quota_ledger.py](../services/image_quota_ledger.py) | 明确限额证据、冷却/验证、周期预算与幂等预占结算 |
| 生成提交门禁 | [services/image_submission.py](../services/image_submission.py) | 实际生成发送前复核当前请求资格；提交可能发生后禁止换号重放 |
| 工具生命周期诊断 | [services/protocol/tool_lifecycle_diagnostics.py](../services/protocol/tool_lifecycle_diagnostics.py) | 输出结构化未完成原因；诊断字段不放宽终态交付证据 |
| JSON 快照 | [services/storage/json_snapshot.py](../services/storage/json_snapshot.py) | 有界记录缓存、原子替换和同步落盘；减少重复编码及锁竞争 |
| 图片与存储 | [services/image_service.py](../services/image_service.py)、[services/image_storage_service.py](../services/image_storage_service.py)、[services/image_tags_service.py](../services/image_tags_service.py) | 图片文件、缩略图、WebDAV、索引、标签、压缩和删除 |
| 上游图像空间 | [services/image_space_service.py](../services/image_space_service.py)、[api/image_space.py](../api/image_space.py) | 先扫描预览，再按确认快照清理；处理账号占用和定期清理 |
| 可编辑文件任务 | [services/editable_file_task_service.py](../services/editable_file_task_service.py) `EditableFileTaskService:87` | PPT/PSD 异步生成、状态文件、下载路径和重启中断标记 |
| 文本缓存与审核 | [services/protocol/chat_completion_cache.py](../services/protocol/chat_completion_cache.py)、[services/content_filter.py](../services/content_filter.py) | 文本消息规范化、缓存/同请求合并、敏感词和外部 AI 审核 |
| 代理与协议辅助 | [services/proxy_service.py](../services/proxy_service.py)、[services/browser_sentinel.py](../services/browser_sentinel.py)、[services/egress_timezone.py](../services/egress_timezone.py)、[utils/](../utils/) | 账号/全局代理、clearance、Sentinel、出口时区与浏览器指纹 |
| 日志与交付跟踪 | [services/log_service.py](../services/log_service.py) `LoggedCall:332`、[services/image_delivery_trace.py](../services/image_delivery_trace.py) | 业务成功/失败记录、流式响应包装、内部字段清理及交付观测 |
| 数据后端与备份 | [services/storage/](../services/storage/)、[services/backup_service.py](../services/backup_service.py) | 账号/访问密钥 JSON、SQL 或 Git 存储；R2 备份和归档 |

<a id="flows"></a>
## 4. 核心业务流程

### 4.1 文本、Responses、Messages 与搜索

1. `api/ai.py` 调用 `require_identity` 校验访问身份。
2. `filter_or_log` 调用 `content_filter.check_request`；拒绝会写入业务失败记录。
3. `LoggedCall.run` 调用相应的 `services/protocol/*` 适配器。
4. 文本适配器构造会话请求，经账号选择和 `OpenAIBackendAPI` 请求上游，转换为对应的普通响应或 SSE。
5. Chat/Responses 根据模型或图片请求条件进入图片分支，不能仅凭路径判断实际执行的是文本还是图片。

文本缓存的配置与实现见 `ConfigStore.get_chat_completion_cache_settings` 和 `ChatCompletionCache`。新增字段时必须检查缓存键是否包含影响输出的字段；不能把生图请求错误合并成文本缓存命中。审核服务故障行为由 `ai_review` 配置及 `content_filter._resolve_fail_open` 决定，不能假定所有故障都会拒绝请求。

### 4.2 生图模式与提供方分流

| 请求模型 | 实际分支 | 规则 |
| --- | --- | --- |
| `gpt-image-2`、`gpt-image-2.5` | 全局 `voice` 或 `conversation` | 在受理时捕获模式，同一任务后续沿用 |
| `gpt-image-2.6-sunburst`、`gpt-image-2.6-flare` | `conversation` | `utils/helper.py#resolve_image_transport:131` 强制普通会话 |
| `codex-gpt-image-2` 及已有套餐前缀型号 | Codex 专用路径 | 独立来源/套餐过滤和调用协议 |
| Firefly 注册型号 | Firefly provider | 由 `is_firefly_image_model` 识别，进入独立提供方 |

可用型号以 `utils/helper.py`、`services/firefly/models.py` 及 `/v1/models` 为入口核对；模型列表不证明账号拥有对应权限或真实出图成功。

普通会话大致流程为：上传参考图（如有）→ Sentinel/会话准备 → 单次 `f/conversation` 提交 → 读取 SSE 与必要的原会话快照 → 终态确认 → 下载并校验最终图片。

语音流程为：构造消息并上传参考图（如有）→ `/realtime/wm?dcid=0` 握手 → ICE/DTLS/SCTP 就绪 → 静音音轨与 `track_state=muted` → 数据通道发送一次 `relay_message` → 跟踪生成与交付 → 关闭连接。实现不读取本机麦克风；当前 `stream_voice_image` 遇到其代理配置检查选出的代理会报 `proxy_not_supported`，不能把 HTTP 代理视为 WebRTC 媒体代理。

分流入口是 `OpenAIBackendAPI._stream_picture_conversation:3041`。两个 transport 不互相作为失败后的重新生成兜底。语音断线续查必须满足已发送、收到对应消息确认、会话身份一致等条件，见 `stream_voice_image:515`。

### 4.3 账号选择、并发和结果结算

- 图片工作池限制进程内执行线程，默认 40；账号并发槽单独受配置控制，代码默认每账号 3。这些是代码默认值，不代表某个站点的运行配置。
- `AccountService` 在状态、来源、套餐、额度及空闲槽筛选后选择最小生图优先级，同级公平轮转；高优先级账号全部忙碌时允许其他账号接手。默认 ProLite 为 0、Edu 为 1、其他为 2；管理员可设置 0–1000000 或恢复自动。资料刷新、来源导入与令牌轮换保留人工优先级。
- 远程预检使用共享的剩余时间预算；缓存正常资料、合并每账号刷新，并为备选账号保留时间。获取全局锁、刷新锁及资料网络请求也消耗预检预算；远程返回后在锁内复核账号、冷却和最新优先级。
- `ImageQuotaLedger` 在 `data/image_quota.sqlite3` 持久化周期预算、预占、已提交、待确认及幂等结算。源请求与原会话恢复共享生成标识，读取恢复不重复扣减；未确认的历史消耗不能直接退款或清空。
- ProLite 使用 1000 张本地周期额度；已知旧扣减继续保留。正数上游 120 张快照不截断本地额度，明确零额度、真实冷却和禁用状态仍阻断调度。上限、已用未知、预占、待确认与实际可用是不同字段。
- 普通生成节流、图片额度不足和原会话读取 429 分开处理。冷却到期只允许受控业务验证；迟到成功不能清除较新的限流证据。后台恢复按 Retry-After 退避，并保留既有截止时间。
- `guard_image_submission` 在实际网络发送前复核一次提交资格；一旦取得许可即视为提交可能发生，不能依据后续网络异常换号重放。仅明确尚未提交时允许重选。
- 异常、取消或结束均需关闭会话并释放账号槽及未提交预占；已提交且结果未知的消耗继续保持待确认。账号与任务 JSON 通过原子快照保存，额度账本由单进程持锁管理。

### 4.4 最终图片交付与恢复

交付核心为 `services/protocol/conversation.py#_deliver_conversation_final:940`。`FinalImageTracker`、`ImageDeliveryEvidence` 与 `select_terminal_image_delivery` 各自负责流观测、交付证据及终末产物选择。

必须保留的行为约束：

1. 确认原账号、会话、实际提交消息和本轮分支；不从其他会话或旧轮次补图。
2. 输入图、预览、中间文件、未完成工具输出不自动成为最终结果。
3. 图片工具和后处理存在未完成工作时不能提前成功；`calls_pending`、`observed_calls_missing` 等原因必须继续按证据判断。
4. SSE 结束、握手 201、HTTP 200、模型列表可读，都不能单独证明图片已完成交付。
5. 生成已经尝试提交后，恢复仅读取原会话和下载原结果；不能重放生成 POST。
6. 下载及内容验证是成功链路的一部分。已确认完成但下载失败，与上游尚未完成应保留不同原因。
7. 明确的图片工具失败或内容政策拒绝为终态，停止原会话补查。缺少最终完成证据仍保持待确认；工具生命周期诊断不等于可以提前交付。

普通会话的自动恢复还依赖 `ImageTaskService._has_recovery_identity:289`：必须具备所有者、原账号引用、合法会话 ID、交付上下文和匹配的观测/完成证据。语音模式不走这一套普通会话自动恢复资格判定，其会话内断线恢复另有约束。

### 4.5 异步图片任务

`ImageTaskService._submit:512` 按 `owner_id + client_task_id` 去重。同一用户重复提交已存在的 ID，会返回旧任务，不会用新提示词覆盖它；要发起新生成必须使用新的 ID。

```mermaid
stateDiagram-v2
    [*] --> queued: 接收并保存任务
    queued --> running: 获得执行机会
    running --> success: 得到有效结果
    running --> error: 失败且不能继续恢复
    running --> queued: 已登记原会话恢复计划
    error --> queued: 允许的人工原会话续查
    queued --> running: 继续执行或读取原会话
```

任务 `status` 为 `queued/running/success/error`；`progress` 是更细的阶段，不是另一套终态。自动恢复计划另有 `waiting/polling/stopped/completed` 状态，公开任务在恢复期间可含 `recovering=true`。

- 默认自动恢复期限 1800 秒、最多 60 次、并发 2；延迟按 10/30/60 秒分段退避，定义在 `services/image_recovery_policy.py`。
- 人工续查 `/api/image-tasks/{task_id}/resume-poll` 接受 `extra_timeout_secs`，默认 30，范围 5–120 秒。
- 人工与自动续查共享领取锁，不能与原任务仍在执行的部分重叠。
- 重启后，有有效恢复身份和计划的任务可以继续原会话读取；其他未完成任务标为中断。队列不是一个保证重启后重新生成的外部任务系统。

公开任务字段见 `_public_task:109`：`id/status/mode/model/size/quality/created_at/updated_at`，按状态附带 `image_transport`、`conversation_id`、`data`、`usage`、`error`、`progress`、`duration_ms`、`elapsed_secs`、`recovering`。内部账号引用和恢复证据不等于公开响应契约。

### 4.6 PPT/PSD、账号导入与图像空间

- PPT/PSD 使用 `EditableFileTaskService` 的独立线程和任务文件，不复用图片工作队列的恢复计划。使用可用付费套餐账号，PSD 要求有输入图片；结果含 `primary_url`、`zip_url`、`conversation_id`。重启后未完成任务标为 `error`，不会自动续生成。
- CPA 与 Sub2API 先保存来源连接，读取远端选项，再启动选中导入；查询导入进度与发起导入是不同请求。Sub2API 管理账号还涉及来源同步，不能把来源管理和本地令牌刷新当成同一操作。
- 上游图像空间清理使用预览作业和明确执行确认 `confirm=true`。本地图片删除、上游图像空间清理、隐藏生成会话是三个不同操作，修改时必须说明作用对象。

### 4.7 图片管理关闭后的交付与图像空间

`image_management_enabled=false` 时，`ImageStorageService.save` 将 URL 交付放入独立的 `data/image_delivery/` 临时目录，使用随机 256 位文件名，不写图库索引、不上传 WebDAV，也不使用图库 CDN。普通 base64 响应不新增图片文件；异步任务及原会话恢复需要 URL 时使用同一临时交付入口。

临时 URL 有效期为 3600 秒；过期访问返回 404 并删除文件，后续保存和每 30 分钟清理任务也清除过期文件。临时图片下载使用 `Cache-Control: no-store, max-age=0`，缩略图入口拒绝临时路径。图库扫描、统计及重新开启开关均不会导入临时交付目录。此开关保留已有图库、任务与业务日志。详见 [图片管理关闭契约](image-management-disabled.md)。

图像空间扫描保留完整文件名，限制长度为 64 KiB；非字符串、超限和不完整分页按异常处理。删除仍先预览后确认：只有逐项结果完整、标识唯一且对应当前批次、错误仅为 409 冲突时，才容忍上游顶层失败并重查；其他错误停止当前账号，不能把不完整响应当成成功。

### 4.8 两站重复账号检测与测试站优先

两站保留各自记录、凭据和原状态，通过只读对站账号文件动态计算归属，不搬迁或删除重复账号。稳定用户身份与工作区共同匹配；不能只凭轮换 token、共享工作区 ID 或裸邮箱认定重复。

- `CHATGPT2API_SITE_ROLE=main/test` 启用策略；未配置有效角色时按独立站运行。`CHATGPT2API_PEER_ACCOUNTS_FILE` 为固定绝对路径，需将对站账号目录以只读方式挂载，避免原子替换文件后读到陈旧 inode。不要共享可写账号或额度账本目录。
- 重复账号归测试站。测试站记录异常、限流或禁用时仍保留其归属，主站不自动抢回；主站原 status 保持。身份不完整或对站读取失败时，主站停止新的分配；只读快照恢复后自动复查。
- 主站同时过滤新图片、文本、PPT/PSD 任务、账号自动检查/续期、手动凭据刷新、重新登录和上游图像空间自动清理。来源自动同步跳过本地已知的对站归属账号，避免争用刷新凭据；既有原账号、原会话的只读续查仍保留。
- 管理列表及导入返回实时派生 `cross_site_duplicate`、`account_owner_site`、`cross_site_blocked`、`cross_site_check`、`cross_site_reason`；这些不是客户端可覆盖的持久化状态。归属为 `main/test/standalone`，检查状态为 `ok/disabled/unavailable`。
- 账号页显示重复数、归属及阻断说明，剩余额度排除本站被阻断记录。原始总账号和正常/异常/禁用计数保留；统计另提供 `schedulable_accounts`、`cross_site_duplicate` 和 `cross_site_blocked`。

入口见 [跨站归属专项说明](cross-site-account-ownership.md)。`tests/test_cross_site_account_ownership.py` 覆盖稳定身份、工作区差异、状态保留、失败关闭、新调度与刷新阻断、旧会话读取及自动清理。HTTP 方法与路径数量不变；此发布不会自动配置其他部署的角色或对站挂载。

<a id="contracts"></a>
## 5. 接口公共约定与关键契约

### 5.1 身份与权限

默认认证头：`Authorization: Bearer <访问密钥>`。管理员密钥来自 `CHATGPT2API_AUTH_KEY` 或配置 `auth-key`；用户密钥由管理接口创建，保存 SHA-256 哈希，创建时返回原始密钥。修改密钥会使旧值失效。

`require_identity` 接受管理员和普通用户；`require_admin` 额外检查角色。`/auth/login` 验证现有 Bearer 密钥并返回身份元数据，不是用户名密码注册接口，也不签发新的 JWT。

`/v1/messages` 也接受 `x-api-key`，在没有 `Authorization` 时转为同一身份验证。`anthropic-version` 被接收，但不能因此假定实现了对应版本的全部能力。

图片任务和文件任务按所有者查询；不能假定管理员身份会自动返回其他用户的所有任务。图片/文件结果的公开下载路由没有 API 密钥校验，访问边界见完整清单；新增涉及私有资源的接口必须显式设计权限。

### 5.2 常用业务输入和输出

| 接口 | 主要输入 | 输出/行为 |
| --- | --- | --- |
| `GET /v1/models` | Bearer | `object=list`、`data[]`；聚合上游及本地模型入口 |
| `POST /v1/chat/completions` | `model`、`messages` 或兼容 `prompt`、`stream`，图片分支可读 `n/modalities` | Chat 普通或流式结果；额外字段以适配层处理为准 |
| `POST /v1/responses` | `model`、`input`、`tools`、`tool_choice`、`stream` | Responses 普通或流式结果；图片工具触发需检查对应分支 |
| `POST /v1/messages` | `model/messages/system/stream` | Messages 格式响应及错误 |
| `POST /v1/search` | 非空 `prompt` | `openai_search.handle` 的搜索结果 |
| `POST /v1/images/generations` | 非空 `prompt`；默认模型 `gpt-image-2`；`n=1..4`；`size/quality/response_format/stream` | 普通响应聚合图片 `data[]`、时间及 `usage`；流式时返回项目图片事件 |
| `POST /v1/images/edits` | JSON 或 multipart；`prompt`、输入图片、可选 `mask`，其余与生图参数相近 | 统一读取图片后执行编辑；mask 在适配层合成透明通道 |
| `POST /api/image-tasks/generations` | 必填 `client_task_id/prompt`，可选 `model/size/quality` | 单张异步图片任务；返回任务对象，之后按 ID 查询 |
| `POST /api/image-tasks/edits` | 编辑输入及必填 `client_task_id` | 单张异步编辑任务；任务服务固定 `n=1/stream=false/response_format=url` |
| `GET /api/image-tasks?ids=...` | 逗号分隔任务 ID | 当前所有者的任务列表包装 `items` |
| `POST /v1/ppt/generations`、`/v1/psd/generations` | `prompt`、`base64_images`、可选 `client_task_id` | 返回异步文件任务；查询 `GET /v1/editable-file-tasks?ids=...` |

图片大小约束有分层差异：`api/image_inputs.py` 的引用读取限制为 50 MiB；后续兼容图片解析 `utils/helper.py` 的 `MAX_JSON_IMAGE_BYTES` 为 10 MiB，最多 10 张。不能把入口接受的大小宣称为整条链路都能处理的大小。JSON 引用支持 URL、data URL、base64/引用对象；`file_id` 引用当前明确不支持。真正支持的字段组合见 `parse_image_edit_request` 和 `normalize_json_edit_images`。

客户端不能通过 `_image_transport` 覆盖全局模式；HTTP 入口会写入服务端捕获值。全局模式变更不追溯影响已受理任务。`history_disabled` 等请求模型中存在的字段是否执行，要继续核对 handler，不能只看 OpenAPI 字段表。

### 5.3 错误和流式输出

| 场景 | 行为 |
| --- | --- |
| 缺少或失效密钥 | 401；普通用户调用管理员入口为 403 |
| 请求类型/字段校验失败 | FastAPI 模型通常为 422，手动解析或业务校验可为 400 |
| 上游限额/无可用图片额度 | 可能为 429，需结合具体错误代码与账号限额证据 |
| 上游访问或图片交付失败 | 由 `LoggedCall` 和协议异常映射；通常为 5xx 或流内错误事件 |
| OpenAI 风格错误 | `{ "error": { "message": "...", "type": "...", "param": null, "code": "..." } }` |
| 管理接口错误 | 通常为 `{ "detail": ... }`；异常包装见 `api/errors.py` |
| Messages 错误 | 使用 `anthropic_error_response` 对应包装 |
| SSE 已开始后发生错误 | HTTP 状态可能已经发送，客户端还必须解析终止/错误事件 |

错误入口见 [api/errors.py](../api/errors.py)、[services/protocol/error_response.py](../services/protocol/error_response.py)、[services/log_service.py](../services/log_service.py)。不是所有响应都声明了完整的 `response_model`，自动文档不能替代实际返回结构和回归样本。

### 5.4 调用示例

以下命令只用于隔离开发服务。`DEV_API_KEY` 由调用者在本地设置，不把真实密钥写入代码或文档。生成类 POST 会真实创建任务，阅读或检查文档不需要执行。

```bash
export DEV_API_BASE='http://127.0.0.1:8000'
curl --fail-with-body "$DEV_API_BASE/v1/models" \
  -H "Authorization: Bearer $DEV_API_KEY"
```

创建任务并用同一用户查询：

```bash
curl --fail-with-body "$DEV_API_BASE/api/image-tasks/generations" \
  -H "Authorization: Bearer $DEV_API_KEY" \
  -H 'Content-Type: application/json' \
  --data '{"client_task_id":"dev-image-example-001","model":"gpt-image-2","prompt":"一只蓝色陶瓷杯，白色背景"}'

curl --fail-with-body "$DEV_API_BASE/api/image-tasks?ids=dev-image-example-001" \
  -H "Authorization: Bearer $DEV_API_KEY"
```

有可恢复的原任务时，续查使用原 ID，不再调用上述生成接口：

```bash
curl --fail-with-body "$DEV_API_BASE/api/image-tasks/dev-image-example-001/resume-poll" \
  -H "Authorization: Bearer $DEV_API_KEY" \
  -H 'Content-Type: application/json' \
  --data '{"extra_timeout_secs":30}'
```

### 5.5 管理与任务响应包装

管理接口没有统一的分页/响应外壳，新增前端调用时应沿用对应端点的实际契约。

| 接口族 | 常用成功响应 | 需要注意 |
| --- | --- | --- |
| 登录/版本 | 登录返回 `ok/version/role/subject_id/name`；版本返回 `version` | 登录只校验已持有密钥 |
| 设置 | `{config: ...}` | 提交的是顶层配置对象，不能再包一层 `config` |
| 普通用户密钥 | 列表 `items`；创建 `item/key/items`；更新 `item/items` | 创建后的 `key` 是一次性返回的原始值，列表不会还原 |
| 账号 | 列表 `items`；更新 `item/items`；导入含处理统计及错误 | 导出是 JSON/ZIP 附件，涉及凭据；不能按普通列表写入日志 |
| CPA | `pools`、`pool`、`files`、`import_job` 等按操作返回 | 导入进度通过 GET 查询；不能用重复 POST 代替查询 |
| Sub2API | `servers`、`server`、`groups`、`accounts`、`import_job` 等按操作返回 | 同步/二次验证返回服务自己的结果，需要核对 handler |
| 图片/文件任务 | 创建返回任务对象；查询返回 `{items, missing_ids}` | ID 仅在当前所有者范围内查找；缺失不等于上游生成失败 |
| 账号刷新/清理作业 | 受理返回 `{id}` 或 `{progress_id}`；查询返回作业对象 | 以第 13 节具体端点为准，只有标注的端点显式返回 202 |
| 日志 | `{items}` | 默认最多 200 条；接口未提供通用分页参数 |
| 备份 | 列表含 `items/state/settings`；执行含 `result`；详情含 `item` | 下载返回文件；删除等管理操作有实际副作用 |

时间表示也未完全统一：图片/文件任务使用服务本地时间格式字符串，访问密钥等使用带 UTC 偏移的 ISO 时间。前端格式化及日志关联时应核对具体字段来源，不假设所有无时区字符串都是北京时间。

<a id="configuration"></a>
## 6. 配置与环境变量

### 6.1 读取与保存规则

配置路径固定为源码根目录下的 `config.json`，运行数据目录为同级 `data/`，不是跟随任意 shell 工作目录变化。`ConfigStore` 在导入时初始化；管理员密钥缺失或为被拒绝的占位值会导致初始化失败。

| 配置 | 优先级 |
| --- | --- |
| 管理员密钥 | `CHATGPT2API_AUTH_KEY` → `config.json` 的 `auth-key` |
| 返回资源的基础 URL | `CHATGPT2API_BASE_URL` → `base_url`；部分 HTTP 入口再以请求地址兜底 |
| 生图模式 | 有效 `image_transport` → 环境 `CHATGPT2API_IMAGE_TRANSPORT=voice` → `conversation` |
| 存储类型及连接 | `STORAGE_BACKEND` 等环境变量，由存储工厂读取 |
| 其他业务配置 | 对应 JSON 字段 → 属性/规范化函数中的代码默认值 |

管理员通过 `POST /api/settings` 提交顶层字段，由 `ConfigStore.update:633` 合并、校验、保存并更新内存。该模型允许额外字段，不构成全部设置项的严格 schema。外部直接编辑 JSON 不等于运行进程立即重载；环境变量变更也要考虑进程重启和模块导入时机。

代理优先级见 `ProxySettingsStore.get_profile:171`：账号代理 → 满足 `upstream + runtime enabled + single_proxy` 条件的运行时代理 → 显式代理 → 旧全局 `proxy` → 直连。资源代理仅在对应资源请求场景采用。

### 6.2 主要 JSON 字段的代码默认值

下表是源码默认值，不是当前部署值。部分旧开关只影响特定协议或阶段，修改前应搜索其实际调用点。

| 字段 | 默认/约束 | 作用 |
| --- | --- | --- |
| `refresh_account_interval_minute` | 5 分钟 | 账号后台刷新周期 |
| `image_transport` | 见优先级规则 | 普通网页图片模型传输选择 |
| `image_generation_timeout_secs` | 120 秒，至少 1 | 文生图预算配置 |
| `image_edit_generation_timeout_secs` | 600 秒，1–1800 | 带参考图的生成预算 |
| `image_poll_timeout_secs` | 120 秒，至少 1 | 图片轮询预算 |
| `image_poll_interval_secs` | 10 秒，至少 0.5 | 轮询间隔 |
| `image_poll_initial_wait_secs` | 10 秒，至少 0 | 初次轮询等待 |
| `image_account_concurrency` | 3，至少 1 | 每账号图片并发槽上限 |
| `image_parallel_generation` | `true` | 多张图片是否使用并行分支 |
| `image_require_reference_postprocess` | `false` | 参考图后处理兼容设置；仍受最终交付判定约束 |
| `image_settle_enabled` / `image_check_before_hit_enabled` | `true` / `true` | 旧图片链路二次确认相关开关 |
| `image_settle_secs` | 2 秒，至少 0.5 | 二次确认等待 |
| `image_remove_conversation_after_result` | `false` | 成功后隐藏上游会话 |
| `image_retention_days` | 30，至少 1 | 本地图片保留时间 |
| `image_management_enabled` | `true` | 图片管理功能开关 |
| `auto_remove_invalid_accounts` / `auto_remove_rate_limited_accounts` | 均 `false` | 账号自动删除策略 |
| `auto_relogin_after_refresh` | `false` | 刷新后自动重新登录策略 |
| `log_levels` | 空列表 | 日志级别配置；允许 debug/info/warning/error |
| `sensitive_words` / `ai_review` / `global_system_prompt` | 空列表 / 空对象 / 空字符串 | 请求审核和全局提示词 |
| `chat_completion_cache` | 启用，TTL 60 秒，最多 256 项 | 文本缓存、在途合并及消息规范化 |
| `image_storage` | 禁用远端能力、模式 `local` | 本地、WebDAV 及公开图片基础地址 |
| `proxy_runtime` | `enabled=false`、`egress_mode=direct` | 运行时代理与 clearance |
| `backup` | 默认禁用；周期 360 分钟；保留 10 个；加密默认关闭 | R2 连接、归档范围与加密参数，由 `_normalize_backup_settings` 规范化 |
| `third_party_apps` | 画布入口默认禁用 | 外部画布入口设置 |

完整规范化函数位于 [services/config.py](../services/config.py)。新增设置必须同时检查保存、读取、前端类型、初始化、回显及失败时内存是否保持原值。

### 6.3 环境变量与外部依赖

| 变量/依赖 | 用途 |
| --- | --- |
| `CHATGPT2API_AUTH_KEY` | 管理员密钥；必须配置，禁止提交真实值 |
| `CHATGPT2API_BASE_URL` | 图片/文件返回地址基础 URL |
| `CHATGPT2API_IMAGE_TRANSPORT` | 尚未保存全局模式时的后备值 |
| `CHATGPT2API_IMAGE_WORKER_LIMIT` | 进程内图片工作线程，默认 40 |
| `CHATGPT2API_SITE_ROLE` | 可选 main/test；未设置有效角色时不启用跨站归属 |
| `CHATGPT2API_PEER_ACCOUNTS_FILE` | 对站账号 JSON 固定绝对路径；仅从只读挂载读取，启用主站策略但读取失败时阻断新分配 |
| `CHATGPT2API_SENTINEL_SOCKET` | 可选的本机浏览器校验 socket；设置后启用相应分支，需要匹配的外部服务及网页会话。入口见 `services/browser_sentinel.py` |
| `CHATGPT2API_LOG_MAX_BYTES` / `CHATGPT2API_LOG_BACKUP_COUNT` | 日志轮转，默认 256 MiB / 4 个备份 |
| `STORAGE_BACKEND` / `DATABASE_URL` | 账号和访问密钥存储；默认 JSON，可选 SQL 后端 |
| `GIT_REPO_URL` / `GIT_TOKEN` / `GIT_BRANCH` | Git 存储连接；默认分支 `main` |
| `GIT_FILE_PATH` / `GIT_AUTH_KEYS_FILE_PATH` | Git 中账号与密钥哈希文件路径 |
| Python 3.13+、uv | Python 依赖与运行；版本约束见 `pyproject.toml`、`uv.lock` |
| Node.js 22、npm | 与前端 Dockerfile 对齐的构建环境；Next/React 依赖见 lockfile |
| aiortc | WebRTC 语音模式 |
| OpenSSL 可执行文件 | 备份加解密所需；见 `backup_service.py` |

浏览器 Sentinel、协议 worker、OAuth、外部存储等还有模块级配置；其开关以对应模块源码为准，不能把实验目录里的环境变量当作应用全局能力。

<a id="storage"></a>
## 7. 数据存储与后台任务

### 7.1 持久化范围

| 数据 | 默认位置/实现 | 说明 |
| --- | --- | --- |
| 系统设置 | 根目录 `config.json` | 包含敏感配置，开发文档不复制实际内容 |
| 账号与普通访问密钥 | `data/accounts.json`、`data/auth_keys.json` 或存储后端 | 只有这一组经 `StorageBackend` 抽象；普通密钥保存哈希 |
| SQL 后端 | `DatabaseStorageBackend` | 未给连接 URL 时退回 `data/accounts.db` SQLite；其他驱动需匹配依赖 |
| Git 后端 | `GitStorageBackend`、`data/git_cache/` | 保存账号资料的远端必须按敏感数据管理，不是项目源码仓库 |
| 图片任务 | `data/image_tasks.json` | 所有者、状态、原会话恢复上下文和计划 |
| 图片额度账本 | `data/image_quota.sqlite3` 及 WAL/SHM/锁文件 | 周期额度与消费租约；单进程写入，升级保留既有扣减和待确认 |
| 临时图片交付 | `data/image_delivery/` | 关闭图库后的限时 URL 文件，不进入图库索引 |
| 文件任务/结果 | `data/editable_file_tasks.json`、`data/files/` | PPT/PSD 任务与导出结果 |
| 图片/缩略图 | `data/images/`、`data/image_thumbnails/` | 图片存储服务也可使用 WebDAV |
| 图片索引/标签 | `data/image_index.json`、`data/image_tags.json` | 展示、管理和远端存储索引 |
| CPA / Sub2API | `data/cpa_config.json`、`data/sub2api_config.json` | 来源连接、凭据和导入状态 |
| 备份状态 | `data/backup_state.json` | 备份调度状态；远端归档可包含账号/密钥快照 |
| 业务日志 | `data/logs.jsonl` 及轮转文件 | 调用与账号事件混合保存；调用记录类型为 `call` |

切换 `STORAGE_BACKEND` 不会自动迁移图片任务、日志、图片和全部设置，也不等于已经完成账号数据迁移。已有迁移入口 [scripts/migrate_storage.py](../scripts/migrate_storage.py) 的 `migrate_data:67` 只调用 `load_accounts/save_accounts`，其导入/导出也只处理账号，**不会迁移普通用户密钥 `auth_keys`**。切换前必须另行迁移、验证密钥数据，否则已有用户可能无法认证。该脚本涉及目标数据写入，执行前需单独检查来源、目标和回滚方案。

### 7.2 启停与并发边界

`api/app.py#lifespan:27` 启动账号 watcher、本地图片清理、上游图像空间调度、Sub2API 来源同步、备份调度和图片自动恢复；退出时设置停止信号并调用对应停止逻辑。

账号槽、任务领取锁、缓存和多个作业列表是进程内对象。本地 JSON 存储也不能被视为跨进程任务队列。额度账本持有单进程写入锁；不能让维护脚本或第二个服务进程重新初始化活跃租约。默认按单后端进程理解；增加 Uvicorn worker 或让多实例共享同一目录前，必须先设计分布式锁、任务归属、调度去重及数据并发写入。

导入应用模块可能初始化配置、数据服务和任务文件；启动应用还会执行后台调度。离线验证应使用独立的空数据目录对应的隔离源码副本，不能在生产目录直接导入测试并假定绝无副作用。

<a id="frontend"></a>
## 8. 前端开发

前端使用 Next.js 16、React 19、TypeScript、Tailwind、Zustand；精确依赖以 [frontend/package.json](../frontend/package.json) 和 lockfile 为准。源码来源和许可见 [frontend/SOURCE.md](../frontend/SOURCE.md)。

| 页面/层 | 源码 | 开发关注点 |
| --- | --- | --- |
| 登录 | `frontend/src/app/login/page.tsx` | 密钥验证和角色导航 |
| 账号池 | `frontend/src/app/accounts/` | 导入、刷新、选择操作、上游图片清理 |
| 图片生成 | `frontend/src/app/image/` | 提交、任务 ID、轮询、阶段、恢复和结果展示 |
| 图片管理 | `frontend/src/app/image-manager/` | 列表、标签、批量操作与下载 |
| 调试 | `frontend/src/app/debug/` | 接口调试和相关工具界面 |
| 日志 | `frontend/src/app/logs/` | 日志类型筛选、失败原因和时间展示 |
| 设置 | `frontend/src/app/settings/` | 配置、备份、用户密钥、接口接入、代理、外部来源 |
| HTTP / 类型 | `frontend/src/lib/api.ts`、`request.ts` | 请求、返回类型、认证头和错误处理 |
| 登录状态 | `frontend/src/lib/auth-session.ts`、`use-auth-guard.ts`、`frontend/src/store/auth.ts` | 会话持久化、角色检查和路由保护 |
| 环境地址 | `frontend/src/constants/common-env.ts` | 开发调用 `http://127.0.0.1:8000`，生产默认同源 |

语音模式控件位于 `frontend/src/app/settings/components/config-card.tsx#ConfigCard:333`。`web/image-transport-settings.js` 仍作为兼容扩展；新增或迁移控件时检查是否重复挂载。

`frontend/next.config.ts` 使用 `output: "export"`、`trailingSlash: true`，构建输出为 `frontend/out/`。应用实际提供的是根目录 `web_dist/`；仅修改源码而未重新生成/发布产物，不会自动改变已部署页面。静态导出部署不使用 `next start` 作为生产后端。

<a id="development"></a>
## 9. 本地开发与构建

### 9.1 后端开发

以下命令在独立开发副本的仓库根目录执行。副本中不得包含生产 `config.json`、`.env` 或 `data/`。先安装 Python 3.13+ 和 uv；本文不自动安装或更换系统运行环境。

```bash
uv sync --frozen --group dev
cp -n config.example.json config.json
export CHATGPT2API_AUTH_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
export DEV_API_KEY="$CHATGPT2API_AUTH_KEY"
uv run uvicorn main:app --host 127.0.0.1 --port 8000
```

Python 入口不会自动读取 `.env`；直接运行时使用 shell 导出的环境变量。管理员密钥只在本地安全位置保存。首次没有账号时健康信息可能为 `degraded`，不能据此推断服务启动失败。按开发需要从后台导入测试账号，导入和真实调用会访问上游。

### 9.2 前端开发与构建

另开终端，在同一开发副本的 `frontend/` 目录执行：

```bash
npm ci
npm run dev
```

开发 API 地址是 `127.0.0.1:8000`；如果浏览器运行在远程电脑，这个地址指向浏览器所在机器，需要相应端口转发或调整开发地址。源码开发服务器默认由 package script 监听 `0.0.0.0`。

验证与静态构建：

```bash
npm run test
npm run build
```

构建后将 `frontend/out/` 作为静态产物发布到应用的 `web_dist/`。应在候选构建中核对产物及扩展脚本，再执行部署；不以手改压缩 chunk 作为新增功能的常规开发入口。

### 9.3 Docker 构建与发布副本

本分支根目录 [Dockerfile](../Dockerfile) 使用公开 Python 3.13 基础镜像，通过 uv 按 `uv.lock` 安装生产依赖，并复制后端源码和已有静态资源。`application` 阶段用于运行，`verification` 阶段额外包含 Python 回归测试。前端 [frontend/Dockerfile](../frontend/Dockerfile) 提供独立 Node 构建和静态产物导出阶段。

```bash
docker build --target application -t chatgpt2api:local .
docker build --target verification -t chatgpt2api:verification .
```

新增 Python 依赖时同时更新 `pyproject.toml` 和 `uv.lock`，并重建镜像，验证实际安装环境。前端源码变更仍需先构建并更新 `web_dist/`，根 Dockerfile 不执行 Node 构建。

公开 Compose 使用 `chatgpt2api:local`、独立配置文件及命名数据卷，默认图片工作线程为 40、后备生图模式为 `conversation`；已保存的配置仍优先于该后备值。新环境先从示例创建自己的文件并设置随机管理员密钥。不要将示例配置覆盖已有部署配置。

服务器私有工作区可能使用本机已有发布镜像覆盖源码，不能把该镜像标识、摘要、真实域名、账号和运行数据当作公开仓库的一部分。发布副本保留应用源码，构建文件按上述通用入口维护；不会自动修改服务器现有部署或相邻测试站。

<a id="verification"></a>
## 10. 验证、发布与排障

### 10.1 按变更选择最小充分验证

Python 测试使用标准库 `unittest`。在隔离开发副本根目录运行，例如：

```bash
uv run python -m unittest discover -s tests -p 'test_image_transport_config.py'
uv run python -m unittest discover -s tests -p 'test_image_transport_entrypoints.py'
```

| 修改内容 | 优先核对的现有测试/验证 |
| --- | --- |
| 模式配置与入口 | `test_image_transport_config.py`、`test_image_transport_entrypoints.py`、`test_image_transport_routing.py` |
| 语音协议或关闭/断线 | `test_voice_image_transport.py`、`test_voice_disconnect_recovery.py`、`test_voice_final_image.py` |
| 普通会话或新型号 | `test_webimage_conversation_transport.py`、`test_webimage_26.py`、`test_web_image_protocol.py` |
| 终态和文件交付 | `test_terminal_image_delivery.py`、`test_terminal_image_integration.py`、`test_final_image_download_recovery.py`、`test_production_delivery_regressions.py` |
| 流读取和恢复 | `test_image_stream_recovery.py`、`test_image_stream_liveness.py`、`test_final_snapshot_settle.py` |
| 跨站归属 | `test_cross_site_account_ownership.py`，使用合成身份、隔离对站文件验证筛选、凭据保护与派生字段 |
| 调度和额度 | `test_image_quota_ledger.py`、`test_image_quota_local_budget.py`、`test_image_account_policy.py`、`test_image_preflight_budget.py`、`test_account_storage_atomic.py` |
| 限流与后台恢复 | `test_background_readback_backoff.py`、`test_readback_throttle_fix.py`、`test_image_submission_gate.py` |
| 图库关闭与临时交付 | `test_image_management_disabled.py`；使用合成图片、空数据和断网隔离验证 |
| 导入和账号信息 | `test_web_session_import.py`、`test_sub2api_compat.py`、`test_account_info_sequence.py` |
| 上游图片清理 | `test_image_space.py`、`test_image_space_conflict.py`、`test_image_space_parallel.py` |
| 前端状态/组件 | `frontend/package.json` 的 `npm run test`，再按影响执行构建和浏览器路径检查 |
| 纯文档 | 路径/链接/符号、接口方法与权限、配置默认值、示例命令语法、敏感信息及差异检查 |

这是测试定位表，不代表这些测试在任意工作区或当前部署均已通过。`scripts/test_*.py` 中有需要真实账号或网络的工具，不应无差别批量执行。新增关键逻辑需补足缺失测试，而不是仅选择已有测试获得通过结果。

### 10.2 接口文档核对

在隔离服务已启动时，可只读检查 schema：

```bash
curl --fail-with-body http://127.0.0.1:8000/openapi.json > /tmp/chatgpt2api-openapi-dev.json
python3 -m json.tool /tmp/chatgpt2api-openapi-dev.json > /dev/null
```

当前业务 OpenAPI 包含 77 个路径、91 个 HTTP 操作；不包含隐藏的静态/资源辅助路由和自动文档入口。新增/删除路由后应重新统计并同步第 13 节。人工请求解析、`extra=allow`、无 `response_model` 的接口，需要额外核对 handler 和调用样例。

### 10.3 发布与回滚

1. 核对实际运行镜像、对应源码、配置和挂载；保留与变更无关的数据及工作区修改。
2. 在候选构建中完成受影响回归；前端变更验证对应静态产物，依赖变更验证实际安装环境。
3. 检查在途任务及连接，按批准的发布范围处理；记录可回退镜像与配置兼容条件。
4. 发布后检查健康、鉴权、管理入口及受影响业务路径；真实生成验证需确认最终文件可下载且有效。
5. 区分“容器已运行”“API 可访问”“任务成功”“最终产物已交付”，按实际证据报告结果。

### 10.4 排障顺序

先记录入口、任务/请求 ID、时间、模型、传输模式、所选账号引用、会话 ID和最终错误，再定位阶段。`/api/logs?type=call` 用于调用日志筛选；接口列表有数量限制，时间窗统计需要检查相应轮转文件，不能将页面最近记录当成全部调用。

对于生图，按输入解析 → 选号/并发 → 上传 → 准备/握手 → 提交 → 上游生成 → 原会话确认 → 下载 → 客户端交付排查。限额、生成尚未完成、缺失工具证据、下载失败是不同原因。`ImageDeliveryTraceMiddleware` 的下游传输记录也不能证明用户已经打开图片。

<a id="boundaries"></a>
## 11. 当前边界与专项参考

- 本文基于测试站最新源码发布副本。跨站归属与图片管理关闭交付已在两站运行；图像空间清理仍有未部署工作区修复。GitHub 提交、服务器源码和运行镜像需要分别核对，不能把源码上传当作部署。
- 自动接口文档列出结构，但业务描述和响应模型覆盖不完整；最终以适配层和回归样本验证契约。
- 任务队列、后台调度和部分状态为进程内实现，重启和多实例行为有边界。
- 公开 Dockerfile 从锁定依赖构建后端；前端静态资源需要单独构建。网络和平台依赖仍需在目标环境验证。
- 参数接收、模型列出、上游握手成功都不构成业务完成证明；协议变化可能导致已有分支失效。
- 文档中的规范是交付要求；仓库目前没有仅凭这些 Markdown 规则就自动阻止提交的 CI/钩子。执行者仍必须检查正文是否与代码同步。

| 专项资料 | 用途 |
| --- | --- |
| [全局生图模式](global-image-modes.md) | 模式设计和历史验证 |
| [语音生图](voice-image-transport.md) | 语音路径及历史发布/回退记录 |
| [普通会话协议](webimage-conversation.md) | WebImage 协议边界 |
| [2.6 型号验证](webimage26-validation-20261105.md) | 具名型号分流与验证记录 |
| [最终图片输出](final-image-output.md) | 后处理与终末产物说明 |
| [并发与恢复](image-load-control.md) | 工作池、并发和续查背景 |
| [Firefly 号池](firefly-adobe-pool.md) | Adobe 导入、调用和账号差异 |
| [图像空间清理](image-space-cleanup.md) | 扫描、确认、删除与作业接口 |
| [Sub2API 兼容](sub2api-compat.md) | 外部账号接口兼容背景 |
| [Session 导入](session-import-sync-20261015.md) | 网页会话导入背景 |

上述资料可能包含历史版本、已撤回行为或过时部署状态。当前功能先查本文，再定位源码；发现不一致时应核实并更新本文，而不是直接套用历史操作步骤。

<a id="maintenance"></a>
## 12. 模块变更与文档同步流程

### 12.1 必须同步的内容

| 变更类型 | 本文必须更新的位置 |
| --- | --- |
| 新增/删除/拆分模块 | 能力表、目录/架构、模块表、调用链及维护记录 |
| 修改已有业务或修复缺陷 | 对应流程、异常和边界、验证入口及维护记录 |
| 新增或修改接口 | 完整接口清单、权限、请求/响应、错误、示例和接口计数 |
| 修改配置/默认值 | 优先级、配置表、保存/生效方式及开发说明 |
| 修改任务/存储/恢复 | 状态、幂等、重启/迁移、并发、数据位置及恢复边界 |
| 修改前端 | 页面职责、API 类型/状态、构建发布和用户路径验证 |
| 修改依赖/部署 | 环境要求、实际安装/镜像构建方式、验证及回滚约束 |
| 仅内部重构 | 新实现位置和验证依据，明确对外行为是否保持不变 |

### 12.2 同一次交付的完成条件

1. 开始前阅读相关章节，确认现有接口、数据和运行状态。
2. 实现时维护模块边界；新增接口遵循已有鉴权、校验、日志和错误包装方式。
3. 更新受影响的本文正文及相关图表、示例、路径和符号；不能只在文末写“已更新”。
4. 更新“最近维护”和第 15 节，记录模块、变化、章节与验证结果。
5. 对照代码差异逐项检查，执行最小充分验证并明确未验证范围。
6. 交付说明列出本文更新位置；文档未同步则任务不得视为完成。

新增模块至少应在本文中回答：解决什么问题、入口在哪里、依赖谁、谁调用它、接受/返回什么、谁能访问、状态存在哪里、失败和重启如何处理、如何验证、现有哪些边界。

本文件是持续更新的统一入口。专项设计可链接进来；不要复制出另一份独立维护的“最新功能文档”。

<a id="routes"></a>
## 13. 完整接口清单

下表记录当前路由装配中的 91 个 OpenAPI 操作。`登录` 表示管理员或普通用户密钥；`管理员` 表示必须通过角色检查；`公开` 表示路由未要求访问密钥。输入列引用源码请求模型或显式参数，管理模型字段见第 14 节。输入为 `—` 的接口仍可能读取认证头或请求地址，不代表不做身份检查。路径沿用源码声明，`{file_path:path}` 中的 `:path` 是 FastAPI 转换器；OpenAPI 中显示为 `{file_path}`，客户端不发送 `:path`。


### 13.1 AI 与文件接口

源码：[api/ai.py](../api/ai.py)。

| 方法 | 路径 | 权限 | 输入 | 功能 | 实现 |
| --- | --- | --- | --- | --- | --- |
| `GET` | `/v1/models` | 登录 | — | 查询可用模型入口 | [`list_models:87`](../api/ai.py) |
| `POST` | `/v1/images/generations` | 登录 | body: ImageGenerationRequest | 同步/流式文生图 | [`generate_images:95`](../api/ai.py) |
| `POST` | `/v1/images/edits` | 登录 | JSON / multipart，见 5.2 | 同步/流式图生图 | [`edit_images:111`](../api/ai.py) |
| `POST` | `/v1/chat/completions` | 登录 | body: ChatCompletionRequest | Chat 补全或图片兼容分支 | [`create_chat_completion:132`](../api/ai.py) |
| `POST` | `/v1/responses` | 登录 | body: ResponseCreateRequest | Responses 文本或图片兼容分支 | [`create_response:150`](../api/ai.py) |
| `POST` | `/v1/messages` | 登录 | body: AnthropicMessageRequest；x_api_key: str \| None；anthropic_version: str \| None | Messages 协议兼容 | [`create_message:168`](../api/ai.py) |
| `POST` | `/v1/search` | 登录 | body: SearchRequest | 搜索 | [`search:183`](../api/ai.py) |
| `GET` | `/v1/editable-file-tasks` | 登录 | ids: str | 查询当前所有者文件任务 | [`list_editable_file_tasks:190`](../api/ai.py) |
| `GET` | `/files/{file_path:path}` | 公开 | file_path: str | 公开下载导出结果，校验目录边界 | [`download_editable_file:196`](../api/ai.py) |
| `POST` | `/v1/ppt/generations` | 登录 | body: EditableFileTaskRequest | 创建 PPT 任务 | [`create_ppt_task:204`](../api/ai.py) |
| `POST` | `/v1/psd/generations` | 登录 | body: EditableFileTaskRequest | 创建 PSD 任务 | [`create_psd_task:217`](../api/ai.py) |


### 13.2 图片任务

源码：[api/image_tasks.py](../api/image_tasks.py)。

| 方法 | 路径 | 权限 | 输入 | 功能 | 实现 |
| --- | --- | --- | --- | --- | --- |
| `GET` | `/api/image-tasks` | 登录 | ids: str | 查询当前所有者图片任务 | [`list_image_tasks:44`](../api/image_tasks.py) |
| `POST` | `/api/image-tasks/generations` | 登录 | body: ImageGenerationTaskRequest | 创建异步文生图任务 | [`create_generation_task:52`](../api/image_tasks.py) |
| `POST` | `/api/image-tasks/edits` | 登录 | JSON / multipart，见 5.2 | 创建异步编辑任务 | [`create_edit_task:76`](../api/image_tasks.py) |
| `POST` | `/api/image-tasks/{task_id}/resume-poll` | 登录 | task_id: str；body: ResumePollRequest | 只读续查原会话 | [`resume_image_poll:110`](../api/image_tasks.py) |


### 13.3 账号、密钥与外部来源

源码：[api/accounts.py](../api/accounts.py)。

| 方法 | 路径 | 权限 | 输入 | 功能 | 实现 |
| --- | --- | --- | --- | --- | --- |
| `GET` | `/api/auth/users` | 管理员 | — | 列出普通用户密钥元数据 | [`list_user_keys:231`](../api/accounts.py) |
| `POST` | `/api/auth/users` | 管理员 | body: UserKeyCreateRequest | 创建普通用户密钥，原始值仅本次返回 | [`create_user_key:236`](../api/accounts.py) |
| `POST` | `/api/auth/users/{key_id}` | 管理员 | key_id: str；body: UserKeyUpdateRequest | 修改名称、启用状态或替换密钥 | [`update_user_key:245`](../api/accounts.py) |
| `DELETE` | `/api/auth/users/{key_id}` | 管理员 | key_id: str | 删除普通用户密钥 | [`delete_user_key:271`](../api/accounts.py) |
| `GET` | `/api/accounts` | 管理员 | — | 列出账号池 | [`get_accounts:278`](../api/accounts.py) |
| `POST` | `/api/accounts` | 管理员 | body: AccountCreateRequest | 导入账号并刷新资料 | [`create_accounts:283`](../api/accounts.py) |
| `DELETE` | `/api/accounts` | 管理员 | body: AccountDeleteRequest | 删除选中账号 | [`delete_accounts:313`](../api/accounts.py) |
| `POST` | `/api/accounts/refresh` | 管理员 | body: AccountRefreshRequest | 启动账号刷新，返回 progress_id | [`refresh_accounts:321`](../api/accounts.py) |
| `GET` | `/api/accounts/refresh/progress/{progress_id}` | 管理员 | progress_id: str | 查询刷新进度 | [`get_refresh_progress:342`](../api/accounts.py) |
| `POST` | `/api/accounts/re-login` | 管理员 | body: AccountRefreshRequest | 启动密码重新登录 | [`re_login_accounts:350`](../api/accounts.py) |
| `GET` | `/api/accounts/re-login/progress/{progress_id}` | 管理员 | progress_id: str | 查询重新登录进度 | [`get_relogin_progress:370`](../api/accounts.py) |
| `POST` | `/api/accounts/export` | 管理员 | body: AccountExportRequest | 导出选中账号 JSON 或 ZIP | [`export_accounts:378`](../api/accounts.py) |
| `POST` | `/api/accounts/update` | 管理员 | body: AccountUpdateRequest | 修改账号属性 | [`update_account:405`](../api/accounts.py) |
| `POST` | `/api/accounts/oauth/start` | 管理员 | body: OAuthLoginStartRequest | 创建 OAuth 登录会话 | [`start_oauth_login:422`](../api/accounts.py) |
| `POST` | `/api/accounts/oauth/finish` | 管理员 | body: OAuthLoginFinishRequest | 处理 OAuth 回调并导入 | [`finish_oauth_login:434`](../api/accounts.py) |
| `GET` | `/api/accounts/firefly` | 管理员 | — | 列出 Firefly 账号、统计及型号 | [`list_firefly_accounts:471`](../api/accounts.py) |
| `POST` | `/api/accounts/firefly/import` | 管理员 | body: FireflyImportRequest | 导入 Firefly 账号 | [`import_firefly_accounts:481`](../api/accounts.py) |
| `POST` | `/api/accounts/firefly/update` | 管理员 | body: FireflyUpdateRequest | 更新 Firefly 账号 | [`update_firefly_account:496`](../api/accounts.py) |
| `GET` | `/api/cpa/pools` | 管理员 | — | 列出 CPA 连接 | [`list_cpa_pools:531`](../api/accounts.py) |
| `POST` | `/api/cpa/pools` | 管理员 | body: CPAPoolCreateRequest | 创建 CPA 连接 | [`create_cpa_pool:536`](../api/accounts.py) |
| `POST` | `/api/cpa/pools/{pool_id}` | 管理员 | pool_id: str；body: CPAPoolUpdateRequest | 更新 CPA 连接 | [`update_cpa_pool:546`](../api/accounts.py) |
| `DELETE` | `/api/cpa/pools/{pool_id}` | 管理员 | pool_id: str | 删除 CPA 连接 | [`delete_cpa_pool:554`](../api/accounts.py) |
| `GET` | `/api/cpa/pools/{pool_id}/files` | 管理员 | pool_id: str | 读取远端可导入文件 | [`cpa_pool_files:561`](../api/accounts.py) |
| `POST` | `/api/cpa/pools/{pool_id}/import` | 管理员 | pool_id: str；body: CPAImportRequest | 启动选中文件导入 | [`cpa_pool_import:569`](../api/accounts.py) |
| `GET` | `/api/cpa/pools/{pool_id}/import` | 管理员 | pool_id: str | 读取导入状态 | [`cpa_pool_import_progress:581`](../api/accounts.py) |
| `GET` | `/api/sub2api/servers` | 管理员 | — | 列出 Sub2API 连接 | [`list_sub2api_servers:589`](../api/accounts.py) |
| `POST` | `/api/sub2api/servers` | 管理员 | body: Sub2APIServerCreateRequest | 创建 Sub2API 连接 | [`create_sub2api_server:594`](../api/accounts.py) |
| `POST` | `/api/sub2api/servers/{server_id}` | 管理员 | server_id: str；body: Sub2APIServerUpdateRequest | 修改 Sub2API 连接 | [`update_sub2api_server:609`](../api/accounts.py) |
| `DELETE` | `/api/sub2api/servers/{server_id}` | 管理员 | server_id: str | 删除 Sub2API 连接 | [`delete_sub2api_server:620`](../api/accounts.py) |
| `POST` | `/api/sub2api/servers/{server_id}/sync` | 管理员 | server_id: str | 同步该来源的已管理账号 | [`sync_sub2api_server:627`](../api/accounts.py) |
| `POST` | `/api/sub2api/servers/{server_id}/login-2fa` | 管理员 | server_id: str；body: Sub2APILogin2FARequest | 完成远端登录二次验证 | [`complete_sub2api_login_2fa:638`](../api/accounts.py) |
| `GET` | `/api/sub2api/servers/{server_id}/groups` | 管理员 | server_id: str | 读取远端分组 | [`sub2api_server_groups:653`](../api/accounts.py) |
| `GET` | `/api/sub2api/servers/{server_id}/accounts` | 管理员 | server_id: str | 读取远端账号 | [`sub2api_server_accounts:665`](../api/accounts.py) |
| `POST` | `/api/sub2api/servers/{server_id}/import` | 管理员 | server_id: str；body: Sub2APIImportRequest | 启动选中账号导入 | [`sub2api_server_import:677`](../api/accounts.py) |
| `GET` | `/api/sub2api/servers/{server_id}/import` | 管理员 | server_id: str | 查询导入进度 | [`sub2api_server_import_progress:696`](../api/accounts.py) |


### 13.4 账号批量操作

源码：[api/account_operations.py](../api/account_operations.py)。

| 方法 | 路径 | 权限 | 输入 | 功能 | 实现 |
| --- | --- | --- | --- | --- | --- |
| `GET` | `/api/accounts/operations` | 管理员 | — | 可操作账号列表 | [`choices:24`](../api/account_operations.py) |
| `POST` | `/api/accounts/operations/preferences` | 管理员 | body: Preferences | 保存账号清理/刷新偏好 | [`preferences:29`](../api/account_operations.py) |
| `POST` | `/api/accounts/operations/refresh` | 管理员 | body: Selection | 启动账号刷新作业；受理状态 202 | [`refresh:38`](../api/account_operations.py) |
| `GET` | `/api/accounts/operations/jobs/{job_id}` | 管理员 | job_id: JobRef | 查询账号作业进度 | [`status:46`](../api/account_operations.py) |


### 13.5 上游图像空间

源码：[api/image_space.py](../api/image_space.py)。

| 方法 | 路径 | 权限 | 输入 | 功能 | 实现 |
| --- | --- | --- | --- | --- | --- |
| `GET` | `/api/accounts/image-space/accounts` | 管理员 | — | 列出可扫描图像空间的账号 | [`choices:36`](../api/image_space.py) |
| `POST` | `/api/accounts/image-space/preview` | 管理员 | body: PreviewRequest | 启动上游图像空间预览作业；受理状态 202 | [`preview:41`](../api/image_space.py) |
| `GET` | `/api/accounts/image-space/jobs/{job_id}` | 管理员 | job_id: JobId | 读取清理作业状态 | [`progress:50`](../api/image_space.py) |
| `POST` | `/api/accounts/image-space/jobs/{job_id}/execute` | 管理员 | job_id: JobId；body: ExecuteRequest | 按预览快照确认执行清理；受理状态 202 | [`execute:58`](../api/image_space.py) |


### 13.6 系统与图片管理

源码：[api/system.py](../api/system.py)。

| 方法 | 路径 | 权限 | 输入 | 功能 | 实现 |
| --- | --- | --- | --- | --- | --- |
| `POST` | `/auth/login` | 登录 | — | 验证 Bearer 密钥并返回身份 | [`login:70`](../api/system.py) |
| `GET` | `/version` | 公开 | — | 查询应用版本 | [`get_version:81`](../api/system.py) |
| `GET` | `/api/settings` | 管理员 | — | 读取配置 | [`get_settings:85`](../api/system.py) |
| `GET` | `/api/third-party-apps` | 登录 | — | 读取第三方应用入口 | [`get_third_party_apps:90`](../api/system.py) |
| `POST` | `/api/settings` | 管理员 | 顶层配置对象，见 6.1 | 合并保存顶层配置 | [`save_settings:95`](../api/system.py) |
| `GET` | `/api/images` | 管理员 | start_date: str；end_date: str | 按日期列出图片 | [`get_images:103`](../api/system.py) |
| `GET` | `/api/images/management` | 管理员 | — | 读取图片管理开关 | [`get_image_management:108`](../api/system.py) |
| `POST` | `/api/images/management` | 管理员 | body: ImageManagementUpdateRequest | 更新图片管理开关 | [`update_image_management:113`](../api/system.py) |
| `POST` | `/api/images/delete` | 管理员 | body: ImageDeleteRequest | 删除选中/匹配图片 | [`delete_images_endpoint:130`](../api/system.py) |
| `POST` | `/api/images/download` | 管理员 | body: ImageDownloadRequest | 打包下载选中图片 | [`download_images_endpoint:135`](../api/system.py) |
| `GET` | `/api/images/download/{image_path:path}` | 管理员 | image_path: str | 下载单张图片 | [`download_single_image_endpoint:145`](../api/system.py) |
| `GET` | `/api/logs` | 管理员 | type: str；start_date: str；end_date: str | 按类型和日期读取日志 | [`get_logs:150`](../api/system.py) |
| `POST` | `/api/logs/delete` | 管理员 | body: LogDeleteRequest | 删除选中日志 | [`delete_logs:162`](../api/system.py) |
| `POST` | `/api/proxy/test` | 管理员 | body: ProxyTestRequest | 测试代理 | [`test_proxy_endpoint:167`](../api/system.py) |
| `GET` | `/api/proxy/runtime` | 管理员 | — | 读取代理运行设置和状态 | [`get_proxy_runtime_endpoint:172`](../api/system.py) |
| `POST` | `/api/proxy/runtime` | 管理员 | 顶层配置对象，见 6.1 | 保存代理运行设置 | [`save_proxy_runtime_endpoint:180`](../api/system.py) |
| `POST` | `/api/proxy/clearance/test` | 管理员 | body: ClearanceTestRequest | 测试 clearance | [`test_proxy_clearance_endpoint:192`](../api/system.py) |
| `GET` | `/api/storage/info` | 管理员 | — | 存储后端信息与健康 | [`get_storage_info:197`](../api/system.py) |
| `POST` | `/api/backup/test` | 管理员 | — | 测试备份远端连接 | [`test_backup_connection:206`](../api/system.py) |
| `POST` | `/api/image-storage/test` | 管理员 | — | 测试图片 WebDAV | [`test_image_storage_endpoint:214`](../api/system.py) |
| `POST` | `/api/image-storage/sync` | 管理员 | — | 同步图片存储 | [`sync_image_storage_endpoint:219`](../api/system.py) |
| `GET` | `/api/backups` | 管理员 | — | 列出备份、设置和状态 | [`get_backups:227`](../api/system.py) |
| `POST` | `/api/backups/run` | 管理员 | — | 执行备份 | [`run_backup_endpoint:239`](../api/system.py) |
| `POST` | `/api/backups/delete` | 管理员 | body: BackupDeleteRequest | 删除选中备份对象 | [`delete_backup_endpoint:247`](../api/system.py) |
| `GET` | `/api/backups/detail` | 管理员 | key: str | 查看备份详情 | [`get_backup_detail:256`](../api/system.py) |
| `GET` | `/api/backups/download` | 管理员 | key: str | 下载备份 | [`download_backup_endpoint:264`](../api/system.py) |
| `GET` | `/api/images/tags` | 管理员 | — | 列出标签 | [`list_image_tags:284`](../api/system.py) |
| `POST` | `/api/images/tags` | 管理员 | body: ImageTagsRequest | 设置图片标签 | [`update_image_tags:289`](../api/system.py) |
| `DELETE` | `/api/images/tags/{tag}` | 管理员 | tag: str | 删除标签关联 | [`delete_image_tag:298`](../api/system.py) |
| `GET` | `/api/images/storage` | 管理员 | — | 图片存储统计 | [`get_image_storage:304`](../api/system.py) |
| `POST` | `/api/images/storage/compress` | 管理员 | — | 压缩图片 | [`compress_all_images:309`](../api/system.py) |
| `POST` | `/api/images/storage/cleanup-to-target` | 管理员 | target_free_mb: int；dry_run: bool | 按目标空间清理，支持 dry_run | [`cleanup_to_target:314`](../api/system.py) |
| `GET` | `/health` | 公开 | format: str | 健康 JSON 或 HTML | [`health_dashboard:323`](../api/system.py) |


### 13.7 自动文档与辅助公开路由

以下不计入上述 91 个 OpenAPI 操作。页面路由公开不代表其调用的管理 API 公开。

| 方法 | 路径 | 行为 |
| --- | --- | --- |
| GET | `/docs`、`/redoc`、`/openapi.json` | FastAPI 自动文档及 schema |
| GET | `/images/{image_path:path}`、`/image-thumbnails/{image_path:path}` | 图片与缩略图公开读取 |
| GET | `/firefly-import` | 导入辅助页面；管理 API 仍要求管理员 |
| GET | `/accounts/image-space` | 重定向到账号页面的图像清理入口 |
| GET | `/account-image-space.js`、`/account-image-cleanup.js`、`/image-transport-settings.js` | 页面扩展脚本 |
| GET / HEAD | `/{full_path:path}` | 静态页面/资源与 SPA 回退；`/api/` 未知路径返回 404 |

<a id="schemas"></a>
## 14. 管理请求模型速查

字段类型、默认值和 `Field` 限制摘自当前源码，敏感字段仅列名称。`None` 通常表示更新时未提供该字段，但最终更新行为仍应检查 handler；不要把含凭据的请求或导出响应写入日志。

`Preferences` 继承 `Selection`，因此也必须提供选中账号的 `account_ids`。`AccountRef` 是 64 位小写十六进制引用，`JobRef` / `JobId` 是 32 位小写十六进制作业 ID。`PreviewRequest` 要求“非空选中账号列表”和 `all_accounts=true` 二选一，不能同时指定或都不指定。`SettingsUpdateRequest` 使用 `extra="allow"` 接收顶层配置，具体校验由 `ConfigStore.update` 完成。

### api/accounts.py

| 请求模型 | 字段及源码声明 |
| --- | --- |
| [`UserKeyCreateRequest:44`](../api/accounts.py) | `name: str = ""` |
| [`UserKeyUpdateRequest:48`](../api/accounts.py) | `name: str \| None = None`<br>`enabled: bool \| None = None`<br>`key: str \| None = None` |
| [`AccountCreateRequest:54`](../api/accounts.py) | `tokens: list[str] = Field(default_factory=list)`<br>`accounts: list[dict[str, Any]] = Field(default_factory=list)` |
| [`AccountDeleteRequest:59`](../api/accounts.py) | `tokens: list[str] = Field(default_factory=list)` |
| [`AccountRefreshRequest:63`](../api/accounts.py) | `access_tokens: list[str] = Field(default_factory=list)` |
| [`AccountExportRequest:67`](../api/accounts.py) | `access_tokens: list[str] = Field(default_factory=list)`<br>`format: Literal["json", "zip"] = "json"` |
| [`AccountUpdateRequest:72`](../api/accounts.py) | `image_priority: StrictInt \| None = Field(default=None, ge=0, le=1000000)`<br>`image_priority_mode: Literal["auto", "manual"] \| None = None`<br>`access_token: str = ""`<br>`type: str \| None = None`<br>`status: str \| None = None`<br>`quota: int \| None = None`<br>`proxy: str \| None = None` |
| [`CPAPoolCreateRequest:89`](../api/accounts.py) | `name: str = ""`<br>`base_url: str = ""`<br>`secret_key: str = ""` |
| [`CPAPoolUpdateRequest:95`](../api/accounts.py) | `name: str \| None = None`<br>`base_url: str \| None = None`<br>`secret_key: str \| None = None` |
| [`CPAImportRequest:101`](../api/accounts.py) | `names: list[str] = Field(default_factory=list)` |
| [`Sub2APIServerCreateRequest:105`](../api/accounts.py) | `name: str = ""`<br>`base_url: str = ""`<br>`email: str = ""`<br>`password: str = ""`<br>`api_key: str = ""`<br>`group_id: str = ""`<br>`totp_secret: str = Field(default="", max_length=2048, repr=False)`<br>`auto_sync_enabled: bool = False`<br>`sync_interval_minutes: int = Field(default=5, ge=1, le=1440)` |
| [`Sub2APIServerUpdateRequest:117`](../api/accounts.py) | `name: str \| None = None`<br>`base_url: str \| None = None`<br>`email: str \| None = None`<br>`password: str \| None = None`<br>`api_key: str \| None = None`<br>`group_id: str \| None = None`<br>`totp_secret: str \| None = Field(default=None, max_length=2048, repr=False)`<br>`clear_totp_secret: bool = False`<br>`auto_sync_enabled: bool \| None = None`<br>`sync_interval_minutes: int \| None = Field(default=None, ge=1, le=1440)` |
| [`Sub2APIImportRequest:130`](../api/accounts.py) | `account_ids: list[str] = Field(default_factory=list, max_length=1000)`<br>`step_up_code: str = Field(default="", max_length=6)` |
| [`Sub2APILogin2FARequest:135`](../api/accounts.py) | `totp_code: str = Field(min_length=6, max_length=6, pattern=r"^\d{6}$")` |
| [`FireflyAccountItem:139`](../api/accounts.py) | `access_token: str = ""`<br>`device_token: str = ""`<br>`device_id: str = ""`<br>`session_cookies: str = ""`<br>`arp_session_id: str = ""`<br>`client_id: str = ""`<br>`email: str = ""`<br>`proxy: str = ""`<br>`quota: int \| None = None` |
| [`FireflyImportRequest:155`](../api/accounts.py) | `accounts: list[FireflyAccountItem] = Field(default_factory=list, max_length=200)` |
| [`FireflyUpdateRequest:159`](../api/accounts.py) | `access_token: str = ""`<br>`arp_session_id: str \| None = None`<br>`device_token: str \| None = None`<br>`session_cookies: str \| None = None`<br>`device_id: str \| None = None`<br>`client_id: str \| None = None`<br>`proxy: str \| None = None`<br>`status: str \| None = None`<br>`quota: int \| None = None` |
| [`OAuthLoginStartRequest:172`](../api/accounts.py) | `email_hint: str = ""` |
| [`OAuthLoginFinishRequest:177`](../api/accounts.py) | `session_id: str = ""`<br>`callback: str = ""` |

### api/system.py

| 请求模型 | 字段及源码声明 |
| --- | --- |
| [`SettingsUpdateRequest:30`](../api/system.py) | 允许额外顶层字段，见第 6 节。 |
| [`ProxyTestRequest:34`](../api/system.py) | `url: str = ''` |
| [`ClearanceTestRequest:38`](../api/system.py) | `target_url: str = 'https://chatgpt.com'` |
| [`ImageDeleteRequest:42`](../api/system.py) | `paths: list[str] = []`<br>`start_date: str = ''`<br>`end_date: str = ''`<br>`all_matching: bool = False` |
| [`ImageDownloadRequest:48`](../api/system.py) | `paths: list[str]` |
| [`ImageTagsRequest:51`](../api/system.py) | `path: str`<br>`tags: list[str]` |
| [`ImageManagementUpdateRequest:56`](../api/system.py) | `enabled: bool` |
| [`LogDeleteRequest:60`](../api/system.py) | `ids: list[str] = []` |
| [`BackupDeleteRequest:62`](../api/system.py) | `key: str = ''` |

### api/image_tasks.py

| 请求模型 | 字段及源码声明 |
| --- | --- |
| [`ImageGenerationTaskRequest:16`](../api/image_tasks.py) | `client_task_id: str = Field(..., min_length=1)`<br>`prompt: str = Field(..., min_length=1)`<br>`model: str = 'gpt-image-2'`<br>`size: str \| None = None`<br>`quality: str = 'auto'` |
| [`ResumePollRequest:24`](../api/image_tasks.py) | `extra_timeout_secs: float = Field(default=30.0, ge=5.0, le=120.0)` |

### api/account_operations.py

| 请求模型 | 字段及源码声明 |
| --- | --- |
| [`Selection:11`](../api/account_operations.py) | `account_ids: list[AccountRef] = Field(min_length=1, max_length=20)` |
| [`Preferences:15`](../api/account_operations.py) | `image_cleanup_enabled: StrictBool \| None = None`<br>`auto_refresh_token: StrictBool \| None = None` |

### api/image_space.py

| 请求模型 | 字段及源码声明 |
| --- | --- |
| [`PreviewRequest:17`](../api/image_space.py) | `account_ids: list[AccountRef] = Field(default_factory=list, max_length=1000)`<br>`all_accounts: StrictBool = False` |
| [`ExecuteRequest:28`](../api/image_space.py) | `confirm: Literal[True]` |

<a id="history"></a>
## 15. 维护记录

后续每次模块变更同时修改正文并在表头下新增记录。验证结果必须说明实际执行内容，不能把计划中的测试写成已通过。

| 日期（北京时间） | 模块/变更 | 同步章节 | 验证与边界 |
| --- | --- | --- | --- |
| 2026-12-07 | 补齐跨站账号归属后端、角色配置、调度/刷新/文件及清理阻断和前端归属展示；同步测试站最新源码 | 3、4.8、6.3、10、11、15；README 与专项说明 | 223 项后端定向回归通过；前端源码与同会话刚通过的 77 项测试版本哈希一致，复用该验证。源码一致性、Python AST、OpenAPI、敏感值、文档及 Compose 检查通过；仅推送源码，未重新部署或发起真实上游生成。 |
| 2026-12-07 | 将测试站最新源码同步到 GitHub main：账号优先级与额度账本、预检和 JSON 锁争用、限流恢复与终态交付、临时图片交付及图像空间修复；保留公开构建与文档脱敏 | 3、4.3–4.7、7、10、11、14、15；README | 191 项 Python 定向回归、77 项前端测试通过；207 个 Python 文件 AST、91 项接口、源码一致性、敏感信息、文档链接/命令与 Compose 检查通过。仅发布源码，未更新线上实例；未执行完整镜像重建或真实上游生图。 |
| 2026-12-07 | 整理 GitHub 发布副本：同步当前应用与前端源码、统一开发文档及维护规范；公开构建配置和历史文档脱敏 | 9.3、11、15；README、AGENTS | 44 项 Python 定向回归通过；150 个 Python 文件 AST、91 项接口、敏感值比对、文档链接、示例命令及 Compose 语法检查通过。旧前端扩展脚本测试 4 通过、3 失败（DOM mock 缺少 hasAttribute、旧 session-import chunk 定位失效），未在本次上传中修复。真实上游生成与完整镜像重建未执行；推送状态以本次交付为准。 |
| 2026-12-07 | 建立统一功能开发文档、README 入口与 AGENTS 同步要求；补充账号迁移不含普通用户密钥的边界 | 全文 | 91 个接口的方法/路径/权限与源码核对；路径转换器规范化后与运行 OpenAPI 一致；本地链接、源码符号、8 段 Bash 示例语法和文档格式检查通过。独立阅读审查覆盖 8 个开发问题。未执行真实生成、部署或完整业务回归。 |
