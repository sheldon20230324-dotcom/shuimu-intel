# GoogleHydrogen 精选 · 水木情报局 (Shuimu Intel)

一个轻量、自托管、**零外部 AI 额度消耗**的个人高信噪比情报终端，整合 **GrokBot + Gemini 定时深挖报告（Google Drive / rclone 自动同步）** 与 **16 个免费公开 API/RSS 信息源**，通过单文件零依赖现代前端呈现。

## 核心特性

- **零依赖单文件交互前端（`static/index.html`）**
  - 内置定制 Google 四色 3D 互动 Logo（3D 眼神追踪 + 点击 Q 弹动效 + 明暗主题切换）
  - 6 个内置 Hash 路由二级页面：`#promo`（算力羊毛）、`#x-feed`（X 平台原推）、`#videos`（YouTube 视频）、`#intel`（4 栏核心情报流）、`#github`（AI GitHub 黑马）、`#kol`（宝藏 KOL 雷达）
- **纯 Python 无损解析引擎（`app/parser.py`）**
  - 不调用付费/限额大模型 API，直接无损提取 GrokBot 与 Gemini 定时报告
  - X 平台大 V 原推严格保留原话/忠实直译，隔离补充背景，不展示互动噪音数字
  - 24 小时新鲜度优先 + 5 坑位均衡规则自动生成「今日最有用 TOP 5」
  - 算力羊毛自动排雷过滤并精准补齐官方外链
  - GitHub 黑马严格筛选 AI 相关且带中文说明的高价值仓库
- **全自动采集与低成本自托管**
  - 支持 `rclone` 自动同步 Google Drive（自动将 Google Docs 导出为 `.md`）
  - 内置 16 个免费公开源（GitHub / Hacker News / OpenAI / Cloudflare / HuggingFace / DeepMind / Fed / CNBC / CoinDesk / YouTube RSS / CoinGecko / Polymarket）
  - FastAPI + SQLite (WAL) 仅占用 ~40MB 内存，配合 `systemd` 定时任务 + Cloudflare Tunnel 无公网端口裸奔即可 HTTPS 上线

## 项目结构

```text
shuimu-intel/
├── server.py             # FastAPI 主服务（首页、/api/home 聚合接口、/sm-admin 管理后台）
├── run_pipeline.py       # 定时全自动采集与无损入库主流程
├── app/
│   ├── config.py         # 环境变量配置
│   ├── db.py             # SQLite (WAL) 存储层
│   ├── parser.py         # 纯 Python 无损解析器与今日 TOP 5 规则引擎
│   ├── drive_sync.py     # Google Drive (rclone) 自动拉取同步
│   ├── collectors.py     # 16 个免费公开 API/RSS 采集器
│   └── cleaner.py        # 可选 LLM 清洗模块（默认关闭）
├── static/
│   ├── index.html        # 单文件零依赖主站前端（首页 + 6 个二级页）
│   └── admin.html        # 轻量化管理后台
├── requirements.txt
└── .env.example
```

## 快速启动

```bash
# 1. 创建虚拟环境并安装依赖
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt

# 2. 配置环境变量
cp .env.example .env
# 编辑 .env 设置 ADMIN_PASSWORD / WEBHOOK_TOKEN / SQLITE_DB_PATH

# 3. 运行一次采集与入库
python run_pipeline.py

# 4. 启动服务
uvicorn server:app --host 127.0.0.1 --port 8766
```

## License

MIT
