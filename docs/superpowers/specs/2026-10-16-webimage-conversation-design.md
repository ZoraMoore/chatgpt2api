# 普通会话接入 WebImage 协议

参考仓库：239573049/WebImage，固定提交 `c414463237e172796a62f82b521410b1023520df`。

目标是将已有 `image_transport=conversation` 接入 WebImage 的图片协议，并保留 `voice` 的原有行为。两者分别拥有上传、模型选择、消息构造与提交入口；账号调度、通用 HTTP、Sentinel 求解和最终图片交付维持现有基础能力。

## 方案与边界

选择新增 `services/webimage_conversation_transport.py`，入口按请求已捕获的模式延迟导入。直接修改原 `_image_generation_payload` 会影响语音的 relay_message，不能采用；整体替换上游项目会引入账号池、代理、配置和存储变动，也不采用。

普通会话执行：参考图 files 创建/PUT/uploaded → 首页与 Sentinel prepare/finalize → f/conversation/prepare → 单次 f/conversation SSE → 现有终态交付。采用 `picture_v2`、`auto`、WebImage 附件格式和 SSE 请求头，移除 Codex Browser 的专用请求字段。两个已有公开别名 gpt-image-2 / gpt-image-2.5 均使用 auto；这是本项目兼容层，不宣称上游图片工具版本。保留本地出口时区和已验证的 Sentinel 求解，避免新增外部求解服务依赖。

语音保留原 `_upload_image`、`_image_generation_payload`、`_image_model_slug` 和 WebRTC 生命周期。普通模块禁止导入语音实现、创建实时连接或使用语音快照。两种模式不互相回退；普通生成一旦尝试提交，即使连接报错也不自动换账号重发。每次请求及 n 张中的每一张使用新会话。续轮询仍只读原账号原会话。

不移植 WebImage 的全 POST 重试、上传失败整段重试、最近会话猜测等行为。保留有界超时、文件传输的幂等重试、输入校验与脱敏日志。

## 验收

离线记录完整 HTTP 序列，验证 prepare/generation 的模型、picture_v2、附件、conduit、无语音和 Codex 字段；测试两种模式并发、后台切换、失败无回退和单次提交。验证有效图片字节及现有终态交付；分别标注离线测试与真实上游结果。使用运行镜像依赖、隔离配置和数据，先生成可审查结果，再决定生产切换。
