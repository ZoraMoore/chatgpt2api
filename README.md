# chatgpt2api

基于 FastAPI 的 ChatGPT API 兼容服务，包含账号池管理、OpenAI 兼容接口、图片任务和 Sub2API 账号导入能力。

## 开发文档

- **[统一功能开发文档](docs/development.md)**：总体架构、模块职责、完整接口、配置与数据、开发构建和验证方法。
- **[项目开发规范](AGENTS.md)**：新增、修改、删除或重构模块时，必须在同一次交付中同步更新统一文档正文及维护记录；未同步不算完成。
- 自动接口参考：服务根地址下的 `/docs`、`/redoc` 和 `/openapi.json`。

## 当前源码基线

本分支已同步测试站最新源码，包括跨站账号重复检测与测试站优先、归属展示和调度/刷新阻断，以及账号生图优先级、SQLite 周期额度账本、预检预算、限流退避、原会话终态交付和图库关闭后的限时图片 URL。图像空间清理包含长文件名及逐项 409 冲突校验。源码更新与线上部署分别管理；这里的代码可能包含尚未进入运行容器的改动，具体契约见统一功能开发文档。

## 项目结构

- `api/`、`services/`、`utils/`：服务端接口和业务实现。
- `web_dist/`：服务端提供的静态前端资源。
- `web/`：账号操作等兼容扩展。
- `docs/`：功能说明、构建方法和通用验证流程。
- `frontend/`：可构建的前端源码；构建及发布步骤见统一功能开发文档。

## 配置与安全

- 新环境从 `.env.example` 和 `config.example.json` 创建自己的配置；已有部署不要覆盖现有文件。
- `CHATGPT2API_AUTH_KEY` 为管理员密钥，应使用随机长字符串并保存在环境变量或受保护配置中。
- 不要提交真实 `.env`、`config.json`、`data/`、账号导出、Cookie、HAR、日志或备份。
- 示例域名使用 `image.example.com`；请替换为自己的域名，通过反向代理提供 HTTPS。
- 多实例应使用独立配置与数据卷，不复制其他实例的账号和客户密钥。

## 构建与运行

本分支使用公开 Python 基础镜像和锁定依赖安装构建应用，不依赖个人服务器发布镜像。仓库包含 `application` 与 `verification` 构建阶段。新环境先从示例创建独立配置：

```bash
cp -n config.example.json config.json
cp -n .env.example .env
chmod 600 .env config.json
# 编辑 .env，设置随机的 CHATGPT2API_AUTH_KEY 后继续
docker build --target application -t chatgpt2api:local .
docker compose config --quiet
```

在自己的 Compose 配置中指定已构建镜像、端口、密钥和数据挂载后启动服务：

```bash
docker compose up -d --no-build
docker compose ps
```

服务提供 `/login`、`/image`、`/accounts` 等页面。`/version` 用于检查进程可用性；空账号池可能使 `/health` 返回 `degraded`。健康检查成功不能替代真实图片生成验证。

可选资源参数：

- `CHATGPT2API_LOG_MAX_BYTES`：单个调用日志文件上限。
- `CHATGPT2API_LOG_BACKUP_COUNT`：保留的轮转日志数量。
- `CHATGPT2API_IMAGE_WORKER_LIMIT`：独立生图工作线程上限。

跨站策略默认不启用；双站部署需设置角色和只读对站账号路径，详见 [跨站账号归属](docs/cross-site-account-ownership.md)。

## 更新与数据保留

更新前备份配置和数据卷，记录实际运行镜像，确认在途任务的处理方式。只更新目标实例，保留账号、密钥、数据和无关服务。不要使用 `docker compose down -v` 代替代码更新。

发布验收应包括实际前端版本、认证、核心接口与必要的真实请求。公开文档只保留通用方法；具体域名、服务器路径、镜像摘要和个人部署记录应留在本地受保护的运维记录中。

更多功能边界见 [最终图片流程](docs/final-image-output.md) 和 [图片协议验证](docs/image-protocol-test.md)。
