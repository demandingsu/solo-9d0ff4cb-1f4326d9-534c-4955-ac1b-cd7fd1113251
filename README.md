# 丝印工坊出片服务（ScreenShop）

红黑两色丝网印刷的 FastAPI 出片服务：整稿提交红黑矩形 → 自动栅格化两色色版 →
按可印格变化换号 → 编号校验签样 → 两色签齐后打包下载黑白 PNG 色版；
并提供**套准诊断 API**：机长在 `/docs` 上传与画布等大的白红黑试印图，
按当前签样版号搜索红黑版横纵 ±4 格内的全部偏移配对、列出合格配对并给校正方向。
数据保存在 SQLite，交付为可直接启动的 Docker Compose。

## 业务规则

1. **固定画布**：每单创建时确定宽高，每边 1–512 格，之后改稿不改画布。
2. **整稿提交**：每次提交都是一份完整图样，矩形按数组顺序**从底到顶**排列；
   红黑矩形共享同一条图层序列，重叠格归上层矩形所属色版；没有矩形覆盖的格为空白，任何色版都不印。
3. **全局遮挡**：红块压在黑块上时，被压格只属于红版，黑版少格；
   **红块移开后黑版可印格恢复，黑版同样需要换号重签**。
4. **编号规则**：每个色版各自维护单调递增编号，首稿为 1；
   改稿时只比较该色**可印格集合**（位图字节），有变才 `+1` 并清除该色签样，无变则保留编号与签样；
   **改回旧图样时编号继续递增、不复用旧号**。
5. **签样**：登记签样必须显式提交所认可的编号，只与该色当前编号一致才受理（409 拒收迟到/旧号签样）。
6. **打包**：红黑两色都对**当前编号**签齐后，才能下载同一稿件的两张色版 PNG（ZIP）。
7. **失败回滚**：改稿在单个 SQLite 事务内完成，任何校验失败整体回滚，原校样与签样照常可用。
8. **套准诊断**：试印所用红黑版号必须与两色**当前签样**一致，否则 `409` 不受理。
   每版在横、纵 `-4..+4` 共 81 个整数偏移内搜索，两版组合最多 `81×81=6561` 个配对。
   - **出界排除**：某版平移后只要有一个可印格落到画布外，该偏移（以及包含它的配对）直接排除。
   - **黑压红**：偏移后两版重叠的格只按黑色可见；逐格比较最终可见颜色（白/红/黑）计错。
   - **合格配对**：错格数 `≤ tolerance` 的全部配对按错格数升序列出，不截断。
   - **校正建议**：仅当存在合格配对、且某一版在**所有合格配对中的偏移都相同**时，
     才给该版唯一校正方向与格数；否则标记 `certain=false` 与候选偏移（歧义），不误导机长。
   - **方向约定**：返回的 `offset={dx,dy}` 是“把当前版稿平移到与试印图重合”的量，
     `dx>0` 向右、`dy>0` 向下，即试印图文相对画布的错位；`correction=-offset`
     才是机长调版方向。例如 `offset=(2,0)` → “横向向左调 2 格”。
   - **比对中改稿/签样不互斥**：开诊时短连接取签样快照后立即释放，比对期间不持锁，
     改稿、签样可并发进行；出结果前用新连接复核，若任一版**换号或失签**，
     整次诊断以 `409 / detail.code=diagnosis_rejected` 退回，不返回可能过期的结论。
     若提交的是与当前完全相同的整稿（不换号、不清签），诊断结论照常有效。

## 套准诊断接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/manuscripts/{id}/registration-diagnoses` | 套准诊断主接口，按 `Content-Type` 分流：`application/json` 提交 `pixels` 网格或 `image` base64；`multipart/form-data` 直接传 PNG 文件 |
| POST | `/manuscripts/{id}/registration-diagnoses/upload` | 同上的纯表单版，`/docs` 有独立文件选择框（`red_version`、`black_version`、`tolerance`、`file`） |
| POST | `/manuscripts/{id}/registration-diagnoses/raw?red_version=1&black_version=1&tolerance=0` | 直接把 `image/png` 原始字节作为请求体 |

> 另注册了 `.../registration-diagnosis`、`.../diagnose-registration`、`.../diagnosis`、
> `.../registration` 等隐藏别名（同样支持 JSON），方便不同调用习惯；它们不出现在 `/docs`。

JSON 入参（`pixels` 支持颜色名 `white/red/black`、`w/r/b`、`白/红/黑`、
编号 `0 白 1 红 2 黑`、`#rrggbb` 或 RGB 三元组；行也可写成 `"wrb..."` 紧凑字符串；
还接受长度 `宽×高` 的一维数组）：

```json
{
  "red_version": 1,
  "black_version": 1,
  "tolerance": 0,
  "pixels": [
    ["w", "w", "b", "b"],
    ["w", "r", "b", "b"],
    ["w", "r", "r", "w"],
    ["w", "w", "w", "w"]
  ]
}
```

