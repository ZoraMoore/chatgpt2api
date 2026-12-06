# 指定代理批量刷新账号资料与额度

> **For agentic workers:** Implement this plan directly, task-by-task, in the current session. No separate execution sub-skill is required. Steps use checkbox (`- [x]`) syntax for tracking.

**Goal:** 经用户指定代理查询当前号池，资料和额度写入网页使用的数据，并恢复原代理设置。

**Architecture:** 继续使用现有管理 API 更新和刷新账号，两个账号并发，每个账号的三个上游查询改为同线程顺序执行，复用会话并及时停止失败链路。按现有额度合并规则保存结果，不覆盖已消费额度。操作后校验所有凭据、原代理、全局配置、API 密钥不变。

**Tech Stack:** Python 3.13、unittest、curl_cffi、FastAPI 管理接口、Docker Compose。

- [x] 新增 `tests/test_account_info_sequence.py`：验证查询复用调用线程、成功返回契约不变、登录失败停止后续请求、额度请求失败停止套餐请求；在旧运行镜像中确认失败。
- [x] 修改 `services/openai_backend_api.py#get_user_info`：依次调用 `_get_me()`、`_get_conversation_init()`、`_get_default_account()`，移除仅用于该处的线程池导入；运行新测试及额度结算、会话导入、图片执行回归。
- [x] 基于当前运行镜像只复制后端 API 文件构建新镜像，确认无在途任务后替换主站；核对账号数量、凭据、代理设置、配置与密钥摘要。
- [x] 用现有管理 API 临时设置本次查询代理，先刷新 3 个空资料账号验证写回；再以 2 个账号并发刷新全池，失败最多重试 3 次，始终恢复原代理。保存脱敏结果，核对网页接口空字段、套餐及额度分布。额度接口报告值不得当作已验证生图余量。

## 实际验证记录

- 新增查询顺序测试 4 项，额度回归 14 项，图片执行 9 项，导入 4 项，共 31 项通过。
- 主站只更新资料查询顺序；账号凭据、全局配置、API 密钥、数据挂载均校验保留。
- 指定代理主批次处理 468 条，453 条直接刷新成功；15 条早期 403 均经同一代理单独查询成功，并与已入库的资料及额度报告核对一致。无新增生成请求。
- 所有临时账号代理设置已恢复；最终以网页同源管理接口验证邮箱、用户 ID、额度信息无空字段。额度报告值不等于已验证的可生图张数。
