# 巡演座位分区对比

巡演团队的三人声场联调组的纯后端工作流。卸车后按座区登记语音清晰度，前沿、中场、后沿和侧楼层各有缺席测点。原表以任意基准区比较，基线一换差值命名就错，房间衰减对后区的作用又被主效应掩盖。交接 Helmert 座区对比、混响交互项、各区与前序座区的平均差和稀疏测点复核名单。

## 本机启动

```bash
cp .env.example .env
docker compose up -d --build --wait
curl --fail http://127.0.0.1:18276/healthz
curl --fail http://127.0.0.1:18276/api/workflow
```

直接访问 API 使用端口 19276，通过网关使用 18276，PostgreSQL 映射至 17776。所有对外端口绑定到回环地址。`/openapi.json` 提供请求与响应结构。Redis、PostgreSQL、API、后台作业和 Nginx 网关各自带健康检查。

首次启动会按 `SEED_DEMO=true` 准备 `tour-venue-speech-v25.csv` 的合成观测及三种角色。可在容器里执行 `docker compose exec -T backend python -m scripts.seed_demo` 重跑装载。密码 `Local-theater-2026!` 仅供本地演示。非演示部署应设置独立的 `JWT_SECRET` 和 `POSTGRES_PASSWORD`，禁用 `SEED_DEMO`，并按部署环境配置 TLS。手工清理使用 `docker compose down`。只有明确要清除本地数据时才加 `-v`。

| 用户 | 角色权限 |
|---|---|
| analyst | 导入观测、提交计算、浏览并下载已发布产物 |
| reviewer | 审核门槛、记录最终结论、读取审计、下载已发布产物 |
| reader | 查看观测、运行摘要和已发布产物 |

## 按班次交接

1. 分析员在 08:30 从 `POST /api/auth/login` 获得令牌。
2. 值班员通过 `GET /api/seat-speech-probes` 定位 `tour-venue-speech-v25.csv`。自有批次通过 `POST /api/seat-speech-probes` 以名称和 JSON 行导入。
3. 通过 `POST /api/runs` 提交 `dataset_id` 及可选 `parameters`。重复请求复用 `Idempotency-Key`。
4. 运行从 `queued` 进入 `running`，最终保存 `succeeded` 或 `failed`。使用 `GET /api/runs/{id}` 获取结果。该结果的 `handoff.review_ids` 列出待复核项。
5. 审核员检查 Helmert 对比编码 指标 `supported_zone_share`。门槛为 ≥ 0.8，低质量输出只能拒绝。
6. 审核员向 `PUT /api/runs/{id}/review` 写入 `approve` 或 `reject` 及说明。
7. 下游从 `GET /api/runs/{id}/release` 取带输入 SHA-256 的发布清单，并从同前缀的 `release.csv` 获取观测级或特征级交付。

登录请求样例

```bash
curl --fail http://127.0.0.1:18276/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"analyst","password":"Local-theater-2026!"}'
```

后续请求需提供 `Authorization: Bearer <access_token>`。读接口使用 `limit`、`offset` 分页。数据名称在同一工程内唯一，重复上传相同内容返回同一批次 ID。

## 业务发布接口

审批通过后，`GET /api/runs/{id}/release/seating-contrasts` 发布巡演座位分区对比的交接结果，主字段为 `zone_mean_gap_db`。
参数 `mode=all|routine|review` 用于筛选，`limit` 和 `offset` 用于分页。可通过 `fields=id,zone_mean_gap_db` 选择交付字段。
按 `seat_zone` 返回分组数量和复核数，可把 `group_totals` 中的键传给 `group` 取得组内分页。
响应包含原始观测批次 SHA-256，便于下游追踪。

## 多场合批、场馆归档与仪器校准

巡演要把多场（多个观测批次）测点合并后一次拟合座区清晰度。在原有单批次流程之上新增了三条业务链路，全部沿用同一套 Helmert/Ridge 算法，保证合并结果与“先更正原表、再一次拟合”逐值一致。

### 多场合批拟合

`POST /api/runs` 的请求体在原有 `dataset_id` 之外新增 `dataset_ids`（按提交顺序合并，最多 20 个批次；`batch_ids` 为等价别名，重复引用自动去重）。单批次仍可只传 `dataset_id`。

- 合并行按批次顺序拼接，`decay_s` 的中心化基准取**全部合批行的混响中位数**（`diagnostics.baseline_decay_seconds`），不是各批次各自的中位数。
- `diagnostics` 额外发布 `contrast_coefficients`、`decay_coefficient`、`interaction_coefficients`（三个 Helmert 交互系数），可直接与更正原表后的一次拟合对照。
- 运行报告新增 `lineage`（每批 `dataset_id/name/state/source/row_count/checksum/calibrations_applied`）与 `basis`（实际使用的仪器偏差与校准记录号）；单批次的 `dataset_sha256` 仍是原批次校验和，多批次为按批次谱系计算的复合 SHA-256。
- 批次计入由 `run_batches` 账本保证：`(run_id, dataset_id)` 主键与 `(run_id, position)` 唯一约束使每批在一次运行中完整计入一次；取数时按数据集 id 顺序加行锁，与归档清表串行。

### 场馆归档（逐点原表清退）

`POST /api/seat-speech-probes/{dataset_id}/archive`（analyst；幂等，重复归档返回同一 archived 视图），别名 `POST /api/datasets/{dataset_id}/archive`。

