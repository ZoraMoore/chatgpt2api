# 主站图像空间并行清理实施计划

> **For agentic workers:** Implement this plan directly, task-by-task, in the current session. No separate execution sub-skill is required. Steps use checkbox (`- [x]`) syntax for tracking.

**Goal:** 将主站手动图片库预览和清理改为默认 3 个账号并行，并完成隔离测试及主站发布验证。

**Architecture:** 在 `ImageSpaceService` 的手动任务协调层使用 `ThreadPoolExecutor`，每个 worker 按原顺序处理一个账号，协调线程等待全部结果后释放任务。单账号客户端、25 张批次、错误隔离、快照范围和复扫算法保持原样。

**Tech Stack:** Python 标准库线程池、unittest、现有 FastAPI 路由、当前 Docker 镜像覆盖层。

## 1. 先证明并发需求

- [x] 新建 `tests/test_image_space_parallel.py`，使用 Event、Lock 和假客户端，断言默认同时进入 3 个账号、7 个账号可继续排队、同一账号不会重叠提交、失败不串行阻断其他账号、原始索引和任务互斥正确。
- [x] 在当前运行镜像的临时容器中执行 `python -m unittest discover -s /probe/tests -p test_image_space_parallel.py -v`；只挂测试代码和空数据目录，观察旧实现因串行行为及缺少 `account_workers` 参数失败。

## 2. 最小调度改动

- [x] 修改 `services/image_space_service.py`：导入 `ThreadPoolExecutor`；构造函数新增只接受整数 1–5、默认 3 的 `account_workers`；任务记录带上实际并发数。
- [x] 将原单账号预览和执行循环体分别变成局部 worker，保留原异常/关闭处理。使用 `list(executor.map(worker, enumerate(selected)))` 等待全部结果；执行 worker 返回是否失败，由协调线程归并结果。禁止把等待整个池的过程放入 `self.lock`。
- [x] 修改 `web/account-image-cleanup.js` 中“逐个扫描”的提示为“并行扫描”。更新 `docs/image-space-cleanup.md` 中当前确认流程、账号上限、并发和复核行为，删去已过期说明。
- [x] 运行新并发测试及现有清理扫描、请求、删除、服务测试；对当前已过期 API 测试预期先记录基线，再仅按真实既有路由契约修正预期，禁止为测试改变生产接口。

## 3. 隔离验证和发布

- [x] 基于当前镜像 `sha256:EXAMPLE_IMAGE_DIGEST` 构建仅覆盖两个运行文件的补丁镜像，不全量重建工作区。
- [x] 使用新镜像、无网络和空数据挂载运行路由至后台并发任务的 mock 集成，证明每批不超过 25、结果复扫确认、异常账号隔离及重复执行被拒绝。
- [x] 保存旧镜像标签、Compose 原文件和文件级备份。通过认证 API 汇总主站实时在途数；待为 0 且无活动清理任务后，仅替换主站。
- [x] 比较新旧环境与挂载映射、配置摘要、账号和密钥业务核心摘要；确认测试站容器不变。验证真实主站保护路由及一次只读三账号预览，核对 `account_workers=3` 和实际并行扫描状态。不发送 execute。
- [x] 记录最终测试数量、实际发布镜像、入口、资源影响、回滚方式及没有运行真实删除这一边界。

本目录存在大量既有未提交和未跟踪改动；不提交或重置这些既有内容。以私有文件备份和逐文件差异记录本次改动。
