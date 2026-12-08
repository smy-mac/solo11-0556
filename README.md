# 潮脊沙账

用合成参数演练海岸补沙、背滩风障和植被根区。Python 3.11+ 标准库和 SQLite，仓根直接启动。A、B 沿岸相邻。每段上滩、下滩、沙丘和根区各为 1 m²。每拍是一个抽象教学时段。此模型供离线培训使用。

## 运行

```bash
d=$(mktemp -d)
python3 -B -m tidalridge --help
python3 -B -m tidalridge --db "$d/coast.sqlite" init
python3 -B -m tidalridge --db "$d/coast.sqlite" demo
python3 -B -m tidalridge --db "$d/coast.sqlite" show --scene alpha-recovery --revision 2
python3 -B -m tidalridge --db "$d/coast.sqlite" audit --scene alpha-recovery
python3 -B -m unittest discover -s tests -v
```

`init` 建立版本 1 模式。`demo` 也可初始化空库，按 `fixtures/*.json` 中的事件顺序运行三套独立台架和六个联合分支。固定事件标识使重复运行返回相同回执。`show` 默认取最新修订，可查历史。`audit` 只读打开源库，在临时内存库重放，比较快照、各实体和原回执，逐修订检查守恒。三者均无需输入 JSON 文件。

## 最小输入

带 `--input FILE` 的命令读取一个 UTF-8 JSON 对象。以下各行分别保存为一个文件。先用 `load` 创建相应场景，再执行对应推进命令。实际夹具内的 `events[].input` 可直接另存后提交。

`load` 的四种模式示例

```jsonl
{"scene":"p","event":"start","rules":1,"mode":"profile","expected_revision":0,"segments":{"A":{"lower_f":0,"lower_c":0,"upper_f":0,"upper_c":0,"target":1,"cliff_gap":1},"B":{"lower_f":0,"lower_c":0,"upper_f":0,"upper_c":0,"target":1,"cliff_gap":1}}}
{"scene":"d","event":"start","rules":1,"mode":"drift","expected_revision":0,"segments":{"A":{"upper_f":0,"dune":0,"fence":0,"fence_capacity":0},"B":{"upper_f":0,"dune":0,"fence":0,"fence_capacity":0}}}
{"scene":"r","event":"start","rules":1,"mode":"roots","expected_revision":0,"segments":{"A":{"water":0,"salt":0,"water_capacity":1,"cover":0},"B":{"water":0,"salt":0,"water_capacity":1,"cover":0}}}
{"scene":"j","event":"start","rules":1,"mode":"joint","expected_revision":0,"segments":{"A":{"lower_f":0,"lower_c":0,"upper_f":0,"upper_c":0,"target":1,"cliff_gap":1,"dune":0,"fence":0,"fence_capacity":0,"water":0,"salt":0,"water_capacity":1,"cover":0},"B":{"lower_f":0,"lower_c":0,"upper_f":0,"upper_c":0,"target":1,"cliff_gap":1,"dune":0,"fence":0,"fence_capacity":0,"water":0,"salt":0,"water_capacity":1,"cover":0}}}
```

`profile`、`drift`、`roots`、`step` 依次对应下列文件。

```jsonl
{"scene":"p","event":"one","expected_revision":1,"tick":1,"wave":{"A":0,"B":0},"batches":[]}
{"scene":"d","event":"one","expected_revision":1,"tick":1,"speed":0,"direction":"AB","clear":{"A":false,"B":false},"cover_before":{"A":0,"B":0}}
{"scene":"r","event":"one","expected_revision":1,"tick":1,"wave":{"A":0,"B":0},"bed_delta":{"A":0,"B":0},"irrigation":{"A":{"litres":0,"grams_per_litre":0,"evaporation":0},"B":{"litres":0,"grams_per_litre":0,"evaporation":0}}}
{"scene":"j","event":"one","expected_revision":1,"tick":1,"wave":{"A":0,"B":0},"batches":[],"speed":0,"direction":"AB","clear":{"A":false,"B":false},"irrigation":{"A":{"litres":0,"grams_per_litre":0,"evaporation":0},"B":{"litres":0,"grams_per_litre":0,"evaporation":0}}}
```

