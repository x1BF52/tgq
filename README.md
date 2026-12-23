# tgq

轻量、零花哨依赖的 **Telegram 个人号定时签到 CLI 管理工具**。通过 Telethon 登录个人号，按 cron 定时向指定群组发送签到命令，可选等待机器人回复、失败重试、随机延迟，并支持 TG 收藏夹、QQ 官方机器人、通用 Webhook 推送结果。

命令名：`tgq`。无子命令时进入彩色数字菜单（参考 233boy/Xray 风格），也可以直接用快捷子命令。

## 特性

- 单文件配置 `config.json` + 状态 `state.json`，默认权限 `0600`，数据目录 `0700`
- 支持多任务、任务 ID / 序号 / 名称操作、每日幂等防重复签到（crontab 使用严格 `--scheduled-id` 精确匹配启用任务）
- 随机延迟、FloodWait 短等待重试、发送阶段失败重试（可选 `--strict-reply` 将未知/无回复判失败）
- 仅 Telegram 走代理（SOCKS5 / SOCKS4 / HTTP），QQ 官方机器人与 Webhook 强制直连，不受 `HTTP_PROXY` / `HTTPS_PROXY` 影响
- QQ 官方机器人支持手动填写 AppID/AppSecret 或手机 QQ 链接一键绑定（需可选安装 `cryptography`）
- 自动同步 crontab（带标记块，不破坏你已有的其他定时任务）
- 兼容 Python 3.10 ~ 3.14

## 一键安装

```bash
curl -fsSL https://raw.githubusercontent.com/x1BF52/tgq/main/install.sh | bash
```

指定仓库 / 分支 / 目录：

```bash
bash install.sh --repo x1BF52/tgq --branch main --dir /opt/tgq --bin /usr/local/bin
```

国内网络可指定 GitHub 代理前缀和 pip 镜像源：

```bash
export TGQ_GH_PROXY="https://gh-proxy.com"
export TGQ_PIP_INDEX="https://pypi.tuna.tsinghua.edu.cn/simple"
curl -fsSL https://raw.githubusercontent.com/x1BF52/tgq/main/install.sh | bash
```

本地源码安装（不联网下载源码）：

```bash
bash install.sh --local
```

更新 / 卸载：

```bash
tgq update
tgq uninstall
# 或
bash install.sh --update
bash install.sh --uninstall
```

> 默认 root 安装到 `/opt/tgq`，软链接 `/usr/local/bin/tgq`；普通用户安装到 `~/.local/share/tgq`，软链接 `~/.local/bin/tgq`。
> `cryptography` 仅尽力以预编译 wheel 安装（`--only-binary=:all:`），失败不会中断安装；只影响 QQ 链接一键绑定，可稍后手动安装。

## 快速上手

1. 进入交互菜单：`tgq`
2. 选择「1. 账号管理」→ 配置 `api_id` / `api_hash` / 手机号并登录（到 <https://my.telegram.org> 获取 API 凭据）
3. 选择「2. 任务管理」→ 添加任务，选择目标群，填写命令（默认 `/checkin@HyVPS_Bot`）和 cron（默认 `5 8 * * *`）
4. 选择「6. 定时任务」→ 同步 crontab
5. 可选：在「4. 代理设置」配置 TG 代理，在「5. 推送设置」配置通知渠道并发送测试推送

## 常用快捷命令

| 命令 | 说明 |
| --- | --- |
| `tgq` | 打开交互菜单 |
| `tgq -v` | 查看版本 |
| `tgq login` | 配置并登录 Telegram |
| `tgq logout` | 退出登录并删除本地会话 |
| `tgq status` | 检查在线状态（支持 `--json`） |
| `tgq groups` | 查看群组 / 超级群列表 |
| `tgq ls` | 列出任务（支持 `--json`） |
| `tgq add --name 每日签到 --chat -1001234567890 --command /checkin@HyVPS_Bot` | 添加任务（可加 `--sync`、`--balance-threshold`、`--balance-alert-mode first\|daily\|always`、`--strict-reply`） |
| `tgq rm <序号/ID/名称>` | 删除任务 |
| `tgq enable <序号/ID/名称>` / `tgq disable <...>` | 启用 / 停用任务 |
| `tgq run <序号/ID/名称>` / `tgq run all` | 立即执行（`--force` 忽略当日已签并跳过随机延迟 / `--no-delay` / `--json`；退出码：`0` 成功、`1` 签到失败、`2` 通知失败） |
| `tgq notify test [all\|tg_saved\|tg\|qqbot\|webhook]` | 发送测试推送 |
| `tgq notify qq-bind` | 链接绑定 QQ 官方机器人 |
| `tgq cron sync` / `tgq cron rm` / `tgq cron show` | 同步 / 清除 / 查看 crontab（`show` 支持 `--json`） |
| `tgq log --lines 50` | 查看日志尾部 |
| `tgq config` | 打印脱敏配置（`--timezone Asia/Shanghai` 可修改时区） |
| `tgq doctor` | 一键体检：Python、依赖、权限、配置、状态、代理、时区、crontab 与推送（`--online` / `--json`） |
| `tgq balance-test --text "回复文本"` | 测试余额提取正则与回复语义判定（`success`/`duplicate`/`failure`/`unknown`） |
| `tgq update` / `tgq uninstall` | 更新 / 卸载 |

