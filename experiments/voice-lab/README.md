# 静音语音文字实验

本实验通过纯 Python WebRTC 保持 ChatGPT 语音连接，在数据通道发送文字；不使用浏览器，不经过普通 `/backend-api/f/conversation` 提交接口。当前用于指定测试账号，尚未替换生产图片接口。

2026-10-15 已用指定 Edu 账号验证：静音连接文字对话约 5.3 秒返回 `OK。`；通过公网实验接口提交的一次小猫生图约 39.9 秒返回 1254 × 1254 PNG，1,621,230 字节，完成实际下载、完整解码和画面核对。这是一账号、一次图片任务的验证，不代表批量稳定性已验证。

公开网页代码中的 Wingman 语音入口为 `/realtime/wm?dcid=0`。创建会话后需要完成 ICE、DTLS、SCTP 并等到 `listening`，再发送 `relay_message`。静音使用零 PCM 音轨与 `track_state=muted`，不读取麦克风。

## 部署边界

- 入口：`https://api.example.com/voice-test/`。
- 独立容器：`chatgpt2api-voice-lab`，仅监听宿主 `127.0.0.1:8092`。
- 生产 API 继续由原 `127.0.0.1:8088` 实例提供。
- 仅装载一份指定账号副本，实验不读取或写入生产号池、任务文件和图片目录。
- `.runtime/voice-lab/` 保存账号、鉴权配置与结果，已加入 Git 忽略。账号文件权限应为 `0600`，所有者与容器 UID 1000 一致。
- 账号、SDP、ICE 密码和签名下载地址不进入状态接口或日志。读取测试状态和图片需要 API 站管理员 Bearer 凭据。

## 调用方式

`GET /voice-test/health` 只表示实验进程可用。`GET /voice-test/status` 返回当前测试状态，需要鉴权。

创建图片实验：`POST /voice-test/tests`，请求头使用 `Authorization: Bearer <API站管理员凭据>` 和 `Content-Type: application/json`。

```json
{
  "route": "wm",
  "model": "gpt-6-thinking",
  "prompt": "请生成一张白色背景上的可爱小猫图片，只生成一张。",
  "image_requested": true
}
```

返回 `202` 和任务 `id` 后，用 `GET /voice-test/tests/{id}` 查询。只有 `successful=true` 且有 `image` 校验结果时，才代表图片任务完成；可从 `GET /voice-test/tests/{id}/image` 获取 PNG。

纯文字测试设置 `image_requested=false`。仅建连检查设置 `connect_only=true`；该模式不会发送提示词，不能作为推理成功证据。

一个实例只运行一个任务，并发请求返回 `409`。每个任务最多提交一次文字；发送状态不确定时不自动重发。建连、结果等待和总任务均有限时，结束后关闭 peer connection。俄勒冈州时区使用 `America/Los_Angeles`，UTC 偏移按当日夏令时计算。

## 本机运行与验证

在本目录执行以下命令，前提是私有运行目录的账号、`lab.env` 和固定基线镜像 `build.env` 已准备完毕：

```bash
docker compose --env-file ../../.runtime/voice-lab/build.env -f compose.yml config --quiet
docker compose --env-file ../../.runtime/voice-lab/build.env -f compose.yml up -d --build
```

离线协议测试不挂载账号凭据，不联网：

```bash
docker run --rm --network none --read-only \
  --entrypoint /app/.venv/bin/python \
  -e PYTHONDONTWRITEBYTECODE=1 \
  --mount "type=bind,src=$(pwd),dst=/lab,readonly" \
  local/chatgpt2api-voice-lab:experimental \
  -m unittest discover -s /lab/tests -v
```

停止实验实例：

```bash
docker compose --env-file ../../.runtime/voice-lab/build.env -f compose.yml stop voice-lab
```

## 已处理的协议差异

- aiortc 先创建主音轨，再创建共享 SCTP 通道，避免处理 BUNDLE answer 时关闭共享 transport。
- 上游可仅在 BUNDLE 主媒体段声明候选；仅对同组、同 ICE 凭据且缺候选的媒体段补齐原始候选，保留其余 SDP 属性。
- 数据消息为双层 JSON，支持语音 `chat_message_delta` 的通道、路径和操作继承。
- 语音会话保持开放时，完成的文字消息可具有 `end_turn=null`，不能沿用普通 SSE 的结束判断。

## 实验限制

当前实现只覆盖单账号文字和单张图片验证，尚未提供批量调度或自动切号。图片解析覆盖生成文件引用；复杂后处理产生的沙盒文件、图生图和多图片输出仍需独立验证。不要因健康接口返回 200 或语音创建返回 201，就将账号标记为生图成功。
