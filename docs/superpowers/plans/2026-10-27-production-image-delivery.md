# 测试站生产图片交付修复

范围：image.example.com 运行副本及 service.example.com 的 provider 7735。保留主站应用、账号、密钥、数据卷和测试站 100/3 并发。

1. 以线上测试镜像的 services/utils/api 为基线，在隔离工作树新增失败回归；避免本地旧配置覆盖运行版本。
2. 允许观测到的整数 async_status=4 进入后续严格终态校验；继续验证本轮用户、分支、工具成功、最终消息与真实图片产物。未知状态仍拒绝。
3. 仅识别图片工具的已知技术失败前缀，等待本轮 final 完成后及时报错，保留会话 ID，不轮询或重新生成；后来成功的真实产物可正常交付。
4. Caddy 为测试渠道开放 /image-api/v1/* 与 /image-api/images/* 独立直连路径。复制完整图片存储配置后更新 public_base_url，保持网站全局 base_url；复制最新 provider credentials 后仅改 base_url，省略密钥保持远端已有值。
5. 运行关键回归、读取原失败会话验证、构建精确代码覆盖镜像；备份后在无在途任务时部署。通过直连及下游执行真实生图并校验图片内容。核对主站容器和默认路由未变。

取舍：不放宽到任意 async_status；不返回中间图片；不重发失败历史请求；直连路径避免需要更改 DNS 或网站域名。HTTP 返回完成只证明服务端发送，不宣称下游已接收，交付以平台业务日志及真实产物验证为准。

回滚：恢复备份 Caddy、测试镜像/compose 与图片存储 public_base_url；provider 仅恢复原 base_url。不得恢复整个动态数据卷或旧账号配置。

## 已执行与验证

- 北京时间 2026-10-27 02:21 部署测试镜像 `chatgpt2api:example`，运行副本 8 个源码文件逐一比对构建哈希一致；主站容器 ID 与启动时间未变。
- 143 项相关回归通过，新增生产交付回归 30 项、纯 ASGI 传输追踪 10 项、集成 2 项；原会话/工具去重/单次提交/最终产物/连接释放/账号结算均覆盖。
- 两个真实 `async_status=4` 历史失败会话读取原账号原会话，分别 2.485 秒、2.465 秒取回 PNG；1254×1254，SHA256 与修复前审计已验证的原图完全一致。真实生成 POST 均为 0。
- 原技术失败会话 0.919 秒识别为 `image_generation_failed`，保留会话 ID，取图轮询和真实生成 POST 均为 0。
- Caddy 独立路径 `/image-api/v1/*`、`/image-api/images/*` 转发 8089。带正确测试站密钥请求模型列表 200，未授权 401；已有图片下载与源文件哈希一致。主站 `/version` 与 `/voice-test/` 返回 200。
- provider 7735 的 base_url 改为 `https://image.example.com/image-api`；最新 credentials 全量保留后仅替换地址，密钥存在性、协议、模型、组、优先级和并发等逐项校验未变。网站 base_url 保持 `https://image.example.com`，图片存储 public_base_url 改为 `https://image.example.com/image-api/images`。
- 经 service.example.com 管理后台固定 provider 7735 的一次真实生图成功，38.593 秒返回 1254×1254 PNG（1,008,332 字节），验证蓝色中心、白色背景。标记 `delivery-check-99700e704fa1` 对应源站 37.445 秒、排队 0 毫秒，并关联到 HTTP 200 / 1,344,879 字节 / `response_send_completed`。此测试验证渠道往返，不覆盖普通用户分组调度与计费；38.593 秒是本次样本，不能外推全部请求。
- 部署与验证后 308 个账号身份摘要一致，账号/密钥/数据挂载保留，全局并发 100、单账号 3；1.5 CPU / 1 GiB / 256 PIDs 保持，健康状态 healthy、重启计数 0、OOM 0、在途 0。
- 生成日志明确标记 `result_scope=generation`，与 `delivery` 记录共享 call_id；若下游传递合法请求 ID 则一并保存。发送完成只证明 ASGI send 调用结束，不作为下游业务 ACK。

验证边界：扩大检查时，`test_image_url_dedup` 3 失败、`test_native_image_flow` 3 错误、`test_account_quota` 8 失败在未修改的旧运行镜像上完全复现。它们涉及现有运行版本与其他历史测试的差异，不是本次新增回归；本轮没有改这些后端/账号模块，也没有以全量测试通过对外宣称。不存在的 test_image_quota 已从实际命令中排除。

回滚材料与原始验证结果：`/srv/project/backups/production-delivery-20261027`。含运行基线、精确变更补丁、旧配置/Caddy、构建文件、测试输出、原会话恢复证据及下游验证成图。包含运行配置的备份目录仅本机受限访问，不提交 Git。