### 字段与边界

- `scene`、`event` 和批号 `batch` 为 1–64 个 ASCII 字母、数字、下划线或连字符。`rules` 固定为 1。创建修订为 1、拍号为 0，之后成功拍各加 1，最多 256 拍。模式和配置固定。
- 沙量统一为 kg。`lower_*`、`upper_*` 是下滩与上滩，`f/c` 分别为细沙、粗沙。`target` 是下滩目标，`1 ≤ cliff_gap ≤ target`。`dune`、`fence` 仅存细沙，障存不得超过 `fence_capacity`。波强 `wave` 和风速输入 `speed` 是每拍剥蚀和起沙预算，风向只能为 `AB` 或 `BA`，`clear` 为布尔值。
- `water`、`water_capacity`、`litres`、`evaporation` 用 L。`salt` 用 g，`grams_per_litre` 用 g/L。水容量至少 1，水量不超过容量。`cover` 和独立 `cover_before` 为 0–3。`bed_delta` 是独立根区的外部沙丘净变（−1000 至 1000 kg），`bed_delta_mm` 是教学床变（1 mm/kg）。独立根区的 `wave` 是合成外部水盐来源。
- 其他非负整数输入为 0–1000，派生库存可超出。每拍最多 16 批，批对象为 `batch,segment,f,c`。对象键必须完整，禁止额外字段、重复键、浮点及整数位置的布尔值。无动作显式填零、空数组或 `false`。

### 结算顺序与理由

1. 波蚀按拍初下滩库存剥离 `F=min(库存F,w)` 和 `C=min(库存C,w//2)`。`F//2` 直接入海，A 剩余细沙到 B 下滩，B 剩余细沙入海。粗沙全部入当地上滩。收到的细沙留到下拍才可剥蚀。
2. `gap=max(0,target-lower_f-lower_c)`。期初缺口达门槛为 `CUT`，否则 `STABLE`。波后 `CUT` 填平转 `RESTORED`，尚有缺口继续 `CUT`。其余状态达门槛转 `CUT`，否则维持。顺序核定批次，首个拒料理由依次是 `NO_CUT`、`NONPOSITIVE`、`EXCEEDS_GAP`、`BAD_MIX`，对应无切崖、总量为零、超出剩余缺口、细粗比不满足 `c ≤ f ≤ 3c`。换砂课目中通过上述检查但会使下滩细沙超容的批记 `EXCEEDS_CAPACITY`，细粗砂均不入滩。接收后即时扣减缺口，填平即恢复。拒料同拍提交，后续批继续，补办须用新批号。
3. 每段以 `max(0,speed-C0)` 分别从上滩细沙与沙丘取料，上风段来料输给下风段，下风段出料记场外。先统一动员，再按需清空各段障存计外运，按剩余容量截留，越障料进沙丘。满容包括零容量。反向时旧障存保留。净床变为越障沉积减当地沙丘吹蚀。
4. 根区浪入为每点波强 1 L 和 2 g，加总期初、浪入与灌溉得到 `T,M`。排水 `Q=max(0,T-K)`，排盐在 `T>0` 时为 `M*Q//T`，干态为零。然后蒸发至多 `T-Q` L，盐保留。盐度输出为最简分数字符串，干态为 `null`。
5. 全量记录胁迫，顺序为 `DRY`（余水 `<2 L`）、`SALTY`（盐克数 `>` 水升数）、`BURIAL`（净变 `≥2 kg`）、`EXPOSURE`（净变 `≤−2 kg`）。胁迫降一级覆盖，无胁迫升一级，限 0–3。零覆盖为 `DORMANT`，有覆盖且受胁为 `STRESSED`，其余为 `HEALTHY`。从前两种转 `HEALTHY` 时 `recovered=true`。联合风阶段永远取拍初覆盖，当拍根区更新只作用于下一拍。

### 双向换砂课目（独立 `profile` 可选）

