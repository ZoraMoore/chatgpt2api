# 全局生图模式 Implementation Plan

> **For agentic workers:** Implement this plan directly, task-by-task, in the current session. No separate execution sub-skill is required. Steps use checkbox (`- [x]`) syntax for tracking.

**Goal:** 在 api.example.com 后台全局选择语音或普通会话，覆盖文生图与图生图。

**Architecture:** 配置持久化全局默认，入口捕获内部 `_image_transport`，请求对象和后端实例固定模式。复用两条现存生成路径，独立 UI 控件桥接现有设置 store。

**Tech Stack:** Python/FastAPI、unittest、静态 JavaScript、Docker Compose。

## 1. 配置和入口（root）

- [x] 新增 `tests/test_image_transport_config.py`，验证默认、两枚举、非法输入、失败保存不切换、重建 ConfigStore 读回；先运行失败，再实现。
- [x] 修改 `services/config.py`，增加以下属性并在 get 中返回；update 在保存前校验，仅保存成功后替换 self.data。

```python
@property
def image_transport(self) -> str:
    value = self.data.get("image_transport")
    if value in ("voice", "conversation"):
        return value
    return "voice" if os.getenv("CHATGPT2API_IMAGE_TRANSPORT", "").strip().lower() == "voice" else "conversation"
```

- [x] API 入口在 require_identity 后记录模式，服务端覆盖内部字段：`payload["_image_transport"] = config.image_transport`。异步任务在 `_submit` 捕获模式、保存于任务，并让原 handler 接收内部值；现有任务续轮询不重发。
- [x] 测试覆盖 API 不接受用户覆盖全局模式、异步队列切换期间保持原模式、同 ID 幂等提交保留原任务。

## 2. 生成路由（backend agent）

- [x] 在 `tests/test_image_transport_routing.py` 先覆盖两个分支、混合并发、参考图和模式快照，再修改相关协议模块。
- [x] 请求字段使用 `image_transport: str = field(default_factory=lambda: config.image_transport)`；创建后端后执行 `backend.image_transport = request.image_transport`。后端初始化也捕获默认，以支持直接调用。图片分支只检查实例值。
- [x] 各图片协议构造请求时使用 `image_transport=body.get("_image_transport") or config.image_transport`。失败不跨模式重试。

## 3. 后台控件（UI agent）

- [x] Node 测试先覆盖事件桥接与枚举交互，再实现 `web/image-transport-settings.js` 和两个设置 store chunk 的最小桥接。
- [x] root 在 `api/app.py#extended_page` 注入控件脚本；保留原鉴权和统一保存流程。修改的 chunk 用新文件名并同步引用。
- [x] 在模拟配置 API 的浏览器环境验证选项、保存、刷新读回、客户端导航及未加载状态。

## 4. 集成与发布（root）

- [x] 以当前运行镜像为 FROM，只 COPY 已审查的修改文件；运行新增测试与 voice/final-image/execution/backpressure 回归。
- [x] 隔离账号与配置执行两种模式文生图/图生图，记录真实 HTTP 路径；无重复 POST/relay，未产图如实记失败。
- [x] 部署前保存回退标签、检查在途任务；只重建主站，配置挂载改为可写，保留其余挂载和环境变量。
- [x] 验证同身份账号、密钥、配置、工作池保留；公网验证、检查连接关闭，记录结果并最终保留 voice。

测试命令以发布镜像依赖运行，使用 `--network none` 与临时认证值；不在真实数据卷上运行测试。工作树为 `/tmp/chatgpt2api-validation/worktree`，与生产源码隔离。
