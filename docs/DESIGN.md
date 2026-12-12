# PUKEY 对局观察与单步控制工具

> 需要实机操作一整局的 AI 请先读 [AI_PLAYBOOK.md](AI_PLAYBOOK.md)：游戏机制、STATE、动作、决策与排错都在那里。本文是实现设计，不是操作手册。

调用者读取公开快照，决定下一步并显式提交。默认后端通过 Named Pipe 上的 JSON-Lines RPC 与 C++ DLL 通信。`--backend external` 保留外部只读内存与前台输入路径。

两个后端都遵守公开信息白名单和默认零扣费。正价动作需要会话显式授权、动作携带扣费意图及上限、当前报价与余额通过校验。DLL 路径使用稳定的对局 ID、决策版本和动作 ID 做提交与确认。

## 1. 已确认事实(设计依据)

| 事实 | 来源 |
|---|---|
| UE 5.8(CL 58902052)Shipping;无控制台、无 Python/RemoteControl 插件;无 PDB;exe 内无 `GWorld`/`GUObjectArray` 字符串 | exe 静态扫描 |
| 对局状态机是蓝图 `GA_MainGameState_*`(20 个),胜负态是原生 `MainGameStateAbility_Win/Lose/Draw`;外部只能用键鼠驱动 | 蓝图流程调研 |
| 原生类带反射属性:`MainGameSubsystem`(`CurrentCoins`、`bIsGamePhase`)、`MainGameDirector`(`MaxCoins`、`HandDiscardCoinPerCard`)、`PlayerProgressSubsystem`;醉意与上限在饮酒者状态组件上(`CurrentAlcohol`、`FamCurrentAlcohol`、`AlcoholMax`、`FamAlcoholMax`) | exe 名称表 |
| `Bacchus.MainGame.State.*` 标签只有 5 个:`PlayDrinkToBoard`、`SelectTrickCard`、`PlayerSelectGlass`、`SuggestChangeRules`、`CoinFlip`;其余阶段(洗牌、梵选杯、干杯、爆点)没有标签 | exe 名称表 |
| 回合计数 `CurrentTurn`;关卡轮次 `CurrentRound`/`CurrentRoundIndex`;梵诡计量 `FamRuleGauge`/`FamRuleGaugeMax` | exe 名称表 |
| 状态切换有过渡输入锁 `TransitionInputLockSeconds`;另有菜单锁 `IsMenuInputLocked` | exe 名称表 |
| 存在跳过喝酒、喝两杯的状态标签(`SkillEffect.Drink.Skip.Player`、`Drink.Twice.*`),不能假设一杯只加一次醉意 | 蓝图流程调研 |
| 选杯:键盘 `IA_Select_Left/Right`(A/←、D/→)移动焦点,`IA_Common_Next`(Enter/空格)确认;**选中即喝,无二次确认** | 输入映射调研(配对为高置信推断,待实测) |
| 酒桌(换酒单/确认)、出牌、梵诡建议、战后选卡是 UMG 可导航按钮,同时支持鼠标点击 | 同上 |
| 三只杯子是 3D 物体,屏幕位置随相机模式变化,不能硬编码坐标;`BP_Glass` 不在 exe 名称表中(纯蓝图) | 截图 + 资产 |
| exe 文件内没有 FName 条目块;名称池在运行时于堆上构建 | 审核核对 |

## 2. 总体架构

```mermaid
flowchart LR
  G[游戏线程] <--> D[进程内 C++ DLL]
  D <-->|Named Pipe JSON-Lines RPC| C[BridgeClient]
  C <--> S[公开快照与知识账本]
  S --> P[调用者核对状态与规则建议]
  P --> A[语义动作执行器]
  A --> C
  B[GameSession] --- S
  B --- A
  R[外部只读内存] --> S
  A --> K[外部前台键鼠]
```