响应要点：`summary`（总配对数、实际评估数、出界排除数、合格数、最佳错格数）、
`pairings[]`（全部合格配对，含 `red_offset/black_offset/errors` 与平铺字段）、
`corrections.red/black`（是否唯一、测得偏移、校正量、中英文方向码与 `instruction`）。
为兼容不同取值习惯，同一列表还以 `offset_pairings / qualified_pairings / matches`
返回，建议对象同时放在 `corrections / adjustments / red_correction / red_adjustment`
与 `advice.red/black`（纯中文指令）。

### 512×512 的性能做法

不为每个配对逐格重画整图。`app/registration.py` 把整版打包进**一个 Python 大整数**
（格 `(x,y)` → 位 `y*stride+x`，行末留 8 bit 保护带）：整版 `(dx,dy)` 平移等价于一次
大整数移位；黑压红与逐格计错全部是 C 层大整数 AND/OR/NOT/`bit_count`。
红黑各 81 个偏移的平移结果和只依赖单版的线性项只预算一次，配对内层只剩交叉项。
实测 512×512、6561 配对全量枚举约 **0.9 s（纯比对）**，真实 HTTP 诊断通常 1–2.6 s；
最坏的 6561 配对全部合格响应约 4.3 MB、约 1.2 s 返回（详见文末自测）。

## 目录结构

```
app/
  config.py          # 常量与数据库路径（SCREENSHOP_DB 环境变量）
  database.py        # SQLite 连接、建表、事务
  imaging.py         # 栅格化（全局图层遮挡）、位图、黑白 PNG 渲染
  registration.py    # 套准诊断：大整数位板偏移搜索、像素图解析、黑压红计错、校正建议
  schemas.py         # Pydantic 请求/响应模型
  main.py            # FastAPI 路由与业务逻辑（含诊断前后的签样快照/复核）
tests/               # pytest 自测（33 个用例：11 出片 + 22 套准诊断）
scripts/
  smoke_e2e.py             # 对运行中服务的端到端冒烟脚本
  smoke_registration.py    # 套准诊断专项冒烟（遮挡/歧义/真实并发改稿，46 项检查）
pytest.ini          # 让裸 pytest 也能找到 app 包
Dockerfile
docker-compose.yml
requirements.txt
```

## 启动（Docker Compose）

```bash
docker compose up --build
# 服务监听 http://localhost:8000
# SQLite 数据持久化在命名卷 screenshop-data -> 容器内 /data/screenshop.db
```

浏览器打开 <http://localhost:8000/docs> 即可看到 Swagger UI，直接演示全部接口
（访问 `/` 会自动跳转到 `/docs`）。

## 本地直接运行（无 Docker 时）

```bash
python3 -m venv --without-pip .venv   # 若系统缺少 ensurepip，先引导 pip
pip install -r requirements.txt
SCREENSHOP_DB=./data/screenshop.db uvicorn app.main:app --reload
```

## 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/manuscripts` | 建稿（name、width、height，边长 ≤ 512） |
| GET | `/manuscripts` | 稿件列表 |
| GET | `/manuscripts/{id}` | 稿件详情：两色版编号、可印格数、签样状态 |
| POST | `/manuscripts/{id}/revisions` | 提交整稿/改稿，返回每色是否换号、是否清签 |
| GET | `/manuscripts/{id}/plates/{red\|black}/proof?scale=1..16` | 黑白 PNG 校样（黑=可印格，白=空白），响应头带当前编号 |
| POST | `/manuscripts/{id}/plates/{color}/sign` | 签样，body 必须含当前 `version` 与 `inspector` |
| GET | `/manuscripts/{id}/package` | 两色签齐后下载 ZIP（两张 PNG + manifest.txt） |
| POST | `/manuscripts/{id}/registration-diagnoses` | **套准诊断**：JSON 像素图或 multipart PNG；版号须等于当前签样，返回全部合格偏移配对与校正建议 |
| POST | `/manuscripts/{id}/registration-diagnoses/upload` | `/docs` 友好的 PNG 上传表单（同上） |

### /docs 演示流程

1. `POST /manuscripts` 建一个 8×8 稿件，记下返回的 `id`。
2. `POST /manuscripts/{id}/revisions`，body 示例（黑底 4×4，红块压中央 2×2）：
   ```json
   {"rectangles": [
     {"color": "black", "x": 0, "y": 0, "w": 4, "h": 4},
     {"color": "red",   "x": 1, "y": 1, "w": 2, "h": 2}
   ]}
   ```
   响应中黑版 `printable_cells=12`（16 格被红压住 4 格），两色编号均为 1。
3. `GET .../plates/red/proof` 与 `.../black/proof` 查看/下载黑白校样。
4. 两色分别 `sign`（`version: 1`），再 `GET .../package` 下载 ZIP。
5. 再次 `revisions`，把红块挪到 `(6,6)`：红黑两版都 `changed=true`、编号变 2、签样被清；
   此时拿 `version: 1` 去签会得到 409（迟到签样），打包同样 409。
