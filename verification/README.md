# 实测留档

本目录保存本次完工前的真实运行记录（构建沙箱无 Docker 守护进程，故在用户态解压的
PostgreSQL 16.2 + Python 3.11 虚拟环境中，用与容器内相同的 SQL 初始化脚本和相同的
Flask/Gunicorn 代码完成验证；`docker compose config` 已用 Compose v2.39.1 校验通过；
`db/init/*.sql` 与 PostgreSQL 15 兼容）。

- `e2e_check.log` —— `scripts/e2e_check.py` 的 50 项断言结果：**50 通过 / 0 失败**。
  覆盖：外键初始 `NOT VALID`、缺单事件 409 拒收、正常上报 201、故障批第 2 条写入失败、
  部分隔离落库、补单后重试不重复隔离、整批退回被外键拦截/补齐后成功、VALIDATE 后
  `convalidated=true`、最终重试零隔离。
- `demo_walkthrough.log` —— `scripts/demo_walkthrough.sh` 的人工走查转录，含每步 HTTP
  状态、API 响应体和 `psql` 对 `pg_constraint` / 两张事件表的交叉核对。
- `seal_check.log` —— `scripts/seal_check.py` 的封单验收：**53 通过 / 0 失败**。
  覆盖封单 201 与清单内容、按 ID / 单号 / 普通 SQL 三种拒收、清单重复读取一致、
  已封单发布单的隔离事件退回被拒且留在隔离表、同单未提交上报下 try 模式提示重试、
  wait 模式等待后成功、wait 超时 503 且发布单保持接收、重复封单 409 清单不变。
- `demo_seal.log` —— `scripts/demo_seal.sh` 的封单交班走查转录：值班页“封单”按钮、
  `/duty?seal_view=1` 页面清单 `[1,2]`、封单后上报/普通 SQL 拒收、退回
  `return_blocked_sealed`、try 模式提示稍后重试、提交后封单清单 `[4,109]`、psql 核对
  `release_order_seals` / `release_order_seal_events`。

复现方式见仓库根 `README.md` 的「不用 Docker 的本地核验方式」。在装有 Docker 的环境中，
直接 `docker compose up --build` 后运行同一脚本即可（`BASE_URL=http://localhost:8000`）。