| 模块 | 职责 |
|---|---|
| `native/`、`injector.py`、`bridge.py` | 验证目标进程和连接，提供快照、语义变更、诊断及动作结果查询 |
| `state.py` | 构造同帧公开状态、上下文和元数据，以公开饮酒事件回填账本 |
| `actions.py` | 校验阶段、目标和费用，提交动作并核对实际效果 |
| `tool.py` | 提供 CLI、REPL、阶段等待、单步执行与结果确认 |
| `policy_rules.py` | 根据公开快照生成建议，提供卡牌和弹窗条件判断 |
| `mem.py`、`locate.py`、`input.py` | 支持外部兼容路径，读取运行时状态并验证前台键鼠操作 |

DLL 模式支持后台执行。读取状态不会提交动作。停止提交即可结束本次操作。

```powershell
python -m pukey_ai.tool observe
python -m pukey_ai.tool repl
python -m pukey_ai.tool wait-phase discard select_trick --timeout 10
python -m pukey_ai.tool --mode dev trace poll --params '{"max_events": 200}'
```

## 3. 观测:STATE

### 3.1 信息公平(硬规则)

快照由 `state.py` **按白名单逐字段构造**;策略只接收快照,拿不到内存句柄。白名单与黑名单如下,离线测试断言黑名单键不出现在快照中。

| 允许进入 STATE | 禁止进入 STATE |
|---|---|
| 双方醉意与上限、硬币、回合计数 | 未揭示杯子的度数;洗牌前酒与杯位的对应关系 |
| 洗牌后公开的酒单多重集(排序后输出) | 牌堆抽取顺序、RNG 状态、`DrinkDeck` 顺序 |
| 已揭示杯子的度数及其来源 | `CandidateGlasses` 与酒的映射 |
| 手牌(画面可见部分)、等级、可用状态、费用 | 硬币翻转的预结算结果(`bFront`、`SealChance` 等) |
| 当前梵诡编号与计量 | 尚未展示的下一条梵诡 |
| 费用、按钮禁用状态 | 梵的选杯算法参数(`DA_Fam_SelectGrassAlgorithm` 的各项概率) |

杯子度数的揭示只来自三条途径,由知识账本 `Ledger` 记录,每次洗牌清零:

- `check`:查验揭示的杯子。
- `drink`:干杯后双方喝下的杯子,度数可见。
- `deduced`:已知两杯且酒单多重集只有两种酒时,第三杯由排除法得出。

### 3.2 字段

[桥接协议](BRIDGE.md) 定义 RPC v1 和快照 v2。DLL 路径提供酒桌焦点、模态、报价、弃牌与饮酒事件。弃牌时即便桌上没有酒杯，也可能仍在局内。按 `deal_id` 区分不同洗牌，按 `bridge_epoch` 和 `match_id` 区分桥接实例和对局。

以下字段表记录外部后端的状态与读取来源。读不到的字段填 `null`。

| 字段 | 类型 | 说明 |
|---|---|---|
| `phase` | 字符串或 `null` | `play_board`(酒桌)、`select_trick`(出牌)、`select_glass`(玩家选杯)、`suggest_rules`(梵诡建议)、`coin_flip`、`other`(在对局中但不属于以上阶段)、`null`(不在对局或读不到)。来源是能力系统组件上生效的 `Bacchus.MainGame.State.*` 标签。 |
| `in_game` | 布尔值 | 是否处于对局中:棋盘上摆着酒杯即为对局中。(`BCS_GamePhaseSubsystem.bIsGamePhase` 在轮盘对局中读作 0,不能用作此判据。) |
| `input_locked` / `menu_locked` | 布尔值或 `null` | 输入锁(能力系统组件的 `UserAbilityActivationInhibited`)、菜单锁(来源未定,恒为 `null`) |
| `me` | `{alcohol, max, coins, level}` | |
| `fam` | `{alcohol, max, trick, trick_gauge, trick_gauge_max}` | |
| `turn` | 整数或 `null` | 对局内回合(`CurrentTurn`) |
| `round` | 整数或 `null` | 关卡轮次 |
| `menu` | 排序后的数组或 `null` | 洗牌后公开的多重集 |
| `glasses` | 数组 | 每项 `{slot, deg, deg_source, destroyed, blessings}`;未揭示时 `deg` 为 `null` |
| `allowed` | 数组或 `null` | 梵诡对可选酒的限制(03、08、11) |
| `hand` | 数组 | 每项 `{idx, id, lv, face_up, threshold, cost, blocked, usable}`;背面或随机时 `id` 为 `null`、`face_up` 为 `false`;`blocked` 取 `none`、`threshold`、`coins`、`trick`、`unknown` |
| `card_selected` | 整数或 `null` | 技能目标模式下的卡牌 ID，手牌下标另见 `hand[].idx` |
| `focus_glass` / `focus_card` | 整数或 `null` | 当前焦点 |
| `change` | `{cost, free_used, available}` | 酒单 Change |
| `trick_change` | `{cost, available}` | 梵诡 Change |
| `prompt` | `{options, default}` 或 `null` | 弹窗与对话的选项 |
| `effects` | 数组 | 画面可见的持续效果(醉意修正、跳过喝酒、喝两杯等) |