`load` 时 `profile` 模式可为两段同时设定 `lower_f_capacity`（下滩细沙容量，kg）。只给一段或在其他模式使用按 `INVALID_FIELDS` 拒绝，期初 `lower_f` 超容按 `INVALID_CAPACITY` 拒绝。设定后该场进入换砂课目，未设定的普通场景口径不变。

课目报拍在 `wave`、`batches` 之外须给出 `gates`（`AB`、`BA` 两向沿岸闸上限）、`outfalls`（各岸排海口上限）和 `diversion`（实际分流：`AB`、`BA`、`sea_A`、`sea_B`）。波强、各通路上限与分流各项均为 0–4 kg 整数。波强只是可动员量上限，闸门可以少开或不开。

```jsonl
{"scene":"s","event":"start","rules":1,"mode":"profile","expected_revision":0,"segments":{"A":{"lower_f":4,"lower_c":2,"upper_f":0,"upper_c":0,"target":6,"cliff_gap":1,"lower_f_capacity":4},"B":{"lower_f":4,"lower_c":2,"upper_f":0,"upper_c":0,"target":8,"cliff_gap":1,"lower_f_capacity":4}}}
{"scene":"s","event":"beat-1","expected_revision":1,"tick":1,"wave":{"A":4,"B":4},"gates":{"AB":4,"BA":4},"outfalls":{"A":0,"B":0},"diversion":{"AB":2,"BA":2,"sea_A":0,"sea_B":0},"batches":[]}
{"scene":"s","ticks":[{"wave":{"A":4,"B":4},"gates":{"AB":4,"BA":4},"outfalls":{"A":0,"B":0},"batches":[]},{"wave":{"A":1,"B":0},"gates":{"AB":0,"BA":0},"outfalls":{"A":1,"B":0},"batches":[{"batch":"fix-a","segment":"A","f":1,"c":1}]}],"require":{"batches":["fix-a"],"restored":["A"]}}
```

换砂结算仍在 `profile.py`，随后才由 `repair.py` 重判切崖、办理料批。每岸外送细沙为沿岸加排海，不得超过拍初下滩细沙与该岸波强，每条通路不得超闸；允许单向投送与同步交割，交换后两岸下滩细沙都要落在零与各自容量之间，收到的细沙当拍不得再外送。两向互送各记一条 `exchange`（按实量，即使净库存不变），排海记 `outfall`，每岸分选粗砂 `min(拍初下滩粗砂, 外送细沙总量//2)` 记 `wave_sort` 上移本岸上滩。调度无法兑现时整拍退回，报 `INFEASIBLE_DIVERSION`（退出码 2），不留分录、批处置或新修订。

`plan --input 文件` 对当前修订试排一至四拍（上例第三行即工单）：每拍给 `wave`、`gates`、`outfalls`、`batches`（保持原顺序），`require` 指定必须接收的批号与末拍须达 `RESTORED` 的岸段。试排只读，不占修订。可行时 `ok:true`，逐拍给出实际 `diversion`、分录、批处置、末态和可直接正式提交的 `input`；多种做法都能交差时，默认建议按拍序取"外送总量最少、入海最少、沿岸最少"的首个组合，沿途的粗砂与施工状态留在分流单里，便于看出它保住了什么。排不出来时 `ok:false`、`reason` 为 `INFEASIBLE_PLAN`。工单格式问题报 `INVALID_TICKS`、`INVALID_BATCHES`、`INVALID_REQUIRE` 等（退出码 2）。

### 回执、并发与退出码

`segments` 是修订快照，`batches` 是当拍逐批处置，`entries` 按时间顺序返回。每条分录的 `id` 由场景、修订、序号组成，含来源、去向、粒级或介质和数量。审计分别计算 F/C 期初和补料对各库存与海损、风损、清障外运，以及逐岸段水盐收支，内部转移只进入相应库存。

