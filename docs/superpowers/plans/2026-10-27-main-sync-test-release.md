# 主站同步测试站完整版本

北京时间 2026-10-27 02:32:58 已切换主站 `api.example.com`。用户授权完整版本同步，实际复用测试站已验证的不可变镜像，无源码重建或混入主站工作区中的未发布修改。

- 主站部署目录：`/srv/chatgpt2api 2api/chatgpt2api`，运行容器 `6b81c64c614a`，入口 `127.0.0.1:8088`。
- 主站与测试站镜像均为 `sha256:EXAMPLE_IMAGE_DIGEST`；前后端实际文件 286 个逐一哈希一致，账号/生图/设置页面响应一致。
- `docker-compose.yml` 固定测试站镜像摘要，并移除旧源码构建入口，防止后续误用旧工作区覆盖已验证版本。主站已有源码修改保留；当前发布的实现以该镜像及测试站代码为准。
- 保留主站 config.json、.env、用户密钥文件、227 个账号的身份和凭据、数据卷、端口、资源设置与 Caddy。主站 global=40、per-account=1；测试站仍为100/3，测试容器未重启。
- 新版配置模块和 JSON 存储与旧主站兼容，无数据迁移；镜像没有测试账号或配置。主站未启用来源账号自动同步和账号空间清理，新后台线程保持空闲。
- 公网 /version、/accounts/、/settings/、备用域名 /version 均200；两个站点分别接受自己的密钥、拒绝另一站密钥。
- 一次真实 `/v1/images/edits`（gpt-image-2.5、response_format=url）成功。请求ID `main-release-826afb5dd865`，源站处理 25.985 秒；HTTP200，图片仍由 api.example.com 的 /images 提供。独立再次下载校验1254×1254 PNG、988990字节，蓝色中心和白色背景正确，SHA256 `EXAMPLE_IMAGE_DIGEST`。验证脚本的外层日志采集曾因缺少json导入中断，原生成请求已正常完成；依据关联日志与原脚本下载的文件恢复验证，未重发生成。
- 验证后在途0、重启计数0、OOM false；主站资源快照194.9MiB、CPU0.26%、10个任务，未改变资源上限。本次样本不代表所有请求固定耗时。

回滚目录：`/srv/chatgpt2api 2api/backups/main-sync-test-20261026-183126`。旧镜像已保留 rollback 标签；恢复该目录的 docker-compose.yml 后，仅重建 chatgpt2api 服务即可回退代码。不要恢复整个旧数据卷或覆盖仍在更新的账号文件。

验证记录：deployment-verification.json、runtime-source-verification.json、preservation-before/after/final.json、auth-isolation-verification.json、real-main-edit-verified.json、main-release-verified.png。