### 3.3 定位失败的分级

根据 `status` 和可读字段判断可用功能。

| 级别 | 条件 | 行为 |
|---|---|---|
| L0 | 名称池或对象定位失败 | 只打印诊断,不发任何按键 |
| L1 | 仅可读到 `in_game` | 暂停操作，检查桥接状态 |
| L2 | 核心状态可读 | 继续校验阶段、锁、目标和费用 |

## 4. 外部后端内存定位(`locate.py`)

不依赖版本偏移表,每一步都有结构自校验;校验不过即判失败,进入 L0/L1。以下各条均为活进程实测结论(Ver.1.0.0)。

1. **模块基址与指纹**:取主模块基址与镜像大小;用 exe 的大小与修改时间做指纹,与 `offsets.json` 不一致则丢弃缓存。
2. **名称池**:池块为 **128 KB**,地址按 64 KB 对齐但**互不相邻**,所以不能按地址推算块序号。分配器的块表 `Blocks[]` 位于 exe 镜像(.data):先用锚名字节串(`CurrentCoins`、`MainGameSubsystem`、`BlueprintGeneratedClass`)找到含锚名的块,再在镜像里找指向该块的指针槽,沿槽位向前回溯到表头。表内每一项都必须能解析为名称块,且全部锚名都能在表内解析。条目头为 `u16`:长度 = `头 >> 6`,最低位为宽字符标志。条目 ID = `(块序号 << 16) | 块内偏移 >> 1`。
3. **UClass**:活对象有镜像内的 vtable 与较小的 `InternalIndex`。`Class` 对象的 `ClassPrivate` 指向自身;`BlueprintGeneratedClass` 及所有蓝图生成类的 `ClassPrivate` 指向 `Class`。蓝图类带 `BCS_` 前缀(如 `BCS_MainGameSubsystem`),内部按短名索引。
4. **属性偏移**:属性不是链表,按「所属类指针」扫描。`FProperty` 布局:`ClassPrivate`(+0x8,所属类地址 | 标志位)、`OwnerVariant`(+0x10)、`NamePrivate`(+0x18)、`ArrayDim`(+0x28)、`ElementSize`(+0x2C)、`PropertyFlags`(+0x30)、`Offset_Internal`(+0x3C)。对 `类地址 | 1` 与 `类地址` 各做一次精确扫描,命中处 +8 即属性节点,按名称校验。
5. **实例**:活 Actor 多为蓝图生成子类(如 `BP_Board_C`),需沿 `SuperStruct`(+0x40)继承链匹配目标类。再按 Outer 链排除模板:自身或 Outer 链上出现 `Default__` 的不是活对象;Outer 链到达 `Level`/`World`/`GameInstance` 的才是活对象,世界子系统的 Outer 直接是关卡包。堆中还有一份带相同类指针的序列化类表,它们没有镜像内 vtable,天然被排除。
6. **角色**:`MainGameSubsystem.Player` / `.Bartender` 指向双方 Actor,其 `DrinkerStatus` 指向状态组件(醉酒度、上限、等级)。
7. **缓存**:类属性表只取决于 exe 版本,按指纹缓存在 `offsets.json`;名称池与实例地址每次启动都重新定位。冷启动约 3.5 分钟,热启动约 45 秒。
8. **阶段识别**使用 `state.py` 中的阶段读取逻辑。阶段未知时等待下一帧，不能仅凭桌上有酒杯推断可以选杯。

