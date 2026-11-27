# 道岔巡检供数网页（Flask + SQLite）

车间交月报场景：同一道岔即使被多个工班巡检，在一个车间当月也只算**一台**。
本项目用 Flask 提供补录/撤回/划转网页，用 SQLite 保存一个月的巡检与**预计算台数**。

## 功能与业务规则

| 需求 | 实现方式 |
| --- | --- |
| 预设车间和工班 | `app/db.py` 中 3 个车间、6 个工班，启动时幂等写入 |
| 填记录号、工班、道岔号补录 | 首页表单 `POST /inspections`；记录号为主键 |
| 按记录号撤回 | 首页表单 `POST /withdraw`；撤回后状态置 `WITHDRAWN`，记录号保留 |
| 同一笔重送不重复入账 | 记录号命中有效记录即返回 `DUPLICATE`，只追加流水、不改台数；已撤回的记录号重送则原地恢复 |
| 网页显示现行工班归属 | 首页“现行工班归属”表，实时读 `team.workshop_id` |
| 直接读取各车间已算好的去重台数 | `workshop_count` 预计算表，页面只读它；`switch_ref` 维护“车间×道岔”引用数，保证台数增量正确 |
| 工班划给另一车间，本月巡检随班划转 | 划转两阶段：准备（只读预计算）→ 生效（单写事务增量更新） |
| 准备期间仍能补录/撤回 | 准备只生成 `PENDING` 划转单，不锁数据；每笔改动照常入账，并把当时归属下台数快照写入流水，同时挂到挂起划转单 |
| 生效须算上此前已入账的改动 | 生效时校验流水水位 `ledger_seq`：准备后有任何改动则划转作废（FAILED），要求重新准备；重新准备会把最新改动计入方案 |
| 不在写事务里重扫巡检明细 | 生效事务只操作 `switch_ref / workshop_count / team / transfer / meta`，不查询 `inspection` 表 |
| 划转失败仍按原归属供数，改动不撤销 | 失败只更新划转单状态为 `FAILED`，归属与台数不动；巡检流水一条不回滚 |
| 每笔改动与当时归属下台数一起入账 | `inspection_ledger` 每行含 `workshop_id`（当时归属）与 `workshop_count_after`（台数快照） |

### 划转两阶段说明

1. **准备 `POST /transfers/prepare`**：在短事务里预计算本工班当月每台道岔的引用数、
   源车间是否丢台、目标车间是否新增，方案存入 `transfer.detail`，记录准备时水位 `prepare_seq`。
2. **生效 `POST /transfers/<id>/apply`**：
   - 校验水位与工班归属；
   - 按预计算方案在**一个写事务**里增量更新 `switch_ref`/`workshop_count`，
     并同时更新 `team.workshop_id` 与划转单状态（EFFECTIVE）；
   - 全程不扫描 `inspection` 明细表。
3. 准备后若有补录/撤回，水位变化使旧单作废，页面提示重新准备。
4. “模拟失败”按钮（`force_fail=1`）用于演示失败语义：仅把划转单置 FAILED，数据维持原状。

## 目录结构

```
app/
  __init__.py        Flask 工厂与 HTTP 路由
  db.py              SQLite 连接、建表、预设数据
  services.py        补录/撤回/划转/查询的全部业务逻辑（事务边界在此）
  seed.py            演示种子数据（仅空库时写入）
  templates/index.html
  static/style.css
tests/test_services.py  关键功能自测（9 个用例）
Dockerfile
docker-compose.yml
requirements.txt
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000
```

- 数据库在命名卷 `inspection-data` 的 `/data/inspection.db`，容器重建数据不丢。
- 环境变量：
  - `INSPECTION_DB`：数据库路径（默认 `/data/inspection.db`）。
  - `INSPECTION_MONTH`：统计月份，形如 `2026-11`；留空则取系统当月。
- 健康检查：`GET /healthz`。

## 不用 Docker 的本地运行

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
export INSPECTION_DB=data/inspection.db
python -m flask --app "app:create_app" run --host 0.0.0.0 --port 8000
```

## 自测

```bash
python -m unittest discover -s tests -v
```

覆盖：车间内跨工班去重、跨车间同号分别计数、重送幂等、撤回减台时机、
撤回后重送恢复、划转正常路径、准备期改动导致生效作废、模拟失败不回滚、
流水快照与挂起划转单关联、页面读数取自预计算表。

## 网页操作样例

1. 打开首页即可看到 3 个车间的去重台数（种子数据：一车间 3、二车间 2、三车间 2）。
2. “补录巡检”填记录号 `JL-2026-0100`、工班选一工班、道岔号 `105#`，提交后一车间台数 +1。
3. 用同一记录号再提交一次，页面提示按幂等处理、未重复入账。
4. “按记录号撤回”输入 `JL-2026-0002`：该道岔另有工班在巡，台数不变；
   再撤回 `JL-2026-0003`，最后一笔引用消失，台数 -1。
5. “工班划转车间”选一工班 → 二车间，点“准备划转”；准备期间可继续补录/撤回。
6. 若准备后有过改动，点“确认生效”会提示水位变化、划转作废；重新准备后再生效即可。
7. “模拟失败”可演示失败语义：归属与台数保持不变，已入账改动不撤销。
8. 页面底部流水表显示每笔改动的事件、当时归属工班/车间与台数快照。
