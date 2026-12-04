# 虚拟盘 · 在线增量备份

Flask + SQLite 的虚拟盘在线增量备份演示。一块 4 KiB，共 128 块，初始全零。网页可读写任意块、启动/暂停/继续/中止导出、下载增量包；同一时间只允许一份备份。

## 运行

```bash
docker compose up --build
# 打开 http://localhost:8080
```

数据卷 `vdisk-data` 挂载到 `/data`：`vdisk.db`（虚拟盘 + 元数据）与 `packages/`（增量 zip）。删除卷即重置为全零盘。

本地不带 Docker 时：

```bash
pip install -r requirements.txt
VDISK_DB=./data/vdisk.db VDISK_PACKAGES=./data/packages python -m vdiskbackup
```

## 增量语义

- 每个块有 `dirty` 标记：上次成功备份*开跑*之后被写过即为脏。
- 备份开始（`POST /api/backup/start`）在一个 SQLite 事务里：取基准 → 把当前所有脏块的**当时正文**冻结进 `backup_items` → 清 dirty。
- 因此只导出「上次成功备份开跑到本次开跑之间写过的块」，正文是本次开跑瞬间的值。首次备份以全零盘为基准（`base_backup_id=0`）。
- 导出期间写入照常提交，会再次置 dirty，留给下一次备份。
- 成功：zip 先写临时文件、fsync、sha256、原子 rename，再记成功。
- 中止/失败：冻结块重新置 dirty，可重跑；旧的成功包一直保留，可继续下载。重跑（`retry=true`）按**当前包链**重新选择实际基准：链完整时与原行为一致（沿用最近成功基准），断链时落到最近一份链齐全的备份或全零盘（见下节）。
- 「导出耗时」只计活跃导出（暂停时间另计），「写盘耗时」累计 zip 写入 + fsync/哈希/rename 实际耗时。
- 「额外保管的旧块数峰值」= 冻结快照副本 + 导出时读入内存的批量副本的最大值（字节数 = 块数 × 4 KiB）；页面同时显示进程 RSS 峰值（含内存）。

## 包链完整性与断链修复

每个成功包的 `manifest.json` 都带 `base_backup_id`，把备份串成链：`#N → #base → … → 全零盘(0)`。链是否完整**只按数据库登记的 `backups.package` 路径做 `os.path.exists` 判定**（不猜 `backup-N.zip` 文件名）：链上任一成功记录的登记 ZIP 丢失，整条链即断。

- `GET /api/status` 的 `chain` 字段给出最近一次成功备份的链路、逐节点存在性、缺失包列表（备份号、文件名、登记路径、原因）；备份页顶部红色诊断条据此指出「最近一次成功备份的链上缺了哪份包」，备份记录表每行还有「包链」徽标和按编号下载链接。`GET /api/chain` 返回同一份报告。
- `GET /download`（不带 `id`）默认下载**包链齐全的最新备份**（`chain.default_id`）；没有任何完整链时返回 404 并列出缺环，页面下载按钮禁用并提示。`GET /download?id=N` 仍按编号下载任一登记文件还在的成功包（断链尖端包本身也可单独取走）。
- 开始备份的 `baseline` 选择（页面「重建基准」下拉框）：
  - `auto`（默认）：最近成功备份的链完整时，沿用上面的脏标记增量（实际基准 = 最近成功号，`baseline_mode=dirty`）；一旦断链，自动改用**最近一份链齐全的备份**作基准并切换为**按块值差异冻结**（`baseline_mode=diff`）；若连一份完整链都没有，则从全零盘另起新链。
  - `chain`：强制以最近一份链齐全的备份为实际基准做差异重建；没有完整链时返回 409。
  - `zero`：以全零盘（`base_id=0`）为基准，导出所有与零盘不同的块，另起一条自洽新链。
  - 也可传整数备份号（`{"baseline": 12}` 或 `{"base_id": 12}`）指定某条链完整的备份；该链不完整时返回 409。
- 差异重建在开跑事务里把**当前盘面逐块与基准链重建出的镜像**比较（把基准链各 ZIP 的块按从旧到新 apply 到全零盘；`base_id=0` 即全零镜像），导出所有值不同的块——包括脏标记早已被先前成功备份清掉、但差异只存在于（可能已丢失的）旧包里的块。新包的数据库行与 manifest 都记录**实际基准号**；新链（新包 + 基准链）可完整还原**本次开跑瞬间**的盘面。
- 查包链只做短查询与文件 `stat`/读 ZIP，不持有写事务锁，期间块写入照常提交；开跑事务冻结之后的写入一律留下一轮（与原窗口语义一致）。
- ZIP 格式与 manifest 字段保持不变，重建包仍是同一格式。

## 包格式

```
manifest.json        # backup_id, base_backup_id, base_kind, block_size, block_count, blocks[]
blocks/NNNN.bin      # 每块 4 KiB 原始正文
```

`blocks[]` 每项含 `id`、`file`、`size`、`sha256`。

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/disk` | 全部块 id/dirty/rev/updated_at |
| GET | `/api/block/<id>` | 单块 hex、预览、非零字节数 |
| PUT | `/api/block/<id>` | JSON `{"data": "zero"|hex|base64}`，或原始 4096 字节 body |
| POST | `/api/backup/start` | `{"delay_ms": 0, "retry": false, "baseline": "auto\|chain\|zero\|<备份号>"}` |
| POST | `/api/backup/delay` | 调整运行中导出的每块放慢值 |
| POST | `/api/backup/pause` / `resume` / `abort` | 控制运行中的导出 |
| GET | `/api/status` | 进度、耗时、留存/RSS 峰值、历史、`chain` 包链诊断、链齐全默认包 |
| GET | `/api/chain` | 包链完整性报告（按登记路径判定） |
| GET | `/download[?id=N]` | 默认下载链齐全的最新包；`?id=N` 下载指定且登记文件仍在的成功包 |

注：控制接口是进程内状态，服务多线程（waitress）单进程运行；不要横向扩多副本共享同一 SQLite。
