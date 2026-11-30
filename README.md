# 无线话筒配频 API（FastAPI + SQLite）

演出中无线话筒主频受干扰时，音响师按话筒号即时领取合规备频。服务在开场时
计算**本场最少要预留的备频集合**，领频/借频全过程落 SQLite，可在 `/docs`
（Swagger UI）直接填参操作。

## 约束规则（频率均为整数 kHz）

1. 同场 2～6 支话筒；每支上报主频和各自可用的空闲备频，全场合计**最多 12 个
   不同频点**。
2. 在用频点两两至少隔开保护间隔 `protection_khz`。
3. 任意两支的三阶互调产物 `2f1−f2` 与 `2f2−f1`，与第三支在用频点也至少隔开
   保护间隔（只对产生该产物的一对之外的第三支校验）。
4. 备频预留方案（开场求解）保证：**任意一支先领并改用备频后，无论下一支故障
   的是谁，都能领到合规频点，且第一支无需再改频**。取满足条件的最小频点集合。
5. 按话筒号逐支签发，**每场最多两支**；同一话筒重报返回原回执（幂等）。
6. 首支领频后、第二支领频前，邻厅可申请借走一个**未用预留频点**。仅当借出后
   任意可能的第二支故障仍有合规频点可领时才放行；否则拒绝并返回会缺频的话筒
   号。借出后只从剩余预留频点签发。
7. 开场配不出（主频本身违规、某支无备频、无可行预留子集）→ `solvable=false`
   并给出 `reason`，本场所有领频请求返回 409。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/shows` | 建场：校验并求最小预留；无解也落库，`solvable=false` |
| `GET` | `/shows/{id}` | 查场：预留、已签回执、借频记录、剩余预留、当前在用频点 |
| `POST` | `/shows/{id}/claims` | 按话筒号领频（body `{"mic": 1}`），重报返回原回执 |
| `POST` | `/shows/{id}/borrow` | 邻厅借频；可指定 `frequency_khz` 或留空由 API 选点 |
| `GET` | `/health` | 健康检查 |

签发策略为确定性的**最低合规 kHz**（候选按升序取第一个通过校验的频点），便于
重放与对账。

## 并发语义

领频/借频都是"读状态 → 校验 → 写入"的临界区。所有请求事务以
`BEGIN IMMEDIATE` 开启（见 `app/db.py`）：事务一开始就取得 SQLite **文件级
写锁**，配合 `busy_timeout = 30s` 让并发写者排队等待而不是报
`database is locked`；WAL 模式下读操作不被写操作阻塞。因此同一场的并发请求，
其结果必然等价于某种**逐笔办理**的顺序（可串行化），多线程、多进程
（`uvicorn --workers N` 或多容器挂载同一 SQLite 卷）下都一样成立：

- 借频先提交，领频就从剩余预留频点里选；第二张领频回执先签发，这笔借频即被
  拒（窗口已关），不会发出同一个频点；
- 两笔借频按**已借出记录累计核查**：单独借都可行、一起借会借光某支话筒备频
  时，后提交的那笔被拒，响应给出 `reason` 和缺频筒号 `shortfall_mics`；
- 同一话筒并发重报只产生一张回执（`(show_id, mic)` 唯一约束兜底，冲突时重取
  原回执而非报错），服务重启后凭原回执号重取（数据在 SQLite 卷上持久化）。

## 本地运行

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
# 打开 http://localhost:8000/docs
```

SQLite 路径由 `MIC_DB_PATH`（默认 `./data/mics.db`）或 `MIC_DB_URL` 控制。

## Docker Compose

```bash
docker compose up --build
# API: http://localhost:8000 ，文档: http://localhost:8000/docs
# SQLite 数据持久化在命名卷 mic_data（容器内 /data/mics.db）
```

## 测试

```bash
pip install -r requirements-dev.txt
pytest -q
```

- `tests/test_api.py`：15 项端到端功能测试；
- `tests/test_concurrency.py`：进程内并发测试（同筒重报、领频/借频抢点、两笔
  借频累计核查、借频窗口、重启重取），并发结果对照两种逐笔办理的重放；
- `tests/test_multiprocess.py`：多进程并发测试（两个 uvicorn 进程共用一个
  SQLite 文件，覆盖同样的竞态与重启场景）。

`demo.sh` 演示基本流程；`demo_concurrency.sh` 对运行中的服务演示上述三种并发
情形（`BASE=http://127.0.0.1:8000 bash demo_concurrency.sh`）。

## 目录

```
app/
  allocation.py   # 合规校验（间距+IMD3）、最小预留搜索（最小子集枚举）
  models.py       # SQLAlchemy 模型：shows / claims / borrows
  schemas.py      # Pydantic 请求/响应模型与入参校验
  main.py         # FastAPI 路由与领频/借频运行时逻辑
  db.py           # SQLite engine/session（BEGIN IMMEDIATE + busy_timeout + WAL）
tests/test_api.py          # 15 项端到端功能测试
tests/test_concurrency.py  # 进程内并发测试
tests/test_multiprocess.py # 多进程共享 SQLite 卷并发测试
docker-compose.yml / Dockerfile
```

## 算法说明

- `compliant(freqs, p)`：先做两两间距，再对每对 `(f1,f2)` 的两个互调产物，
  逐一与第三支频点比间距。
- 最小预留：备频池 ≤12 点，按子集大小从小到大枚举（下限为话筒数，因为每支
  至少要能被服务一次），第一个通过 `reserve_feasible` 的子集即最小预留。
- `reserve_feasible`：对每个首故障筒 `a` 枚举其可用预留点 `x_a`，要求换频后
  在用集合合规，且其余每一支 `c` 都能在不再动用 `x_a` 的前提下领到合规频点
  （`x_a` 固定，模拟"第一支不再改频"）。
- 借频可行性：首支已签发的频点视为固定，对拟借点做假设性移除后，逐支检查
  潜在第二故障筒是否仍存在合规选项；全部通过才放行，否则收集缺频筒号返回。
