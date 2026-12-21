# 自建企微推送（最简版）

这是一个只做“企业微信自建应用 → 微信插件”的最小中继，不经过 Server酱，不需要数据库。配置和测试统一在公寓管家后台维护。

## 服务器上的位置

- 代码：`/opt/wecom-push/app.py`
- 配置：`/opt/wecom-push/state.json`（权限 600，内含 Secret）
- 服务：`systemctl status wecom-push`
- 对外入口：`http://114.132.200.210/wecom/`（独立配置页已关闭，访问会返回 404；API 仍由后台代理，需 `X-Setup-Token`）
- 电表绑定回调：`http://114.132.200.210/wecom/callback`

## 第一次配置（后台「推送通道 → 企业微信通道」里也有提示）

1. 企业微信管理后台 →「我的企业」→ 复制**企业ID**（corpid，ww 开头）。
2. 「应用管理」→ 自建 → 创建应用，例如「公寓管家推送」。
3. 进应用详情，复制 **AgentId** 和 **Secret**。
4. 应用「可见范围」加入需要接收告警的房东；「企业可信IP」加入服务器当前出口 IP。
5. 「我的企业」→「微信插件」→ 获取邀请关注二维码，用微信扫码关注。
6. 「通讯录」里点开自己，复制 **UserID**（不是姓名/手机号）。
7. 打开公寓管家后台「推送通道 → 企业微信通道」，填入 corpid / AgentId / Secret / 默认接收人，保存并验证。
8. 在后台点“发送测试”，到微信「企业微信」联系人查看。

独立页面可通过环境变量 `WECOM_SETUP_PAGE=1` 临时打开，仅用于本地排障；生产默认 `0`。

## 接口（后续 App 接入时可用）

所有写接口需要 `X-Setup-Token` 请求头或 body 里的 `token`。

```bash
# 发一条
curl -s http://127.0.0.1:8090/push \
  -H 'Content-Type: application/json' \
  -H "X-Setup-Token: $WECOM_SETUP_TOKEN" \
  -d '{"title":"测试","body":"hello"}'
```

健康检查：`GET /health`。

## 电表邀请制绑定码回调

在企业微信应用「接收消息」里配置：

- URL：`http://114.132.200.210/wecom/callback`
- Token / EncodingAESKey：与 `/opt/wecom-push/wecom.env` 的 `WECOM_CALLBACK_TOKEN`、`WECOM_CALLBACK_AES_KEY` 一致。

中继验签解密后，只把文本消息转发到本机电表服务
`http://127.0.0.1:8082/api/meter-h5/internal/wecom/inbound`，并通过同一个
`WECOM_SETUP_TOKEN` 做本机服务间鉴权。电表服务负责校验一次性 `BD` 绑定码、
保存 UserID 和发送测试消息；中继不保存绑定业务状态。

## 已知边界

- 企微应用消息只能发给本企业成员；不能直接发给任意租客/房东。
- 企微自身有每日接收人上限和每分钟频率限制，不是绝对无限。
- 微信插件只是把企微消息投到微信联系人，仍然受企微侧限制。
