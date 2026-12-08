# 复盘：品类构成标准化与酥点留货量

老班九成曝光在酥点、新班九成在面包；两个班次的**品类到点率没有变化**
（酥点 40%、面包 90%），总到点率却从 45% 跳到 85%。这是品类构成造成的
辛普森悖论：总率是构成加权结果，不能直接拿来比较两个班次的履约能力。

## 标准场景（六万次曝光）

`python3 -m app retro-seed` 会用确定性数据写入恰好 60,000 条曝光并发布第 1 版：

| 班次 | 酥点曝光（到点） | 面包曝光（到点） | 总到点率 |
|---|---|---|---|
| 老班 old（酥点九成） | 27,000（10,800，40%） | 3,000（2,700，90%） | 13,500 / 30,000 = **45%** |
| 新班 new（面包九成） | 3,000（1,200，40%） | 27,000（24,300，90%） | 25,500 / 30,000 = **85%** |

品类到点率在两班完全一致；40 个百分点的总率差全部来自构成
（构成效应 +0.40，品类内率效应 0.00）。

## 同一套品类构成

补货员选定一套权重 `w = {pastry: w₁, bread: w₂}`（和为 1），对两个班次做
直接标准化：

```
R_老(w) = w_酥点 × r_老,酥点 + w_面包 × r_老,面包
R_新(w) = w_新,酥点 × r_新,酥点 + w_面包 × r_新,面包
差额   = R_新(w) − R_老(w)
```

内置三套预置构成：

| preset | 酥点/面包 | 两版标准化率（老/新） | 差额 | 6 万计划量下酥点留货 |
|---|---|---|---|---|
| `old_mix` | 0.9 / 0.1 | 0.45 / 0.45 | 0 | 54,000 |
| `new_mix` | 0.1 / 0.9 | 0.85 / 0.85 | 0 | 6,000 |
| `balanced` | 0.5 / 0.5 | 0.65 / 0.65 | 0 | 30,000 |

标准数据里品类率两班相同，因此**任何同一套构成下两版率都相等、差额为 0**：
45% 与 85% 的跳变是排班构成变化，不是到点能力变化。

酥点留货量按所选构成的酥点占比乘以明天计划曝光量（缺省取该版记录总数），
四舍五入到整份：

```
酥点留货量 = round_half_up(volume × w[pastry])
```

报告同时给出酥点品类到点率与预期到点份数，供排班与备货复核。

## 历史口径

每条曝光在补录时固化 `shift`（`old`/`new`，接受 `老班`/`新班` 别名）与
`category`（`pastry`/`bread`，接受 `酥点`/`面包` 等别名）。发布版本把
班次×品类聚合快照写入 `retro_version_strata`，之后的补录、别名或构成调整
都不会改写旧版本；分析指定 `version` 读取的是当时快照——旧曝光始终按当时
品类计算。

## 终端用法

```sh
# 一键播种 6 万标准场景、发布 v1 并标出 balanced 构成
python3 -m app retro-seed
python3 -m app retro-seed --composition old_mix --volume 30000

# 查看当前发布版与被标出的构成
python3 -m app retro-current

# 只做标准化分析（不标记）；composition 可用预置名或权重对象（中文键亦可）
echo '{"composition":"balanced","volume":60000}' | python3 -m app retro-analyze -
echo '{"composition":{"酥点":0.8,"面包":0.2},"volume":10000}' | python3 -m app retro-analyze -
python3 -m app retro-analyze examples/retro-composition.json

# 标出所选构成并持久化（补货员决策），变更命令需要 --key 重试键
python3 -m app retro-select examples/retro-composition.json --key select-balanced

# 补录一个完整批次（同 batch_id 同内容重放幂等；同键异内容 409）
python3 -m app --role editor retro-backfill examples/retro-backfill.json --key bf-001

# 分块补录：先 complete=false 暂存，补齐 declared_count 后封存
python3 -m app --role editor retro-backfill chunk-1.json --key chunk-1
python3 -m app --role editor retro-seal '{"batch_id":"BIG","declared_count":60000}' --key seal-big

# 发布分析版本：expected_version 做 CAS；省略则以当前 live 为准
python3 -m app --role publisher retro-publish '{"expected_version":1}' --key pub-002

# 性能自测：p95 读取毫秒数与进程峰值内存
python3 -m app retro-bench --iterations 200
```

## HTTP 接口

所有 `/v1/retro/*` 路由都需要 Bearer 凭据；读取任意角色可用，补录/封存/
标记构成需要 editor 及以上，发布需要 publisher。`/v1/retrospective/*` 与
`/v1/composition/*` 是同一组接口的别名。变更请求需带 `Idempotency-Key`。

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/v1/retro/current` | 当前发布版本摘要与被标出的构成 |
| GET | `/v1/retro/bench?iterations=200` | 读取 p95/p99 延迟与峰值内存 |
| POST | `/v1/retro/analyze` | 同一构成下两版标准化率、差额、分解与留货量 |
| POST | `/v1/retro/select` | 标出所选构成并持久化决策（需键） |
| POST | `/v1/retro/backfill` | 补录完整批次或分块（需键） |
| POST | `/v1/retro/seal` | 封存分块批次（需键） |
| POST | `/v1/retro/publish` | CAS 发布新版本快照（需键，publisher） |

## 并发与一致性

* **完整记录才入版**：补录批次在一个事务内写入；发布只收录
  `status='complete'` 的批次，并逐批重算行数与校验和，清单不符即冲突。
  未封存的分块永远不进入聚合。
* **重试不重复计数**：`(actor, Idempotency-Key)` 对相同动作与载荷缓存原
  响应（并发相同重试共享一次结果、一条审计）；曝光主键 `exposure_id` 加
  `INSERT OR IGNORE` 让绕过命令层的重放也不产生重复行。同键换内容返回 409。
* **发布失败保留旧版**：CAS 校验、批次校验、版本行、聚合快照与 live 指针
  在同一个写事务内；竞争失败抛 409，任何异常都回滚，`retro_live` 仍指向
  旧版本，`retro-current` 与旧版分析结果不变。
* **性能**：统计全部下推为 `(shift, category)` 与版本快照上的 SQLite 聚合，
  读取不把 6 万行装入 Python。标准场景实测（本机容器）200 次读取
  p95 ≈ 1–2 ms（限 300 ms），CLI 进程峰值 RSS ≈ 23 MB（限 256 MB）。

测试见 `tests/test_retro.py`（15 个用例，含精确数字、并发、故障保留与
6 万行性能/内存门槛的子进程校验）。
