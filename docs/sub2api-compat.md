# Sub2API 与 TokenRouter 账号接口兼容

连接管理在完成登录 2FA 后会立即读取账号列表。TokenRouter 使用
`/api/v1/admin/providers`，旧版 Sub2API 使用 `/api/v1/admin/accounts`。
若只调用旧路径，验证码验证成功后仍会显示 HTTP 404。

## 兼容行为

- 列表：旧 `/api/v1/admin/accounts` 返回 404 时，尝试 `/api/v1/admin/providers`。
- 导出：旧 `/api/v1/admin/accounts/data` 返回 404 时，尝试 `/api/v1/admin/providers/data`。
- 两次请求复用原来的 HTTP 会话、请求头和参数，保留 Cookie、分组筛选和分页。
- 导出返回 `providers` 时转换为现有内部 `accounts` 字段；格式异常仍报错。
- 401、403、限流及服务器错误直接沿用原有错误处理，不触发路径回退。
- 导出仍要求密码登录和二次验证，Admin API Key 的导出限制保持不变。

## 验证

使用项目的 Python 3.13 依赖环境执行：

```bash
python -m unittest discover -s tests -p test_sub2api_compat.py -v
```

测试覆盖登录 2FA、旧版接口、新版接口、分页、选定账号导出、异常数据和权限限制。
部署后还应核对运行容器中的两个服务文件、连接配置、账号数据和业务密钥。
服务重启会清除内存中的 Sub2API 登录会话；用户需要重新点击“同步”并在页面输入
当前 2FA 验证码，确认真实对端返回账号列表后才算完成生产登录验证。
