# 包链断链修复报告（丢失中间增量 ZIP）

## 一、问题与根因

原实现里：

1. `Store.previous_package()` / `GET /download`（不带 `id`）只取「最新一条 success 且**它自己的**登记文件存在」的包，不校验它的 `base_id` 链；
2. 备份开跑时 `Store.start_backup()` 一律以「最新 success 行」为基准、只冻结 `dirty=1` 的块；
3. 页面只显示最新包信息，没有任何包链健康诊断。

于是删掉链中间的 `backup-N.zip` 后：

- 默认下载仍给出链顶包（如 `#5`），但其基准链在 `#N` 处断裂，无法从全零盘还原盘面；
- 下一轮备份仍把断链尖端（如 `#5`）记为 `base_id`，并只导出当前脏块——`dirty` 标记在历次成功开跑时已被清掉，丢包对应窗口的差异再也不会被补齐，断链被逐轮继承。

## 二、修复内容（改动文件）

| 文件 | 改动 |
| --- | --- |
| `vdiskbackup/chain.py`（新增） | 包链分析与重建：按 `backups.package` **登记路径**判定每个链接 ZIP 是否存在；`chain_report()` 沿 `base_id` 走到 `0`，输出逐节点状态与缺失列表；`analyze()` 给出最近成功链报告、`default_id`（链齐全的最新成功包）、各链徽标与文件状态；`reconstruct_image()` 把一条完整链的 ZIP 按从旧到新 apply 到全零盘，得到基准 128 块镜像；`resolve_plan()` 统一决定实际基准号与冻结模式（`dirty`/`diff`）。 |
| `vdiskbackup/db.py` | `backups` 新增 `baseline_mode`（`dirty`/`diff`，带 SQLite 轻量 `ALTER TABLE` 迁移，旧库自动补列）；`start_backup(base_id=..., freeze=..., baseline_image=...)` 支持两种冻结：`dirty` 为原窗口语义；`diff` 在同一开跑事务里选取**当前正文与基准镜像字节不同**的全部块（含 `dirty=0` 的历史差异）并冻结、清脏；`history()` 带出 `baseline_mode`。无参调用保持旧行为（兼容原有直连 Store 的测试）。 |
| `vdiskbackup/engine.py` | `start()` 先做链分析并经 `resolve_plan` 得到计划；`diff` 模式先重建基准镜像再开跑；`RunState`/状态快照记录实际 `base_id`、`baseline_mode`、策略与说明；`status()` 返回 `chain` 报告且 `download` 改为链齐全默认包；中止/失败回收、临时文件、fsync/原子 rename、指标等原流程不变。 |
| `vdiskbackup/app.py` | `POST /api/backup/start` 新增 `baseline` 参数（`auto`/`chain`/`zero`/整数备份号，兼容 `base`、`base_id`、`start_from`、`full`、`latest_complete` 等别名，非法值 400）；`GET /download` 无 `id` 改为链齐全选择，无完整链时 404 并列出缺环；`?id=N` 保持「该成功包登记文件在就下载」，文件缺失时返回带登记路径的诊断；新增 `GET /api/chain`；`/api/status` 增加 `chain_complete`/`chain_missing`/`default_download_id` 便捷字段；404 处理器透出具体 description。 |
| `vdiskbackup/templates/index.html` | 备份页新增「包链诊断条」`#chain-banner`（绿色完整 / 红色缺包，列出缺包号、文件名、**登记路径**、链路图与修复指引）；新增「重建基准」下拉框 `#baseline-mode`（自动 / 最近完整链 / 全零盘）；下载区文案与按钮改为默认下载语义（按钮始终指向 `/download`）；记录表新增「包链」列与每行下载链接（10 列）。 |
| `vdiskbackup/static/app.js` | 新增 `renderChain()`（诊断条 + 链路可视化 + 基准提示）、`chainBadgeHtml()`（历史行链徽标）；`renderDownload` 使用链齐全默认目标；`renderHistory` 渲染链徽标与可用包下载链接；开始/重跑均携带所选 `baseline`（重跑由服务端按当前链重新选基准）；空闲时每 5 s 同时刷新盘与链状态，外部删包/恢复可自动反映；全部 DOM id 与模板核对一致，`node --check` 通过。 |
| `vdiskbackup/static/style.css` | 新增诊断条、链路节点、链徽标、基准行、行内下载链接样式。 |
| `tests/test_chain_repair.py`（新增，13 个用例） | 覆盖：登记路径判定与缺中环报告；默认下载跳过断链尖端且显式包仍可下；改登记路径后以登记为准；链基准 diff 重建补齐已清脏差异并 128 块全量还原；auto 断链自动改基准；全零新链；全部包丢失时默认 404 后零链重建；**中止修复后重跑按当前链选基准**；导出失败后显式零链重跑；修复导出期间写入冻结在开跑值、新写入滚入下一轮；非法 baseline 400；显式基准 id/别名；状态载荷字段与 `/api/chain`。 |
| `README.md` | 增补「包链完整性与断链修复」章节、新 API 与 `baseline` 语义、Docker/本地运行说明保持不变。 |

