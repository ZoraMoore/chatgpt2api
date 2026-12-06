# WebImage 2.6 兼容验证记录

上游版本：239573049/WebImage@a7c926ced41820af30a1d22ca5c79096f0a36d92。
新增型号提交：d0e0519b9982c23d5cc4641eef0d60fb17cf17fd。

## 最终行为

- 新增 gpt-image-2.6-sunburst、gpt-image-2.6-flare，型号原样透传。
- 两个新型号在两站固定走 WebImage 普通会话，旧型号沿用各站原模式。
- 模型目录、图片生成/编辑、Chat Completions、Responses 和后台任务使用同一选择逻辑。
- 新型号的 prepare 与生成请求使用 client-created-root、success 和 markdown 序列化字段。
- 上游实测对新型号返回 HTTP 200、status=ok、显式 conduit_token=null。
  仅此组合允许省略 conduit 请求头；其他非法令牌和旧型号仍严格拒绝。
- 生成 POST 发送后不重放，不自动降级为 auto 或切换语音会话。
- 保留原有语音断线恢复、终态图片确认、无图快速失败及下载恢复。

## 验证

211 项回归通过，使用隔离容器及关闭网络的协议/故障注入测试。
旧同步流夹具先在旧镜像复现失败，再调整为现有异步会话夹具，未修改应用流实现。

| 站点 | 型号 | 请求类型 | 耗时 | 结果 |
| --- | --- | --- | --- | --- |
| image.example.com | gpt-image-2.6-sunburst | 文生图 | 19.05 秒 | HTTP 200，PNG 1536×1024 |
| image.example.com | gpt-image-2.6-flare | 文生图 | 24.63 秒 | HTTP 200，PNG 1536×1024 |
| api.example.com | gpt-image-2.6-sunburst | 文生图 | 43.24 秒 | HTTP 200，PNG 1536×1024 |
| api.example.com | gpt-image-2.6-flare | 带参考图编辑 | 25.08 秒 | HTTP 200，PNG 1536×1024 |

图片经真实接口下载并用 Pillow 校验格式与尺寸。以上为本次单次请求耗时，不构成稳定延迟保证。
最初因严格 conduit 校验失败的准备请求没有发出生成 POST；修正后成功生成四张验证图片。

两站公开健康、版本、登录页及受保护模型目录通过。
两个新增型号与旧型号均在模型目录可见；测试站经主域名 image-api 路径也可访问。
两站运行同一不可变镜像，应用文件哈希一致并与工作区对应源码一致。

## 部署及数据保留

镜像：local/security/chatgpt2api:image26-r2-20261105

摘要：sha256:EXAMPLE_IMAGE_DIGEST

先测试站、后主站，采用无限宽限时间的优雅停止，不强制杀死在途生成。
配置和账号使用不可逆摘要核验，没有创建原始配置或凭据备份。
主站 306 个账号、测试站 271 个账号，配置、鉴权密钥、挂载及资源限制保持。
测试站最终账号身份摘要与本次首次部署前一致；中间运行态的一条摘要变化另有审计记录。
其余 10 个服务的容器、镜像和启动时间保持。

原站点配置保持：主站 voice，测试站 conversation；文生图生成上限 120 秒，
带参考图生成上限 150 秒，单账号并发分别为 1、3。