外部后端支持通过 `offsets["fields"]` 补充字段映射。部分字段还有专用读取逻辑，最终无法确定的值保留为 `null`。

## 5. 动作与确认

DLL 后端校验阶段、输入锁、目标和费用，按对局 ID 与决策版本提交。出牌只传 `idx`，选目标时单独提交 `select_glass`。示例见 [实战手册](AI_PLAYBOOK.md) §3.5。

**下表和 §5.1 至 §5.3 仅适用于外部键鼠后端。** `actions.py` 先检查动作格式和阶段，再执行输入。

`slot` 与 `target` 是酒杯在棋盘上的 **0 基序号(0..2)**,与 STATE 里 `glasses[].slot`、`focus_glass` 同一套编号。策略层与动作层统一使用这套编号。

```jsonl
{"act":"glass","slot":0}
{"act":"card","idx":2}
{"act":"card","idx":2,"target":1}
{"act":"choose","idx":0}
{"act":"pointer","name":"accept"}
{"act":"change_menu"}
{"act":"change_trick"}
{"act":"skip"}
{"act":"wait","ms":500}
```

| 动作 | 合法阶段 | 按键序列 | 预期效果(确认谓词) | 幂等 |
|---|---|---|---|---|
| `glass` | `select_glass` | 移动焦点到目标杯,再按 Enter | 离开 `select_glass` 阶段 | 否 |
| `card` | `select_trick` | 点手牌 `idx`;带 `target` 时再选目标杯 | 手牌减少,或 `card_selected` 变化 | 否 |
| `choose` | `coin_flip`、`suggest_rules`、`prompt` 非 `null` | 点第 `idx` 个选项 | `prompt` 变化或阶段变化 | 否 |
| `pointer` | 任意(调用方保证界面) | 移动光标到命名坐标,悬停 0.3s,左键单击,再把光标移出游戏窗口 | 任一可观测字段变化 | 否 |
| `change_menu` | `play_board` | 点 Change | 酒单变化,或硬币减少、`free_used` 变真 | 否 |
| `change_trick` | `suggest_rules` | 点 Change | 硬币减少或梵诡编号变化 | 否 |
| `skip` | `suggest_rules`、`play_board` | 点跳过或按左方向键 | 阶段变化 | 否 |
| `wait` | 任意 | 无 | 无 | 是 |

`shot`(Take a Shot)在联调确认语义前不实现:执行器收到即拒绝并记录。

### 5.1 选杯(`glass`)——2026-12-11 实测修订

1. 进入阶段先等 `NAV_SETTLE=1.4s`:转场输入锁会吞掉最初的按键(实测一次 `skip` 因此把高亮走到牌上,打出了一张牌)。
2. **焦点可读**(`focus_glass` 非 `null`)时按方向键走一步、轮询到期望值再下一步。`bIsFocusing`/`IsFocused` 在按键后 **0.3–1.3s** 才更新,且中间会短暂全 0,所以**不能读一次就判定**;`_await_focus` 轮询上限 3s。
3. 焦点读不到时先等 `GLASS_WAKE_WAIT=8s`(发牌动画期间杯子的对象指针为 0,实测可达 ~20s),再按一次右方向键唤醒,然后回到第 2 步。走不到目标就拒绝并记录 `focus_not_reached`,不发 Enter。
4. 技能目标模式(`effects` 含 `skill_target`):杯子被从棋盘摘下,`focus_glass` 恒 `null`,且界面用的是**鼠标悬停**高亮 → 只能用 `pointer` 点 `cup0..cup2` 的归一化坐标。

### 5.2 按钮、手牌与鼠标例外

键盘是主路径;只有以下两处用鼠标,且**用完立刻把光标移出游戏窗口**(`park_cursor`),否则残留的悬停会抢走 3D 高亮:

