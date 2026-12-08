# 邻炉共享·面包余量预约到点

社区 5 家面包房的志愿者按品类、距离和领取班次发布余量。停电闭店和临时志愿者缺岗会撤销窗口，接线员需即时迁移已预约的领取人。

## 本地运行

运行环境为 Python 3.11.2。只使用标准库，SQLite 以 WAL 模式保存状态。

```sh
python3 -m app seed
python3 -m app demo
python3 -m app deltas --limit 4
python3 -m app --actor demo-viewer --role viewer search examples/query.json
python3 -m app --actor demo-viewer --role viewer search examples/dirty-query.json
python3 -m app operate examples/operation.json --key sample-operation
python3 -m unittest
```

正常样例首条结果为 `MP-01`。异常样例命令报告结构化输入错误。

## 复盘：45% 到 85% 与同一套品类构成

`python3 -m app retro-seed` 播种恰好 6 万次确定性曝光：老班九成在酥点、
新班九成在面包，两班品类到点率同为酥点 40%、面包 90%，总率分别为 45% 与
85%（辛普森悖论，差额全部来自品类构成）。

```sh
python3 -m app retro-seed                      # 播种、发布 v1、标出 balanced 构成
python3 -m app retro-current                   # 当前版本与已标出构成
python3 -m app retro-analyze examples/retro-composition.json
echo '{"composition":{"酥点":0.8,"面包":0.2},"volume":10000}' | python3 -m app retro-analyze -
python3 -m app retro-select examples/retro-composition.json --key select-balanced
python3 -m app retro-bench --iterations 200    # p95 读取 ≤300ms、峰值内存 ≤256MB 的自测
```

分析对两个班次套用**同一套**品类构成做直接标准化，返回两版到点率、差额、
构成/品类内分解，以及按 `volume × 酥点占比` 取整的酥点留货量。旧曝光固化
补录当时的班次与品类，版本快照不可变；补录按完整批次入版、重试不重复计数、
发布 CAS 失败保留旧版结果。字段与并发语义见 [docs/retro.md](docs/retro.md)。

## 业务流程

- 15:30 读取合作门店口径，确认日末面包按批次领用。
- 16:00 以位置、面包类型和可到时段查询，查看三路召回来源。
- 16:05 为家庭 HN-18 预约两份当天面包并返回窗口编号。
- 16:15 收到西街站 18:00 前临时闭店通知，在线检索立即隐藏该窗口。
- 16:18 在附近窗口有效空量内迁移已预约件数，原预约号码保留。
- 16:30 志愿者把新窗口、地址与预约号一次发给领取人。

## HTTP 服务

设置三个不同的 CATALOG_*_TOKEN 后运行 `python3 -m app serve --seed`。使用 Docker 时，也可运行 `docker compose up --build`。默认绑定同机的 8000 端口。

可用接口见 [HTTP 字段](docs/http.md)，上线与回滚规则见 [变更发布](docs/releases.md)。
