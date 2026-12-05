# 限免雷达 · App Store 限时免费应用监控

实时监控 App Store 里「原价付费、现在限时免费」的应用（本体限免）与内购限免，
逐个用苹果官方接口向**国区 / 美区**验价，只展示当前确实 0 元的，恢复原价的自动移出。

- 📱 纯静态页面（GitHub Pages 直接托管 `docs/` 目录），手机端优先
- 🔄 GitHub Actions 每天 00/06/12/18 点（北京时间）触发，自动抓取并提交新数据
- 🔔 新增限免可推送到**邮箱**、**微信 ClawBot**、**通用 Webhook** 三种渠道
- ⚙️ 带设置页：刷新频率、默认地区、推送方式都可自定义

## 功能一览

- 大标题统计：今日限免总数、本体限免数、内购限免数、原价合计可省（美元 + 人民币）
- 筛选：全部 / 本体 / 内购 / 我的收藏（星标，存浏览器本地）；地区：全部 / 国区 / 美区
- 搜索应用名、开发者；按分类筛选
- 每张卡片：图标、开发者、评分、原价（划线）、发现时间、验价时间、「去领取」直达 App Store

## 数据来源与管线

`scripts/fetch.py`（仅用 Python 标准库）做三件事：

1. **发现降价**：从 [AppRaven](https://appraven.net) 的 GraphQL 接口拉取最近 `window_hours`（默认 48）小时的降价动态，筛出 `priceTier` 由付费变 0 的应用（本体限免）与内购项变 0 的记录（内购限免）。
2. **逐区验价**：把候选应用的 iTunes ID 批量提交苹果官方 iTunes Lookup API，分别查 `country=cn` 与 `country=us`，某区当前价格为 0 才算该区限免；两区都不免费的剔除并计入「已结束」。原价优先取另一区真实价格，缺失时按苹果美元价格档位估算。
3. **产出数据**：写入 `docs/data/apps.json`（全量快照 + 统计 + 本次变化），并把与上一次快照比对出的**新增条目**写入 `docs/data/latest_new.json`，同时在 stdout 打印一份纯文本摘要（供各种推送渠道取用）。首次运行只记录总数、不推送，避免刷屏。

## Fork 后启用（5 分钟）

1. **Fork 本仓库**到你自己的 GitHub 账号。
2. **启用 GitHub Pages**：仓库 Settings → Pages → Build and deployment → Source 选 `Deploy from a branch`，分支选 `main`、目录选 **`/docs`**，保存。稍后你的页面地址就是 `https://<你的用户名>.github.io/<仓库名>/`。
3. **给 Actions 写权限**：仓库 Settings → Actions → General → Workflow permissions 选 **Read and write permissions**（定时任务需要把新数据 commit 回仓库）。
4. **改 `config.json`**（见下节），把刷新频率、地区、推送开关改成你想要的，提交。
5. Actions 页签里手动跑一次 `Update Free Apps Radar` 验证，之后它会按设定的节奏自动触发更新。

## 配置说明（config.json）

```json
{
  "refresh_interval_hours": 6,
  "push": {
    "email_enabled": false,
    "email": "",
    "wechat_enabled": false,
    "webhook_enabled": false,
    "webhook_url": "",
    "webhook_format": "generic"
  },
  "regions": ["cn", "us"],
  "window_hours": 48
}
```

| 字段 | 说明 |
| --- | --- |
| `refresh_interval_hours` | 数据刷新间隔（小时）。Actions 在整点档位醒来，未到期自动跳过 |
| `regions` | 验价地区，`cn` 国区、`us` 美区，可只留一个 |
| `window_hours` | 回溯多少小时内的降价动态 |
| `push.email_enabled` / `push.email` | 邮箱推送开关与收件地址（还需配 SMTP Secrets，见下） |
| `push.wechat_enabled` | 微信推送开关（由部署者侧桥接消费，见「微信推送」） |
| `push.webhook_enabled` / `push.webhook_url` | Webhook 开关与地址（可用 Secret 替代，见「Webhook 推送」） |
| `push.webhook_format` | Webhook 报文格式：`generic`（通用 JSON）/ `feishu`（飞书机器人）/ `dingtalk`（钉钉机器人） |
| `min_rating`（可选） | 只推评分不低于该值的新增，留空/删除则全推 |

> 页面右上角齿轮进入的**设置页**也有同样的选项：页面设置存在浏览器本地（只影响你自己看页面），
> 设置页里的「导出 config.json」按钮可以把选项生成文件，你再把它提交回仓库供 Actions 使用。

## 推送渠道

三种渠道并列、互不影响，可同时开启。共同规则：**仅在有新增限免时触发**，首次运行不推送。

### 邮箱推送

1. 把 `config.json` 里 `push.email_enabled` 设为 `true`、`push.email` 填收件邮箱；
2. 仓库 Settings → Secrets and variables → Actions 新增：
   - `SMTP_HOST`：如 `smtp.qq.com`、`smtp.gmail.com`
   - `SMTP_USER`：发件邮箱账号
   - `SMTP_PASS`：SMTP 授权码 / 应用专用密码（不是登录密码）
   - `SMTP_PORT`（可选）：默认 465（SSL），用 587 时脚本走 STARTTLS
3. 之后每次抓到新增限免，脚本会用 smtplib 发一封纯文本摘要邮件。

### Webhook 推送

有新增限免时，脚本向 Webhook 地址 POST 一段 JSON（超时 10 秒，失败只警告不影响更新）。

**配置方式（二选一）**：

- 在 `config.json` 里设 `push.webhook_enabled: true` 并填 `push.webhook_url`；
- **或**（推荐，适合公开仓库）在仓库 Secrets 里新增 `WEBHOOK_URL`——脚本优先读环境变量 `WEBHOOK_URL`，不会把地址暴露在公开代码里。

**报文格式（`push.webhook_format`，三选一）**：

| 格式 | 说明 |
| --- | --- |
| `generic` | 通用 JSON（结构见下方示例），Slack / Discord / Bark / ntfy / Telegram Bot 等只要能收 JSON 的服务都可直接对接 |
| `feishu` | 飞书自定义机器人格式：`{"msg_type": "text", "content": {"text": <纯文本摘要>}}` |
| `dingtalk` | 钉钉自定义机器人格式：`{"msgtype": "text", "text": {"content": <纯文本摘要>}}` |

**飞书 / 钉钉机器人怎么建**：在目标群里打开 群设置 → 群机器人 → 添加机器人 → 自定义机器人，
创建后复制它给出的 Webhook 地址，填到 `push.webhook_url`（或仓库 Secret `WEBHOOK_URL`），
再把 `push.webhook_format` 改成 `feishu` 或 `dingtalk` 即可。

**加签**：如果机器人启用了「加签」安全校验，把加签密钥配到仓库 Secret **`WEBHOOK_SECRET`**
（Settings → Secrets and variables → Actions），脚本会自动按各平台规则签名
（飞书把 `timestamp`/`sign` 放进报文，钉钉拼到 URL 上）。密钥只放 Secret，**不要写进 config.json**。

**Payload 示例（generic 格式）**：

```json
{
  "event": "new_free_apps",
  "time": "2026-12-05T03:37:36Z",
  "count": 2,
  "text": "限免雷达 · 新增 2 个限免（本体 2 · 内购 0）\n• MilkTeaLover: Bubble Tea Hub（WD Studio）原价 $22.99 → 免费【国区/美区】https://apps.apple.com/cn/app/…",
  "items": [
    {
      "title": "MilkTeaLover: Bubble Tea Hub",
      "developer": "WD Studio",
      "free_type": "app",
      "regions": ["cn", "us"],
      "old_price_usd": 22.99,
      "old_price_cny": null,
      "store_url": "https://apps.apple.com/cn/app/…",
      "icon": "https://is1-ssl.mzstatic.com/…/100x100bb.jpg"
    }
  ]
}
```

字段说明：`text` 是与邮件/微信共用的纯文本摘要，大多数平台直接取这个字段就能发；
`items` 是明细数组（`free_type` 为 `app` 本体限免 / `iap` 内购限免，`old_price_cny` 可能为 `null`）。

### 微信推送

微信 ClawBot 推送依赖 **Muse 的微信桥**（iLink 协议），仓库本身无法直连微信：
由部署者侧的定时任务调用 `scripts/fetch.py`，读取 stdout 打印的新增摘要，
再通过已登录的微信桥把摘要发到机主微信。仓库这边要做的只是把
`config.json` 里 `push.wechat_enabled` 设为 `true` 作为开关标记；
没有微信桥环境时开着也无副作用（脚本本身不会向微信发任何东西）。

## 本地运行

```bash
python3 scripts/fetch.py            # 按 config 间隔判断，未到期会跳过
python3 scripts/fetch.py --force    # 强制立即抓取一次
cd docs && python3 -m http.server 8000   # 本地预览页面 http://localhost:8000
```

## 目录结构

```
.
├── config.json                  # 全局配置（频率 / 地区 / 推送）
├── scripts/
│   └── fetch.py                 # 数据管线（标准库，无第三方依赖）
├── docs/                        # GitHub Pages 根目录
│   ├── index.html               # 限免雷达页面
│   ├── settings.html            # 设置页（本地设置 + 导出 config.json）
│   └── data/
│       ├── apps.json            # 最新快照（Actions 自动更新）
│       └── latest_new.json      # 最近一次的新增条目
└── .github/workflows/update.yml # 每天 4 次的定时任务
```

## 说明

- 数据来自 AppRaven 的公开降价动态与苹果官方 Lookup 接口，仅供个人学习与自用；
  价格以 App Store 实际显示为准，限免随时可能结束。
- 本项目与 Apple、AppRaven 无隶属关系。