- `0` 表示成功，包括发生领域拒料的成功拍。
- `2` 表示输入错误或冲突。`EVENT_CONFLICT` 表示同事件键异文或异命令，原样重试返回原回执。`TICK_CONFLICT` 表示重复拍或跳拍，`VERSION_CONFLICT` 表示合法下一拍使用错误修订，`BATCH_CONFLICT` 表示批号在场景内重复。`COMMAND_CONFLICT` 表示命令与模式不符，`SCENE_EXISTS` 表示同场景已创建，`UNKNOWN_SCENE`、`UNKNOWN_REVISION` 表示查询目标不存在。`INFEASIBLE_DIVERSION` 表示换砂课目的分流无法按拍初库存、波强或通路限额兑现，整拍回滚。`INVALID_*`、`DUPLICATE_KEY`、`INPUT_FILE` 分别指格式、重复键和文件读取问题。
- `1` 表示存储失败或审计发现差异。审计差异包含首个不一致的修订、实体和差额。显式写事务取锁后读版本，每拍的库存、分录、批处置和事件回执一起提交或回滚。

## 离线演示复算

以下是通过正式 CLI 运行各夹具后逐拍读取的数值。各场景 `audit` 所报告的守恒差额均为零。

| 分支 | 数值与决定 |
| --- | --- |
| `alpha-normal` | A 首拍剥离细沙 4 kg、粗沙 2 kg。细沙各 2 kg 入海与到 B，粗沙 2 kg 入 A 上滩。A 下滩波后为 `(4,2)` kg，缺口 4 kg。接收 `(3,1)` kg 后为 `(7,3)` kg，`RESTORED`。A 根区排水 2 L、排盐 2 g，余 6 L 与 6 g，覆盖 1。 |
| `alpha-recovery` | `(3,2)` kg 超过 4 kg 缺口，拒收。A 下滩仍 `(4,2)` kg，B 已收细沙 2 kg，A 已排盐 2 g。次拍接收新批 `(3,1)` kg，缺口归零，恢复。历史修订 2 保留拒收。 |
| `beta-normal` | A 上滩发 3 kg、沙丘发 2 kg，B 发沙丘细沙 1 kg 到场外。B 收 5 kg，障截 4 kg，越障 1 kg，沙丘仍 1 kg，净变 0 mm，覆盖升到 2。A 净变 −2 mm，覆盖降到 0。 |
| `beta-reverse` | 首拍 B 截 2 kg、越障 3 kg，沙丘余 3 kg、净变 +2 mm，覆盖降到 0。次拍 B 发 2 kg 到 A，A 上滩发 2 kg 到场外后余 3 kg。A/B 沙丘为 2/1 kg，净变为 +2/−2 mm，A 因埋压维持覆盖 0。B 旧障存仍为 2 kg。 |
| `gamma-normal` | A 灌淡水 4 L，排水 2 L、蒸发 2 L，余 4 L、0 g，覆盖升到 3。次拍预算为 0，B 沙丘仍 0 kg、覆盖升到 2。 |
| `gamma-flush` | A 首拍灌水 4 L、盐 12 g，排水 2 L、排盐 3 g、蒸发 2 L，余 4 L、9 g，覆盖降到 1。次拍中断回滚至首拍，原键重试按拍初覆盖 1 发沙 2 kg，B 沙丘余 2 kg、覆盖为 0。A 淡水冲洗 6 L、排水 4 L、排盐 3 g，余 6 L、6 g，覆盖恢复到 2。 |
| `profile-bench` | B 同拍有波强 4，仍保留从 A 收到的 2 kg。A 三批核定前缺口为 10、6、6 kg，中批拒收，其余接收，最终细粗沙 `(6,4)` kg。 |
| `drift-bench` | B 首拍满容越障 2 kg。次拍清出 2 kg 后截留 2 kg，先前进入沙丘的 2 kg 吹至场外，B 沙丘归零。 |
| `roots-bench` | A 首拍蒸干 4 L 留盐 2 g，原因依次为 `DRY`、`SALTY`、`EXPOSURE`。次拍补水 2 L，盐度恰为 1，覆盖恢复到 2。 |

首版范围之外包括潮位浸没时窗、多层滩体、二维风场、沙障结构损伤、地下毛管补给、多物种定植、剖面测量同化和料源级配配伍。