`Dockerfile`、`docker-compose.yml`、`requirements.txt`、入口 `vdiskbackup/__main__.py` 未改：新模块 `chain.py` 是纯标准库且会被 `COPY vdiskbackup ./vdiskbackup` 自动带入镜像，依赖仍只有 Flask + waitress。

## 三、关键语义（对照需求）

- **缺失判定**：只看 `backups.package` 登记路径是否存在；测试中把包复制到 `packages/alt/renamed-chain-link.zip` 并改登记路径、删掉原标准路径，链仍判完整。
- **默认下载**：`/download` 与页面大按钮都走「链齐全的最新成功备份」；断链时回退到链上最近完整尖端（实测删 `#2` 后默认给 `#1`；删当前尖端 `#9` 后默认给 `#8`）；一个完整链都没有时 404 + 页面提示。
- **修复基准**：断链后 `auto`/`chain` 以最近完整链（如 `#1`）为实际 `base_id` 做值差异导出；`zero` 以 `0` 为基准导出全部非零块另起新链；也支持指定链完整的备份号。
- **补齐已清脏差异**：diff 冻结不看 `dirty`，而逐块比较当前盘面与基准链镜像。实测场景中 4 条备份后 `dirty=0`，删掉中间 `#2`，修复包 `#5/#6` 仍精确包含 `{20,21,30,31,40,41}`（外加中止后新写的 `50`），并用 `chain.reconstruct_image` 对 128 块逐块断言与开跑时盘面一致。
- **开跑后写入**：冻结事务取瞬间正文；导出期间写入照常提交并置脏，下一轮 `dirty` 增量带走（新增并发测试与原有 `test_concurrent_writers_during_export` 均通过）。
- **中止/失败与重跑**：临时 zip 清理、冻结块重脏、旧包保留下载均不变；重跑经同一 `resolve_plan` 按**当前**链选基准。实测：链修复 `#5` 中止 → 默认下载仍是 `#1`、`#5` 无包 → 写块 50 → `retry=true` 生成 `#6`（base=`#1`, diff, 7 块）成功，链 `#6→#1→0` 完整还原盘面。
- **格式兼容**：manifest 字段与 `blocks/NNNN.bin` 布局原样保留；链完整时 `auto` 仍走原 dirty 增量（原 17 个测试全部不改即通过，含空增量 `#8`）。

## 四、实测结果

验证环境：本沙箱为 Linux 容器（Python 3.11，无 Docker CLI/daemon，`unshare -U` 被拒，无法运行 Docker Compose）；在 `/tmp/pylib` 安装与 `requirements.txt` 同版本的 Flask 3.1.3 / waitress 3.0.2 / pytest。

1. **自动化测试**：`PYTHONPATH=/tmp/pylib python3 -m pytest tests -q`
   - 改动前基线：原 17 个用例全部通过。
   - 改动后：**30 passed**（原 17 + 新增 13），连续多轮（含重复全量跑）稳定，计时类中止/并发用例无 flake。
   - `python3 -m py_compile vdiskbackup/*.py tests/*.py` 通过；`node --check vdiskbackup/static/app.js` 通过；app.js 引用的 41 个 DOM id 在模板中全部存在；`docker-compose.yml` YAML 解析通过。
