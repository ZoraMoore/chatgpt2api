# 账号页 Session JSON 导入同步

2026-10-15 将 `image.example.com/accounts/` 的会话导入代码同步到 `api.example.com/accounts/`。范围为账号页与后端会话字段校验、保存，不迁移两个站点之间的账号或配置，不改变主站现有生图协议与选号方式。

## 改动

- 账号页提交完整会话中的访问令牌及 `sessionToken`，避免只提取访问令牌而丢失网页登录会话。保留旧格式导入，增加输入长度、格式和错误脱敏检查。
- 后端将 `sessionToken` 校验并映射为 `web_session_token`；同一访问令牌更新原账号，保留原有账号属性。
- 新增带内容摘要的前端文件，更新四处账号页入口；旧文件保留以兼容已打开的页面。
- 以主站当前运行镜像为基线，只叠加上述七个文件，保留线上已有的传输重试和并发控制等实现。

## 验证

- 前端实际构建产物：`node tests/test_session_import.mjs` 通过。
- 后端四项测试：`python -m unittest discover -s tests -p test_web_session_import.py -v` 通过。
- 无外网、无生产数据的隔离容器中，通过实际 HTTP 管理接口验证更新原账号、会话落盘及读回、旧格式重导入保留会话，未新增重复账号。
- 发布前主站图片在途和未完成任务均为 0；发布后本地与公网的健康、版本、账号页、新脚本、鉴权账号和模型接口均返回 200。
- 主站 300 个账号的访问令牌、身份、会话、代理等静态字段、API 密钥及配置保留；数据卷与挂载保持一致。重启后的正常状态刷新改变了 299 个账号的 `limits_progress`、`restore_at`，未覆盖这些运行状态。
- `image.example.com` 容器未重启。此次没有提交真实生图请求，验证范围为账号导入与发布兼容性。

## 发布与回退

- 发布镜像：`chatgpt2api:example`，同时标记为 Compose 当前使用的 `chatgpt2api-chatgpt2api:latest`。
- 回退镜像：`chatgpt2api:example`。
- 私有备份和脱敏核对结果：`/tmp/chatgpt2api-validation/`，其中 `verification.json` 记录代码和数据保留检查。
- 回退只切换代码镜像，保留现有数据卷；在没有在途请求时执行：

```bash
docker tag chatgpt2api:example chatgpt2api-chatgpt2api:latest
docker compose up -d --no-deps --no-build --wait --wait-timeout 60 chatgpt2api
```

重新打开账号页后使用新版导入逻辑。会话字段保存成功与实际生图成功是不同的验证项。
