# 来查 v0.2.4 · ChatGPT 个人账号私有接入

本版实现服务端接入，不会自动为 Plus 账号开通插件权限，也不创建 OpenAI 组织、隧道或 API 密钥。先在本人 ChatGPT 网页版检查 Plugins → + → Add custom MCP server 是否有 Tunnel、OAuth 和 CIMD，并确认能在本人对应的 Platform 组织创建隧道和取得运行时密钥。任一步不可用时先停下；Plus 订阅本身不是 Platform 凭证。仅在公司批准可将查询数据传入该个人账号后启用。

## 1. 内网服务

- 升级前停服，备份原 .env、数据库和 artifacts。不要用 .env.example 覆盖 .env。本版启动时新增 chatgpt_links 表，保留历史。保留原有用户、数据库及 ODPS 配置。
- 用受信任 HTTPS 反向代理提供来查网页和 /mcp，示例源 https://laicha.example.internal。员工浏览器、隧道客户端均须能解析并访问；保留 Authorization、WWW-Authenticate、Origin、Location。不要公开整个站点。代理避免记录授权参数、请求正文和令牌。
- 在 .env 更新以下值，示例域名替换为实际源。AUTH_SESSION_SECRET 必须是至少32字符的独立强随机密钥，已有符合要求的密钥不要替换；更换会使原登录会话失效。启用后登录 Cookie 强制 Secure，原 HTTP 地址将不能正常登录。

```dotenv
MCP_PUBLIC_URL=https://laicha.example.internal
CHATGPT_OAUTH_ENABLED=true
CHATGPT_ALLOW_DETAILS=false
```

重启后，超级管理员在 /admin/usage 设置单独的 MCP 每日额度。为已存在的来查用户开启连接：

```powershell
.\.venv\Scripts\python.exe -m scripts.mcp_token yzr01 --enable-chatgpt
```

关闭：把参数改为 --disable-chatgpt，立即删除该员工已发放的 OAuth 凭证，不影响独立 Bearer Token。--revoke 同时关闭两种凭证。管理员应在离职或账号异常时撤销授权。全局开关关闭只是暂停使用，永久撤销请逐人执行关闭命令。

## 2. Secure MCP Tunnel

在 [Platform 隧道设置](https://platform.openai.com/settings/organization/tunnels) 创建隧道并关联目标个人账号的组织，使用该页面提供的官方 tunnel-client。在可以访问内网服务的受信任主机上运行；不必在每台员工电脑上安装。按该版本的 `tunnel-client help quickstart` 创建 **HTTP** 配置，profile 名 laicha，使用自己的 --tunnel-id 和 --mcp-server-url https://laicha.example.internal/mcp。运行时密钥由密钥管理器注入 CONTROL_PLANE_API_KEY，不能使用来查的员工 Token 代替，不要把密钥贴给模型。

已建立配置后，在 Windows 运行：

```powershell
.\scripts\chatgpt_tunnel.ps1 -BaseUrl https://laicha.example.internal -Run
```

不加 -Run 仅验证 HTTPS 发现、工具清单和官方 doctor。脚本不下载安装程序、不创建隧道、不执行查询。确认 profile 指向正确内网地址，正式使用时保持客户端常驻。在其他系统直接用 tunnel-client doctor --profile laicha --explain 和 tunnel-client run --profile laicha。

## 3. 本人连接

ChatGPT 网页版 Plugins → + → Add custom MCP server → Tunnel 选择对应隧道 → OAuth（选择 CIMD，不填写个人令牌或客户端密钥）。核实风险提示后创建、安装私有插件。登录来查并确认员工账号、数据范围后授权。授权后单笔低于 ¥15 可直接付费执行，¥15 及以上仍须本人网页批准。

- 只接受 [ChatGPT 已公布客户端](https://chatgpt.com/oauth/client.json) 对应的稳定 ID 与 https://chatgpt.com/connector_platform_oauth_redirect。采用 S256 PKCE、iss 和 resource 绑定。若页面给出的标识或回调不同，当前模式不支持，不要通配回调。仅支持公共客户端 none，不支持 DCR、private_key_jwt。
- 访问令牌 1 小时；申请 offline_access 时发放30天轮换刷新令牌。每位来查员工仅保留一个当前连接。默认三个工具：估价、提交、查询结果。管理员设置 CHATGPT_ALLOW_DETAILS=true 会全局放开已授权员工的其他三个缓存工具，仍受 MCP_ALLOWED_FIELDS 约束；需重新授权。个人账号可读本人此前已授权范围内的缓存，开通前审查数据范围。
- 隧道只用于 MCP，不自动发布整个 OAuth 服务器。授权页面需要员工浏览器能访问；若令牌交换或发现失败，核对授权服务可达性、实际资源标识、回调与来源。不要禁用认证、绕过 TLS 或直接开放 8765。
- 首次测试：“只调用 estimate_event_query，估价昨天客户端 CID 包含 160036 的每日 PV/UV，展示金额及适用的确认链接后停止。”检查后台询价，确认没有提交。费用、限频、缓存见 [MCP 操作说明](mcp-v023.md)。

参考：[官方隧道指南](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels) · [OAuth](https://developers.openai.com/apps-sdk/build/auth) · [插件创建](https://developers.openai.com/api/docs/guides/custom-mcp-server)。