## 代理分流说明

- 代理配置**只用于 Telegram（Telethon）连接**，支持 `socks5`、`socks4` 和 `http`。
- QQ 官方机器人（token、消息接口）与 Webhook 推送**强制直连**，通过 `urllib.request.ProxyHandler({})` 忽略环境变量中的代理，避免把通知误送进代理。
- 所有通知请求禁用重定向，单次底层 HTTP 请求超时 10 秒，响应体读取上限 64 KiB。

## QQ 官方机器人配置

### 方式一：链接一键绑定（推荐）

1. 执行 `tgq notify qq-bind`，或在菜单「5. 推送设置 → 2. QQ 官方机器人 → 2. 链接一键绑定」
2. 终端会打印可点击的绑定 URL，用手机 QQ 打开并完成绑定
3. 工具轮询绑定结果，使用 AES-256-GCM 解密返回的 AppSecret，自动写入 `app_id` / `app_secret` 并启用（`c2c` 场景下会自动更新为返回的 `user_openid`；更换机器人时自动清理旧 `target`）

> 链接绑定需要 `cryptography`。未安装时会提示 `pip install cryptography`，不会影响其他功能。

### 方式二：手动填写

在菜单中填写：

- `AppID`、`AppSecret`
- `Scene`：`c2c`（单聊）/ `group`（群聊）/ `channel`（频道子频道）/ `dms`（频道私信）
- `Target`：用户 openid / 群 openid / 子频道 ID / 频道 ID
- `Markdown`（默认开启，失败时按规则降级纯文本）、`URL 清洗`（用于 v2 纯文本消息，防止 QQ 拦截未备案链接）、`Sandbox`
- 高级项：自定义 API Server / Token URL（Token URL 主机仅允许 `api.bot.qq.com`、`bots.qq.com`，且均须为无查询串的 HTTPS URL；注意自定义 API Server 会收到机器人 Access Token）

### IP 白名单提示

QQ 开放平台机器人后台通常需要配置 **IP 白名单**。请把运行 tgq 的服务器公网出口 IP 加入白名单，否则调用 token / 发送消息接口可能返回无权限或认证错误。

## Alpine / crond 时区说明

- crontab 中**不写入 `CRON_TZ`**，因为 Alpine BusyBox crond 不支持该变量。
- crond 始终使用**系统时区**。如果任务时区是 `Asia/Shanghai`，请确保系统时区也设置为上海时区，例如：

```sh
apk add --no-cache tzdata
cp /usr/share/zoneinfo/Asia/Shanghai /etc/localtime
echo "Asia/Shanghai" > /etc/timezone
```

- 工具内的「配置与时区」只影响随机延迟、每日幂等日期和通知时间等逻辑，不会改变 crond 的调度时区。

## 目录与权限

- 数据目录由 `TGQ_HOME` 指定：
  - 若脚本同目录存在 `data/` 或安装目录为 `/opt/tgq`，默认使用 `<安装目录>/data`
  - 否则默认 `~/.config/tgq`（遵循 `XDG_CONFIG_HOME`）
- `config.json`、`state.json`、日志、Telegram 会话文件权限均为 `0600`；数据目录与日志目录为 `0700`
- 日志位于 `<TGQ_HOME>/logs/tgq.log`，超过 2MB 自动轮转为 `tgq.log.1`
- crontab 同步块使用标记：
  - `# >>> tgq >>>`
  - `# <<< tgq <<<`
  只替换该标记块内的内容，保留其他用户 crontab 行
- 卸载默认只删除由 tgq 管理的程序文件并保留 `<安装目录>/data`（若安装目录内无其他文件会顺带移除空目录）；拒绝卸载 Git 源码仓库或无安装标记的非托管目录
