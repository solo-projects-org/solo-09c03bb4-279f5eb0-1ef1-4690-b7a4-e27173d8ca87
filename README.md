# 跨馆主题码联合检索服务

各馆用自己的主题码（形如 `LIBA:101`，由**馆名:馆内编号**组成）编目；本服务维护
跨馆同义对照与各馆上下位关系，把沿同义链相连的码归并为同一主题，并提供联合检索。
编目员可在网页上整批换报某馆的上下位关系、整份替换跨馆同义对照；若换报导致
上下位成环则整批退回并给出可定位到源文件行号的绕环路径，旧词表继续供数。

## 做成的功能

1. **同义链归并**：用并查集把同义对照（含多跳链）两端的码归为一个主题组。
2. **联合查词** `GET /api/query/{主题码}`：
   - 按馆列出与输入码同组（同主题）的代码；
   - 在归并后的**组图**上 BFS，按层列出各层下位码，每个码在整个响应中只出现一次；
   - 不在已发布词表里的码返回 404。
3. **整批换报某馆上下位** `POST /api/replace/hierarchy`：上传 CSV 并指定馆名，
   整批替换该馆关系（其他馆数据保留）。强制两码同馆、码格式合法、无重复、无自指。
4. **整份替换跨馆同义对照** `POST /api/replace/synonyms`：撤掉旧对照后主题组按新
   对照重新归并/拆开（同义两端必须来自不同馆）。
5. **成环检测与退回**：
   - Tarjan 求归并组图上的强连通分量，捕获普通有向环，以及“上位与下位被同义
     归到同组”的自环；
   - 退回响应按顺序列出**绕回原主题**的上下位和同义源记录（含文件名、CSV 行号、
     方向 up/down/synonym、起止码），路径首尾闭合；
   - 换报是“先在候选数据上构建校验、成功才原子切换”，因此换报期间与退回后，
     已发布词表始终照常供数，版本号不变。
6. **持久化**：每次发布把记录与换报/退回历史原子写入 `data/state.json`，
   重启后恢复；首次启动且无快照时自动用 `samples/` 发布初始词表。
7. **网页**（`GET /`，纯静态无构建）：状态面板、两种换报表单、查词（按馆展示）、
   换报/退回历史，并可导出当前上下位/同义 CSV。

## 目录结构

```
app/
  domain.py   主题码校验、记录与环步骤数据模型
  csvio.py    两类 CSV 的解析与校验
  graph.py    并查集归并、Tarjan 成环检测、绕环路径、查词 BFS
  store.py    已发布快照、原子换报/退回、JSON 持久化、历史
  main.py     FastAPI 路由与 lifespan 引导
  static/index.html  网页
samples/      初始词表与换报样例（含两个会被退回的成环样例、一个拆组样例）
tests/        pytest 关键操作自测
Dockerfile, docker-compose.yml, requirements.txt
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000
```

- 首次启动自动加载 `samples/` 发布初始词表；
- 词表快照保存在命名卷 `subject-data`（容器内 `/data`），重启不丢；
- 健康检查访问 `/api/status`。

## 本地直接运行（无 Docker 时）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
# 浏览器打开 http://localhost:8000
```

## CSV 格式

上下位（按馆换报，两码必须同馆）：

```csv
broader,narrower
LIBA:100,LIBA:101
```

跨馆同义对照（两端必须不同馆；也支持中文表头 `同义码a,同义码b`）：

```csv
code_a,code_b
LIBA:101,LIBB:201
```

## 网页上可直接操作的样例（samples/）

初始三馆 `LIBA / LIBB / LIBC`，同义：`LIBA:101≡LIBB:201`、`LIBB:202≡LIBC:301`。

1. **查词**：点“试 LIBA:101”，可见同组的 `LIBB:201`，以及按层展开的
   `LIBA:102 / LIBB:202 / LIBC:301`（第1层）、`LIBA:103 / LIBC:302`（第2层）。
2. **成功换报**：表单①馆名填 `LIBA`，上传任意合法上下位 CSV（如
   `samples/hierarchy_LIBA.csv` 本身），状态版本 +1。
3. **成环退回**：表单①上传 `samples/reject_hierarchy_LIBA_cycle.csv`
   （多了一条 `LIBA:103,LIBA:100` 形成闭环），页面红框按顺序列出
   `101→100→103→102→101` 的源文件行号，版本不变、旧词表仍可查。
4. **同义诱发环退回**：表单②上传 `samples/reject_synonyms_cycle.csv`，
   退回路径同时包含上下位与同义源记录。
5. **撤同义拆组**：表单②上传 `samples/synonyms_split.csv`（删掉
   `LIBB:202≡LIBC:301`），再查 `LIBB:202` 与 `LIBC:301`，二者已分属不同主题组。

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/status` | 版本、计数、换报/退回历史 |
| GET | `/api/query/{code}` | 按馆列同组码与各层下位码（每码一次） |
| POST | `/api/replace/hierarchy` | 表单字段 `library` + CSV 文件，整批换报某馆 |
| POST | `/api/replace/synonyms` | CSV 文件，整份替换同义对照 |
| GET | `/api/export/hierarchy` | 导出当前上下位 CSV |
| GET | `/api/export/synonyms` | 导出当前同义 CSV |

换报成功返回 `{"status":"published",...}`；退回返回
`{"status":"rejected","reason":...,"cycle_steps":[...],"published_version":N}`。

## 自测

```bash
pip install -r requirements.txt
python -m pytest tests/ -q
```

## 设计约定与边界

- 主题码馆名字符集为字母/数字/下划线且字母或下划线开头；馆内编号不可含空白、
  逗号、冒号。
- 同馆两码不允许建同义（同馆等价应复用同一馆内编号）；上下位 CSV 不允许跨馆。
- 查词的“各层下位”只列从输入主题组沿上下位**可达**的码；与起点不通的独立分支
  （如样例里的 `LIBB:210/211`）不会出现。
- 没有用户/权限体系，换报接口面向内网编目员开放。