| 名字 | 归一化坐标(1920x1080 实测) | 用途 |
|---|---|---|
| `accept` | (0.900, 0.760) | 梵诡建议的"接受" |
| `change` | (0.108, 0.780) | 梵诡建议的"更改" |
| `cup0/1/2` | (0.388/0.487/0.584, 0.790) | 技能目标杯 |

**梵诡弹窗的键盘在"更改"买不起时完全失效**(按钮禁用后焦点卡住:实测 right/left/down/up/tab/q/e/space 均无反应),所以该弹窗一律用 `pointer`,不按高亮位置猜。`layout.json` 的 `buttons` 可覆盖上表坐标。

出牌行:`[全部手牌][跳过出牌]`,**进入时什么都不选**,第一次按方向键落在第 1 张牌;卡 `k` 需要 `k` 次右,跳过需要 `len(hand)` 次右(不可用的牌**也参与导航**,点它只是没效果)。行焦点没有可靠内存来源(`card_selected` 是技能 ID,不是行号),因此该行动作**不重试**。

### 5.3 发送前的检查

每次注入前一刻重新读取:

- 前台窗口仍是游戏窗口,否则先 `focus_game()` 把游戏切到前台(实测队友窗口抢走焦点时按键会发给别的窗口)。
- `input_locked` 为假且 `menu_locked` 为假。
- `phase` 在该动作的合法阶段内。
- 键盘导航类动作(`card`/`skip`/`glass`)先把光标移出游戏窗口。
- 目标杯/按钮类点击不在 `_nav_ready` 里加"光标在窗口内就拒绝"的硬拦截:实测静止光标不影响键盘导航,硬拦会误拒合法动作。

## 6. 单步执行与结果确认

`observe` 返回公开状态、合法动作和可选建议。`act` 接收一个明确动作。REPL 调试命令 `step` 和 JSON 命令 `auto_step` 只尝试一次建议，DLL 路径用同一帧决策和校验。

`GameSession` 提交一次后轮询结果。只有 `status=done` 且 `confirm=applied` 才算成功。桥接报告 `next_ready=false` 时继续等待，最长等待窗口为 20 秒。窗口到期后仍须重新观察界面。遇到 `outcome_unknown`、桥接实例变化或对局切换时，先确认当前状态，避免重复扣费。


## 7. 策略层

接口:`decide(state: dict) -> dict | None`。规则策略只在 `phase` 属于已知集合时决策,其余返回 `None` 等待。

### 7.1 规则策略(默认)

| 阶段 | 决策 |
|---|---|
| `play_board` | 优先判断醉意余量和能否安全饮用，随后比较公开加成、酒单跨度和免费次数。正价换单受预算、报价上限及会话授权约束。 |
| `select_trick` | 依次判断:① 梵诡 09 且无法出牌 → 跳过;② 有可用的查验且杯子信息不全 → 出查验;③ 有可用的钟且自身有安全杯 → 出钟;④ 梵剩余 ≤ 可做出的 99(已祝福杯的度数 × 倍率 ≥ 梵剩余)且自身安全 → 补刀;⑤ 有双杯且满足 `hi > 3·mid`(信息不全时 `hi > 3·mid` 按最坏情况不成立)且 `S − hi < R` → 出双杯;⑥ 否则跳过出牌 |
| `select_glass` | 已知安全杯中度数最小的;梵诡 17(须喝严格更烈的酒)等特判按文档;全部未知时选期望最小的位置;没有任何安全杯时选最小期望杯 |
| `suggest_rules` | 默认 `accept_trick`。仅当展示的梵诡在不利集合且报价、余额与授权都符合要求时考虑 `change_trick`。 |
| `discard` | 从未选中的可弃牌按保留价值、重复和可用性选择一张。达到要求后确认。 |
| 阻断模态 | 只建议关闭已验证的免费教程或提示。其余弹窗等待用户处理。 |
| `coin_flip` | 提交语义翻币动作。 |
| 其余 | 等待 |

卡牌数据(等级、门槛、倍率)是静态表,放在 `policy_rules.py` 顶部,取值来自策略文档 §3 与 §12.2。

## 8. 验证

离线用例、实机复测项与联调顺序见 [测试指南](TESTING.md)。
