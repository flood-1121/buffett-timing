# 巴菲特建仓时机模拟（A1 版）

部署于甲骨文 A1（buffett.fastenfrank.shop），多维指标模拟巴菲特大势建仓评分。

- `compute.py` — 评分计算（数据抓取与指标合成）
- `server.py` — Web 服务（127.0.0.1:8080，Caddy 反代 HTTPS；/api/refresh 单飞锁+限流）
- `index.html` — 前端页面
- `berkshire.json` / `episodes.json` — 伯克希尔现金与历史建仓 数据
- `systemd/` — buffett.service / buffett-refresh.service / buffett-refresh.timer（每日 02:00 UTC 刷新）

运行数据（data/dashboard_data.json 等）为运行时生成，不入仓库。
2027-01-01 自 A1 /opt/buffett 导出同步。