6. 用 `version: 2` 重新签齐后可再次打包。
7. **套准诊断**（接第 2 步的 8×8 稿，两色均已签 `version: 1`）：
   打开 `POST /manuscripts/{id}/registration-diagnoses/upload`，选一张与画布等大的
   白/红/黑 PNG，填 `red_version=1`、`black_version=1`、`tolerance=0`，Execute。
   也可在主接口用 JSON 提交 `pixels` 字符网格（接口示例可直接 Try it out）。
   返回的 `pairings` 是全部错格数合格的偏移配对，`corrections` 给每版是否确定、
   校正方向与格数；版号与当前签样不符返回 `409`。
   `scripts/smoke_registration.py` 会自动从校样 PNG 合成“已知偏移试印图”，可直接参考。

## 数据模型（SQLite）

- `manuscripts`：稿件与固定画布尺寸
- `revisions` / `rectangles`：每次整稿及其从底到顶的矩形留痕
- `plates`：每稿件每色当前编号与可印格位图（1 bit/格，行优先 MSB-first，直接字节比较）
- `signatures`：签样记录及所签编号；色版换号时对应行被删除

## 自测

```bash
pip install -r requirements.txt -r requirements-dev.txt   # 含 pytest、httpx
python -m pytest tests/ -v
# 端到端冒烟（先启动服务）：
python scripts/smoke_e2e.py http://127.0.0.1:8000
python scripts/smoke_registration.py http://127.0.0.1:8000
```

- `tests/test_service.py`：原有 11 个出片/换号/签样/打包/回滚用例，全部保持通过。
- `tests/test_registration.py`：新增 22 个套准诊断用例，含任务点名的三类自测：
  - **遮挡**：构造红移后两格压在黑块上的试印图，验证黑压红时真值配对 0 错；
    若试印图把重叠格呈成红色，按“最终只见黑”恰计 2 错（API + 最小引擎用例）。
  - **偏移歧义**：空版白图 + 容差 → 6561 个配对全合格、两版各有 81 个候选偏移，
    均 `certain=false` 且不给方向；另测“一版歧义、另一版唯一”和容差放大导致的歧义、
    无合格配对时不给建议。
  - **比对中改稿**：用同步栅栏让诊断停在位板比对中，另一线程经真实 HTTP 改稿，
    断言诊断返回 `409 / diagnosis_rejected` 且原因含 `version_changed/signature_lost`；
    另有“比对中删签样 → signature_lost”“比对中重复签当前号 → 200”
    “提交相同整稿不换号 → 200”三个对照。
- 其余覆盖：随机 40 例小网格与**逐格暴力参考实现**逐配对错格数完全一致；
  出界排除（1×1、边角版、引擎极限 6560 配对排除）；版号/签样/404/未出片校验；
  颜色名/简写/中文/数字/RGB/紧凑字符串/一维数组/base64/PNG 上传/raw 字节等入参形态；
  尺寸不符、坏图、负容差、415；隐藏路径别名。
- **512×512 实测**：`test_supports_512_grid_performance_and_shift` 构造 512² 稿件，
  校验已知偏移唯一命中与方向，端到端（含 JSON 解析/响应校验）约 **2.6 s**（宽松阈值 15 s）；
  位板全量 6561 配对纯比对基准约 **0.9 s**；真实 uvicorn + httpx 下最坏
  6561 配对全合格响应约 **1.2 s / 4.3 MB**。
- **真实并发实测**：`scripts/smoke_registration.py` 对运行中的服务发起 512² 诊断，
  0.5 s 后从另一请求改稿，实测诊断约 2.0 s 返回 `409 diagnosis_rejected`，
  改稿请求在 GIL 竞争下约 0.8 s 完成、无死锁；相同整稿并发提交时诊断仍 `200`。
  该脚本共 46 项检查，与原 `smoke_e2e.py` 一并实测通过。

## 余项 / 已知边界

- 本环境没有 Docker 守护进程，未能实际执行 `docker compose up --build`；
  已静态校验 `docker-compose.yml`，并用等价的本地 uvicorn（同一 `requirements.txt`、
  同一 `SCREENSHOP_DB=/data/...` 约定）完整跑通两套冒烟。镜像仅新增
  `python-multipart==0.0.34` 依赖（`/docs` 文件上传所需）。
- 偏移搜索固定为横纵各 ±4 整数格（任务要求），未做亚格/旋转/缩放；
  试印图按白/红/黑三色调色板最近色归类，适合干净的试印像素图，不处理网点/扫描畸变。
- 诊断为无状态计算，不新建数据表、不留存试印图；合格配对极多时响应体较大
  （512² 全合格约 4.3 MB，含兼容性别名重复列表）。