2. **真实入口 HTTP 全流程**：用 Docker CMD 同款入口 `PYTHONPATH=/tmp/pylib VDISK_DB=/tmp/live/data/vdisk.db VDISK_PACKAGES=/tmp/live/data/packages python3 -m vdiskbackup`（waitress，127.0.0.1:8080，环境变量与 compose 一致）启动，运行黑盒驱动 `/tmp/livecheck/drive.py`（仅标准库，按页面同样的 fetch 序列操作）：
   - **82/82 检查通过**（结果见 `/tmp/livecheck/result.json`、输出 `/tmp/livecheck/drive3.out`），覆盖：4 条正常增量链 → 按登记路径删除中间 `backup-2.zip` → `/api/status` 报告最近成功 `#4` 链缺 `#2`（含登记路径与原因）、`default_id=1` → `/download` 默认返回 `#1`（Content-Disposition 为 `backup-1.zip`）、`/download?id=4` 仍 200、`/download?id=2` 404 带路径诊断 → `baseline=chain` 修复 `#5`（6 个差异块，开跑即冻结）→ 0.25 s 后中止（`#5` aborted、无包）→ 默认下载仍为 `#1` → 写块 50 → `retry` 生成 `#6`（base `#1`、7 块、正文逐一匹配）→ 黑盒 apply `#1+#6` 与 `/api/block` 拉取的 128 块盘面逐块一致 → 普通增量 `#7`（base `#6`, dirty, 1 块）、空增量 `#8`（base `#7`）→ `baseline=zero` 生成 `#9`（10 个非零块，单包还原全盘面）→ 默认下载变为 `#9`。
   - 服务日志无 traceback/异常（`server3.log` 0 字节错误输出）。
3. **真实 DOM 页面操作**：在 `/tmp/jsdom-smoke` 安装 jsdom，加载服务器渲染的 `/` 与真实 `static/app.js`（注入 Node fetch），运行 `/tmp/jsdom-smoke/smoke.mjs`：
   - **19/19 通过**（`/tmp/jsdom-smoke/smoke-result.json`、`smoke.out`）：健康态绿色诊断条（`#9` 链完整、链路图）、下载框指向 `#9`、历史 9 行/5 个完整链徽标；删除 `backup-9.zip` 后页面 5 s 轮询内变为红色诊断，文本含「缺包 #9」「backup-9.zip」「登记路径 /tmp/live/data/packages/backup-9.zip」「默认改选完整链 #8」，下载框切到 `#8`，历史红色断链徽标 4 个、丢失包的 `#9` 下载链接不渲染而 `#1` 链接在；选择「最近完整链」并**真实点击「开始备份」**后，页面轮询到成功徽标与绿色新链 `#10 → #8 → #7 → #6 → #1 → 全零盘`，下载框跟随 `#10`，全过程无未捕获页面错误。

## 五、Docker Compose 复验步骤（待在有 Docker 的环境执行）

本沙箱没有 Docker 引擎且禁止用户命名空间，故未能在此实际 `docker compose up --build`；代码与镜像构建内容已按兼容方式核对，且容器 CMD 入口已在本地以相同依赖/环境变量实测。目标环境执行：

```bash
cd /workspace
docker compose up --build        # 打开 http://localhost:8080
# 制造「丢失中间增量 ZIP」（容器以 appuser 运行，/data/packages 属主已授权）：
docker compose exec vdisk-backup rm /data/packages/backup-2.zip
# 备份页应出现红色链诊断：最近成功备份 #4 的链缺 #2（登记路径 /data/packages/backup-2.zip），
# 大按钮默认下载变为链齐全的 #1；记录表出现「断链 缺#2」徽标。
# 选「以最近一份链齐全的备份为基准」→ 开始备份（可把每块放慢调到 200ms 后点「中止」），
# 再点「重跑上次失败/中止」：新包以 #1 为实际基准补齐差异并成功；
# 或选「从全零盘另起一条链」验证自洽新链。
docker compose logs -f vdisk-backup   # 观察无异常
```

建议补做：在带浏览器的环境用 Chrome 对上述流程做一次人工点击确认（jsdom 已验证客户端逻辑与接线，但未做真实浏览器渲染/截图）。

## 六、待补事项 / 已知限制

1. **Docker Compose 实机启动未在本沙箱执行**（环境无 Docker 守护进程/CLI，rootless 所需 user namespace 被策略禁止）；需在标准 Docker 环境按第五节命令复验一次构建与卷权限。
2. 链状态为请求时实时 `stat`/读 ZIP，无文件监听；页面空闲 5 s 轮询刷新，外部删包后最多约 5 s（加上一次状态请求）反映到页面。
3. 仍为单进程 + 单 SQLite 约束（waitress 多线程），不可多副本共享同一 `/data`；这是原设计限制，本次未改。
4. 链修复的「基准镜像」在开跑事务前从基准 ZIP 重建（最大 128×4 KiB），与冻结事务之间存在极短窗口；基准包为已成功发布的不可变 ZIP，且新包一旦发布即记录实际基准，可接受。
5. 实测脚本与结果 JSON 位于沙箱 `/tmp/livecheck`、`/tmp/jsdom-smoke`（不随仓库交付）；仓库内新增的自动化回归是 `tests/test_chain_repair.py`，可直接 `pytest tests -q` 复跑。
