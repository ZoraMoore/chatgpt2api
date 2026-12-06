# 图片额度刷新修复实施计划

> **For agentic workers:** Implement this plan directly, task-by-task, in the current session. No separate execution sub-skill is required. Steps use checkbox (`- [x]`) syntax for tracking.

**Goal:** 修复成功出图后本地额度被远程刷新覆盖的问题，保持主站数据与接口兼容。

**Architecture:** 在账号服务持锁合并远程信息时维护当前周期的额度上界和固定恢复时间。`quota` 继续供原网页使用，新增字段保存报告值；首次加载旧账号时保留已有额度，不按累计成功次数回扣。

**Tech Stack:** Python 3.13、unittest、FastAPI、Docker Compose、JSON 存储。

- [x] 在 `tests/test_account_quota.py` 用内存存储和固定时钟补回归测试：连续成功并刷新后应为 117，而不是 120；验证恢复时间不能被刷新顺延、零额度不会提前回满、到期新周期可恢复、失败不改额度、持久化、并发扣减及 Firefly 兼容。在无网络临时容器中运行 `python -m unittest discover -s /testsrc -p test_account_quota.py -v`，确认旧代码失败。
- [x] 修改 `services/account_service.py`：为 `update_account` 增加内部远程额度合并选项，仅由网页账号 `fetch_remote_info` 启用；同周期 `quota = min(current_quota, reported_quota)`，持锁保留固定的 `image_quota_reset_at`，记录 `image_quota_reported`，仅在确认新周期后接受恢复值。初始导入正常接受报告值，Firefly/人工更新不变。
- [x] 运行新增测试及 `test_image_execution.py`、`test_web_session_import.py`、`test_log_service.py`，完成差异与语法检查。把修复涉及文件同步回主工作区，并以当前运行镜像为基础只覆盖账号服务文件，避免捆绑其他未提交改动。
- [x] 确认无在途任务，保存账号身份/凭据摘要、配置及密钥摘要、挂载和旧镜像；用新镜像替换主站容器。核验摘要不变、接口可访问、部署代码与测试相同，并观察真实生成请求。记录验证结果和现存上游问题，不将健康检查当成生图验证。

## 验证结果

- 新增额度回归 14 项，图片执行 9 项，会话导入 4 项，日志 7 项，共 34 项全部通过。
- 主站部署镜像 `chatgpt2api:example`，运行文件 SHA-256 与验证代码一致。
- 148 个账号的身份与凭据摘要、原配置摘要、数据挂载和其他容器均保持；原调用方鉴权及实际生成请求继续成功。密钥文件正常更新使用时间，故不按整个文件字节摘要判断密钥变化。
- 部署后已有实际生成成功，观察到两个账号从 119 扣到 118，上游报告仍为 120。通过网页同一刷新入口再次检查时收到既存 HTTP 403，余额仍为 118；刷新成功且上游再次报告 120 的逻辑已由生产原方法回归测试验证。
- 保留历史已有额度，不使用跨周期累计成功次数倒扣。上游 403 与文件句柄问题属于独立故障，本次没有捆绑修改。
