# HTTP 字段

启动前设置 CATALOG_VIEWER_TOKEN、CATALOG_EDITOR_TOKEN 和 CATALOG_PUBLISHER_TOKEN，三个值须各不相同且至少 24 字符。
通过 Authorization: Bearer … 传递凭据。服务监听回环地址时，可直接从同机调用。各角色可用 CATALOG_<ROLE>_ACTOR 绑定稳定业务账号。

| 方法 | 路径 | 输入或作用 |
|---|---|---|
| GET | /healthz | 运行时版本、SQLite 日志模式和当前发布 |
| GET | /v1/profile | 项目场景、查询样例和操作名称 |
| POST | /v1/search | query 对象和可选 observe 布尔值，记录曝光后返回 impression_id |
| POST | /v1/feedback | impression_id、item_id、event |
| GET | /v1/deltas | after、ceiling、limit，游标页只含变更元数据 |
| GET | /v1/releases | 版本、策略摘要和草稿状态 |
| POST | /v1/preview | revision、可选 examples 数组 |
| POST | /v1/ingest | 一个或多个具备 id 和单调 sequence 的 events |
| POST | /v1/stage | policy 对象 |
| POST | /v1/publish | revision、expected_generation、可选校验字段 |
| POST | /v1/rollback | expected_generation、target_generation |
| POST | /v1/operate | command、payload、expected_generation |
| GET | /v1/audit | after |
| GET | /v1/measurements | generation |
| GET | /v1/retro/current | 复盘当前发布版本与已标出的品类构成 |
| GET | /v1/retro/bench | iterations，读取 p95 延迟与峰值内存 |
| POST | /v1/retro/analyze | composition（预置名或品类权重）、可选 version、volume |
| POST | /v1/retro/select | 标出所选品类构成并计算两版率、差额与酥点留货量 |
| POST | /v1/retro/backfill | batch_id、records、可选 declared_count/complete |
| POST | /v1/retro/seal | 封存分块补录批次 |
| POST | /v1/retro/publish | expected_version CAS、reason |

复盘接口的 `/v1/retrospective/*` 与 `/v1/composition/*` 为别名。复盘读取任意
角色可访问；补录、封存、选择构成需 editor；发布需 publisher。详见
[复盘与品类构成](retro.md)。

变更请求需指定 Idempotency-Key。同账号使用相同键重放内容会读回原结果。换内容须换键。
输入错误、未授权、版本冲突分别返回 400、401/403、409。错误响应带 error 和 message。