- 归档事务内对数据集行加锁，置 `state='archived'`、`archived_at`、`archived_by`，并把 live 逐点原表 `datasets.rows` 置空；`GET /api/seat-speech-probes/{id}` 对归档批次只返回 `state=archived` 与空 `preview`，不再暴露逐点数据。
- 归档时把原表封存到 `datasets.archive_rows` 作为合批谱系依据：已归档场馆仍可与在测批次混用参与合并，且晚到校准仍能在拟合时按固定偏差补正；并发归档与取数由同一把行锁串行化。

### 晚到的仪器校准记录

`POST /api/calibrations`（analyst，支持 `Idempotency-Key` 重试回放）登记一台仪器的固定清晰度偏差：

```bash
curl --fail http://127.0.0.1:18276/api/calibrations \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"instrument_id":"METER-07","bias_db":1.35,"record_no":"CAL-2026-07","note":"晚到校准"}'
```

- 观测行用 `instrument_id` 标识仪器（兼容旧列名 `device_id`、`meter_id`、`instrument`；校准入参同样接受 `clarity_bias_db`/`fixed_bias_db` 与 `calibration_no`/`code` 别名）。
- 每台仪器以最新一条校准记录的 `bias_db` 为生效固定偏差，拟合前对该仪器的全部测点执行 `clarity_db + bias_db`；校准记录晚于归档或导入到达也同样生效。`GET /api/calibrations` 分页列出，`GET /api/calibrations/{id}` 回读；别名路径 `/api/instrument-calibrations`、`/api/calibration-records` 等价。

### 补正生效后的交接生命周期

校准记录生效时，所有已成功且 `report.basis.instrument_ids` 含该仪器的旧拟合被标记 `superseded_at/superseded_reason`：

- `GET /api/runs/{id}` 仍可凭原运行号回读**当时依据**（冻结的 report、artifact、lineage、basis 与输入 SHA-256），reader/analyst/reviewer 均可读。
- 旧拟合的新交接一律停止：`GET /api/runs/{id}/release`、`/release.csv`、`/release/seating-contrasts` 返回 `409 handoff_superseded`（响应 `details` 给出原因与重算入口）；对尚未审核的旧运行执行 `PUT /api/runs/{id}/review` 批准会返回 `409 run_superseded`。已终审的记录保持不可变。
- 分析员用同一批数据重算：`POST /api/runs` 重新提交 `dataset_ids`，或 `POST /api/runs/{run_id}/recalculate`（可带可选 `parameters` 覆盖，复用原批次与当前校准基准）。新运行审核通过后其 release 通道恢复；旧运行的 release 保持关闭。

### 验证

- 纯规则与契约测试（无需数据库）：`cd backend && /opt/solo2611/python/bin/python -m pytest tests -q`。
- 端到端 86 项检查（真实 HTTP + PostgreSQL 断言，覆盖合批等价、归档清表、晚到校准、补正停发/回读/重算恢复、6 路并发归档与合批）：先按上文启动 Compose，再

```bash
E2E_BASE_URL=http://127.0.0.1:19276 \
E2E_PG_DSN='postgresql://lab:local-lab-only@127.0.0.1:17776/lab' \
  python backend/scripts/verify_merge_flow.py
```

本地无 Docker 时可用解包的 PostgreSQL/Redis（信任库、自定义端口）并通过 `E2E_BASE_URL`/`E2E_PG_DSN` 指向即可。

## 观测与算法

每行均需提供批次内唯一的 `id`。范围、参数默认值和错误由 `/api/workflow` 与 API 共同约束。

| 字段 | 输入范围 |
|---|---|
| `seat_zone` | 类别字符串 |
| `decay_s` | 0.1–8 |
| `clarity_db` | -30–40 |

调优字段为 `minimum_zone_size`。可查阅 `backend/src/domain/algorithm.py` 中的拟合、指标和导出字段。`fixture.py` 固定模拟数据随机种子，作业保存输入哈希及算法参数。演示数据用于验证代码和交接流程，门槛为该模拟团队的验收设置。

## 源码

- `backend/src/domain/` 定义观测、算法、复核门槛和样本。
- `backend/src/routes/`、`schemas/`、`services/`、`models/` 分别处理 HTTP、数据结构、业务和查询。
- `backend/src/worker.py` 执行后台任务。PostgreSQL 保存队列和领取租约，Redis 加速唤醒并执行请求配额。
- `backend/migrations/` 保存数据库约束（`003_merge_calibration_archive.sql` 增加合批账本、校准记录、归档生命周期与补正取代标记）。角色、作业状态及审核枚举同时见 `backend/src/enums.py`。
- 合批/校准领域逻辑在 `backend/src/domain/calibration.py`，批次账本与校准查询在 `backend/src/models/run_batches.py`、`backend/src/models/calibrations.py`；`backend/tests/` 为无外部依赖的契约/数值测试，`backend/scripts/verify_merge_flow.py` 为端到端核验脚本。

本地开发可在宿主机运行 Python 3.11。安装 `backend/requirements.txt` 并设置 `DATABASE_URL`、`REDIS_URL`、`JWT_SECRET` 后，在 `backend/` 执行 `uvicorn src.app:app` 及 `python -m src.worker`。也可以直接通过 Compose 验证完整工作流。

License: MIT
