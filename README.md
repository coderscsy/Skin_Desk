# Skin Desk · Steam 库存与挂单管理面板

一个本地运行的 Steam 库存、挂单、成本与批量操作面板，主要面向 CS2 等 Steam 市场物品的持仓管理、价格参考、批量上架/下架、Steam 状态同步和盈利统计。

![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![Flask](https://img.shields.io/badge/Flask-3.x-000000?logo=flask)
![License](https://img.shields.io/badge/license-MITNC--1.0-red)

## 主要功能

- Steam 账号密码登录或 Cookie 登录，本地保存会话。
- 从 Steam 库存选择物品，支持设置默认加载游戏。
- 同步 Steam 库存、正式挂单、隐藏待确认数量。
- 手动填写上架价，自动反算 Steam 到手余额、余额折扣和盈亏。
- 支持游戏掉落物品成本填 `0`，仍正常参与记录和统计。
- 批量上架、批量下架、批量确认、清理待确认记录。
- Steam 同步后自动判断“已挂出 / 待确认 / 回库 / 已售出”。
- 已售出记录自动变为只读，保留历史成交快照。
- 顶部统计本金、预计到手、已实现盈利、总盈利。
- 价格参考支持 Steam CNY、Steam 页面外币折算、BUFF 人民币参考价。
- 支持明亮 / 暗色主题。
- 支持本机 HTTP 代理和可选 HTTPS 证书校验。
- 跨平台 TOP 10 入手研究：比较 IGXE、BUFF 购入报价与 Steam 扣费后余额。
- 手动扫描重新获取报价，展示成交价、成交量曲线、持有期风险及独立压力情景。
- 推荐页记住上次筛选条件；BUFF Cookie 查询有持久化访问限额和暂停保护。

## 下载使用

如果只想运行，不需要克隆仓库：

1. 到 [GitHub Releases](https://github.com/coderscsy/Skin_Desk/releases/latest) 下载 `SkinDesk-v0.5.1-windows-x64.zip`，不要选源码包。
2. 右键 ZIP，选择“全部解压”。不要直接在压缩包里运行。
3. 本包适用于 Windows 10/11 64 位，已包含 Python 和依赖，不需要自行安装或输入命令。
4. 双击 `start.bat` 或 `启动倒货台.bat`。
5. 等待浏览器打开；访问 Steam、BUFF、IGXE 仍需要正常网络。
6. 使用期间不要关闭“Skin Desk”黑色窗口；关闭它就会停止程序。

详细说明见包内 `使用说明.html` 或 [完整使用说明](docs/quick-start.md)。遇到无法确认的安全警告先停止运行，不要关闭防护。

默认访问地址：

```text
http://127.0.0.1:8777
```

免安装包直接使用包内运行环境，不下载依赖、不要求管理员权限。源码包不含Python，需要先安装Python 3.10或更高版本；启动脚本可自动准备源码运行环境。

## 源码运行

```bash
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python app.py
```

访问：

```text
http://127.0.0.1:8777
```

## 基本使用流程

1. 打开网页后，先在 Steam 登录区域登录账号，或粘贴 Cookie 登录。
2. 如使用代理工具，在设置里填写本机 HTTP 代理，例如 `http://127.0.0.1:7890`。
3. 点击“从 Steam 库存选择”，选择游戏后加载库存。
4. 勾选物品加入监控表。
5. 填写购入成本和上架价。
6. 勾选商品后选择批量操作。上架使用本次操作数量和上架价；自动确认需要自己的Steam Guard令牌；下架按当前正式挂单数量处理；同步会更新库存、挂单、待确认及售出状态。
7. 如果手机确认失败、确认被吞或数量对不上，先点“同步 Steam”，再按提示重新上架或清理待确认。

## 上架价与余额折扣

表格中的“上架价”就是买家在 Steam 市场看到的价格。

系统会按 Steam 手续费反算实际到手余额：

```text
到手余额 = 上架价 - Steam 手续费
```

余额折扣用于描述现金成本与 Steam 到手余额之间的关系：

```text
余额折扣 = 购入成本 / Steam 实际到手余额 × 100%
```

示例：购入成本 `¥3.45`，Steam 到手余额 `¥4.57`，余额折扣约 `75.49%`，约等于 `7.55 折`。

## 价格来源说明

库存表与推荐页复用 Steam 市场搜索 `market/search/render`，按游戏与英文市场名匹配。推荐页手动扫描要求本轮获取的报价，失败时不拿旧缓存冒充新报价；库存表在搜索接口触发 HTTP 429 或失败时，会自动降级读取 Steam 商品详情页（`market/listings/...`）并保留失败详情与历史参考价。

在「账号设置」修改代理端口或 HTTPS 证书校验选项并保存后，会自动重置 30 分钟的 Steam 搜索限流冷却；若当前代理节点被 Steam 市场限流，切换节点后即可重新查询。

成交曲线使用独立的market/pricehistory接口，沿用旧趋势页的会话恢复。币种不明、单件商品无历史、真实429分别处理；历史按已结束UTC日汇总，当日获取的日线可复用。

注意：

- 最低挂单价不保证成交，平台自身可能有数据延迟。
- BUFF只在手动推荐扫描时按限额请求；普通价格刷新只参考已有BUFF缓存。
- 自动上架仍以你手动填写的“上架价”为准。
- 历史接口不可用不等于最低价不可用，也不能直接认定账号被冻结，不要频繁重试。

## 跨平台入手研究

1. 在主页进入入手推荐，选择游戏、预算和购入价范围。
2. 折扣输入0.1到1的比例：0.85表示8.5折；压力折扣可留空。
3. BUFF可配置自己的Cookie，也可停用该来源。
4. 点击刷新报价并分析TOP 10，报价先展示，曲线随后更新。
5. 根据“可考虑／建议观望／数据不足”及原因判断；悬浮或方向键查看每日价量。

当前折扣优先，高级筛选默认关闭，压力情景另外显示。Steam钱包余额不等于现金利润，历史走势不保证一周后盈利；结果只覆盖本轮来源与候选范围，不代表全市场最优。

BUFF最多每扫描2次、每小时6次、滚动24小时24次，请求结束后至少间隔30秒，失败也计数。429至少暂停24小时，登录或验证异常按提示处理。这些限制不保证免于平台风控。

## Steam 同步与已售出判定

点击“同步 Steam”后，本地记录会按 Steam 当前状态更新：

- 正式挂单数量 > 0：状态为“已挂出”。
- 隐藏待确认数量 > 0：状态为“待手机确认”。
- 原来已挂出 / 待确认，现在挂单为 0、待确认为 0、库存也为 0：判定为“已售出”。
- 原来已挂出 / 待确认，现在挂单为 0，但库存回来了：恢复为“盯价中”，可重新编辑或上架。

已售出记录会变为只读，只能查看走势和历史数据，不能再次编辑、上架、送出或参与批量操作。

## 统计口径

顶部统计包含：

- 持仓数：当前表格记录数量。
- 本金：`购入成本 × 数量`。
- 预计到手：未售出记录按当前计算值，已售出记录按售出快照。
- 已实现盈利：只统计已售出记录。
- 总盈利：已实现盈利 + 未售出记录的预计盈利。

游戏掉落成本为 `0` 的物品会正常计入数量，本金为 `0`。

## Steam 加速器 / 代理配置

本工具是本地 Python 程序直接访问 Steam 网页接口，例如：

```text
https://steamcommunity.com/inventory/...
https://steamcommunity.com/market/...
```

因此，“打开游戏加速器”不一定等于本工具已经被加速。

推荐使用能提供本机 HTTP 代理端口的工具，例如 Clash / Mihomo / Watt Toolkit / Steam++，然后在设置里填写：

```text
http://127.0.0.1:7890
```

端口以代理工具实际显示为准。

UU 加速器通常主要加速游戏或 Steam 客户端流量，不一定会接管 Python 程序访问 `steamcommunity.com` 的请求。如果使用 UU 时出现 `ConnectionResetError(10054)`、连接超时、库存加载失败等问题，建议：

1. 在 UU 中选择 Steam 社区 / Steam 市场 / Steam 商店相关加速项，而不是只加速 CS2。
2. 如果 UU 没有明确提供 `127.0.0.1:端口` 形式的 HTTP 代理，本工具里的代理地址保持为空。
3. HTTPS 校验默认开启。只有在可信本机代理重签证书导致证书错误时，才临时关闭。
4. 如果仍然失败，建议改用带本地 HTTP 代理端口的工具。

## 自动确认说明

自动确认需要 Steam Guard `maFile`，且文件内必须包含：

```text
identity_secret
device_id
```

普通手机 Steam 令牌不会自动在电脑生成 `maFile`。

注意：`maFile` 等同于移动令牌核心密钥。泄露后账号风险很高。不要上传到 Git，不要发给别人，不要放进 Release 包。

## Docker 运行

```bash
docker compose up -d --build
```

访问：

```text
http://127.0.0.1:8777
```

远程访问前务必设置强密码，不建议直接暴露到公网。

## 本地数据与安全

以下文件包含账号、令牌、Cookie、个人配置或交易数据，已被 `.gitignore` 排除，禁止提交或分享：

```text
secret.json
steam_login.json
steamguard.json
*.maFile
watchlist.json
settings.json
operations.json
price_cache.json
recommendations.sqlite3*
config.json
data/
```

如果曾经把账号密码、Cookie、Steam API Key 或 `maFile` 发给别人，建议立即修改 Steam 密码、重新生成 API Key，并检查移动令牌安全。

## 项目文件

- `app.py`：Flask 后端、任务、同步和定价逻辑。
- `steam_session.py`：Steam 登录、库存、市场、确认接口。
- `index.html`：本地 Web 管理界面。
- `启动倒货台.bat`：Windows 一键启动脚本。
- `start.bat` / `launcher.py`：免安装运行入口。
- `recommendations.html`：跨平台研究界面。
- `market_sources.py` / `market_recommendations.py` / `buff_access.py`：报价、曲线、分析及访问保护。
- `使用说明.html` / `docs/quick-start.md`：使用与数据迁移说明。
- `requirements.txt`：Python 依赖。
- `Dockerfile` / `docker-compose.yml`：容器部署配置。
- `test_*.py`：离线回归测试。

## 测试

```bash
python test_steam_session.py
python test_multigame.py
python test_price_fallback.py
python test_sold_sync.py
python test_partial_relist.py
python test_steam_search_gate.py
```

## 风险提示

Steam 接口和市场页面可能随时调整；批量市场操作可能触发限流或账号风控。请先小批量测试，并自行承担使用风险。

本项目与 Valve、Steam、网易 BUFF 无官方关联。

## License

本项目采用 [MITNC-1.0](LICENSE) 许可证，包含 Anthropic 排除条款。

## MITNC-1.0 license notice

Original work owned by coderscsy is licensed under [MIT + NO CLAUDE (MITNC-1.0)](LICENSE). Third-party components and assets retain their original licenses and notices. Permissions already granted for earlier releases remain in effect.

MITNC-1.0 是包含 Anthropic 排除条款的自定义源码可用许可证，并非标准 MIT 或 OSI 认可的开源许可证。SPDX 标识为 `LicenseRef-MITNC-1.0`。第三方代码与素材保留原许可；本次变更不撤销先前版本已授予的权利。
