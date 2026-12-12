# PUKEY 实机操作手册（AI 专用）

> 适用构建：`151385088 / 1797003956`（2026-12-12 实测）
> 目标读者：接手本目录、需要通过 `pukey_ai` 工具**手动逐步**打通一整局的 AI。
> 初次检出请先看 [构建与启动](README.md)。实战按 §0 至 §4 阅读，按需查阅 §5 决策表和 §7 错误码。
> 操作模式为**手动逐步**。每次先用 `observe` 读取状态，再用 `act` 提交一个动作。

---

## 0. 30 秒交接

以下命令在游戏根目录运行，路径按本机安装位置调整。

```powershell
cd D:\steam\steamapps\common\PUKEY_GODDESS_SHOT_TRICK

python -m pukey_ai.tool status      # 期望 level=L2、ready 全 true、pe.hooked=true
python -m pukey_ai.tool observe     # 读当前 STATE
```

之后每一回合按这个循环：

```text
observe → 判断 phase → 按 §5 选动作 → act → 等 phase/字段变化 → observe
```

三条红线：

1. **每次只提交一个动作**，等结果返回后重新观察。
2. **不要在 `phase=null/other`、`input_locked=true`、`allowed=[]` 时硬发动作**；先等。
3. **动作返回 `not_applied` / `outcome_unknown` 时先重新 `observe`**，不要连续重发非幂等动作。

---

## 1. 环境与自检

| 项 | 值 |
|---|---|
| 游戏进程 | `PUKEY_GODDESS_SHOT_TRICK-Win64-Shipping.exe` |
| 游戏 exe | `PUKEY_GODDESS_SHOT_TRICK/Binaries/Win64/` |
| 工具根 | `pukey_ai/` |
| 桥接 DLL | `pukey_ai/native/pukey_bridge.dll` |
| 偏移缓存 | `pukey_ai/offsets.json` |
| 当前构建 | size `151385088`，mtime `1797003956` |
| 当前 RVA | names `0x884fb10`，objects `0x891db00`，PE `0x14cf1c0` |

### 1.1 `status` 期望输出

```json
{
  "level": "L2",
  "ready": {"actions": true, "drink_events": true, "snapshot": true},
  "pe": {"hooked": true, "vt_index": 74},
  "bindings_count": 11
}
```

`level`：

| 级别 | 含义 | 能否操作 |
|---|---|---|
| L0 | 名称池/对象定位失败，或 PE 钩子失败 | 不能，查 §8 |
| L1 | 只能读到 `in_game` | 暂停操作，查 §8 |
| L2 | 快照+语义动作可用 | 可以 |

### 1.2 `observe` 期望

成功时是一行 JSON，含 `state`、`context`、`meta`：

```json
{
  "state": {"phase": "play_board", "in_game": true, "me": {"alcohol": 0, "max": 56, "coins": 411}, "...": "..."},
  "context": {"bridge_epoch": "...", "match_id": "m-1", "deal_id": "d-1", "decision_revision": 1},
  "meta": {"legal_actions": ["confirm_board", "reroll_board"], "suggested_action": {"act": "confirm_board"}}
}
```

失败时：

```json
{"ok": false, "reason": "ERR_SELFTEST_FAILED"}
```

→ 说明游戏更新或 DLL 未注入，按 §8 处理。

---

## 2. 游戏机制（通关所需）

### 2.1 一局的结构

```mermaid
flowchart LR
  A[酒桌 play_board] --> B[洗牌]
  B --> C[出牌 select_trick]
  C --> D{卡牌需要目标?}
  D -- 是 --> E[选目标杯 select_glass skill_target]
  E --> C
  D -- 否 --> F[结束出牌 skip_trick]
  F --> G[玩家选杯 select_glass]
  G --> H[梵选剩余杯]
  H --> I[双方干杯]
  I --> J{梵喝满3杯?}
  J -- 是 --> K[梵诡 suggest_rules]
  J -- 否 --> A
  K --> A
```

- `turn` 从 0 开始，HUD 显示 1 基。
- `round` 是关卡轮次；`state.round` 可能是全局计数（如 18），**以 `state.hud_counters.round` 为准**（如 2）。
- 每次洗牌后 `deal_id` 变化，杯位知识清零。

### 2.2 核心数值

| 概念 | 规则 |
|---|---|
| 醉意 `alcohol` | 既是血条也是经验；喝下度数直接加到自己 |
| 上限 `max` | 当前醉意 ≥ 上限即爆；同时是卡牌等级门槛 |
| 安全余量 `R` | `R = max - alcohol`；只能安全喝 `< R` 的酒（即 `≤ R-1`） |
| 干杯 | 双方同时喝各自选中的杯；梵后手，从剩余杯选 |
| 爆 | `alcohol >= max` |
| Overkill | 梵最终 `>= fam.max + 10`；额外硬币并解锁房间 |
| 生命 | 输一局掉 1 根蜡烛；等级/硬币保留 |
| 水 | 度数 `-3`；自己喝回血，给梵喝资敌 |

#### 胜负判定

- **你赢**：梵的醉意达到/超过她的上限（`fam.alcohol >= fam.max`）。
- **你输**：你的醉意达到/超过你的上限（`me.alcohol >= me.max`）；输一局掉 1 根蜡烛。
- **Overkill**：梵最终 `fam.alcohol >= fam.max + 10`；额外硬币，并解锁房间/剧情。
- **平局**：作废重打（以游戏提示为准）。
- **终杯宣告（梵诡 14）**：只有 Overkill 算赢；梵非 Overkill 超限时回到 `fam.max - 6`，等于回血。此时优先 Change 或先磨到 `fam.max + 10` 的 Overkill 线。

### 2.3 酒桌 `play_board`

字段：

- `board_bottles[]`：每瓶 `{slot, degree, name, is_special}`，度数是公开的。
- `menu[]`：洗牌后公开的多重集（排序后）。
- `board_bonus.coin_bonus` 是确认前的预估奖励。实际入账以结算前后 `me.coins` 的变化为准，注意同一时段的其他收支。
- `change`：`{cost, free_used, free_remaining, available}`；每个 Round 前几次免费。

动作：

- `{"act":"confirm_board"}`：确认酒单，进入洗牌/出牌。**动画较慢，确认窗口 15s。**
- `{"act":"reroll_board"}`：换酒单；先看 `change.cost`。`cost=0` 免费；`cost>0` 需要会话 `--allow-spend` 且动作带 `allow_spend/max_cost`。

### 2.4 卡牌

卡牌只能在洗牌后、`select_trick` 阶段打出。`id` 与名称、门槛、效果：

| id | 名称 | 门槛 Lv1/2/3/MAX | 效果（实机/文档） |
|---:|---|---|---|
| 1 | 查验 Check | 1/13/25/37 | 揭示 1 杯；Lv2/3/MAX 额外 30/60/90% 再揭示 1 杯 |
| 2 | 双杯 Two-Hand | 2/14/26/38 | **你选 2 杯自己喝，梵喝剩下 1 杯**（实机 ★） |
| 3 | 冷静 Cool Down | 2/14/26/38 | 自己 −8 醉意（MAX −10），上限 −3/−2/−1/−1 |
| 4 | 恶魔的祝福 Blessing | 10/22/34/46 | 目标杯度数 ×2/×3/×4/×5，最终封顶 99 |
| 5 | 错乱之钟 Bell | 10/22/34/46 | 你喝 1 杯，梵喝剩余 2 杯；失败率 50/30/10/0% |
| 6 | 碎杯 Breakthrough | 2/14/26/38 | 砸 1 杯并跳过你的选杯；50/100% 得查验，MAX 得 2 张 |
| 7 | 兴奋剂 Doping | 1/13/25/37 | 抽恶魔之肝（−1/−2/−3/−4），持续 2 回合 |
| 8 | 天堂地狱 Heaven/Hell | 2/14/26/38 | 硬币：一杯变水(−3)或 9 度；结果随机 |
| 9 | 呕吐之吻 Pukey Kiss | 上限−4/−3/−2/−1 | 本回合醉意全转给梵，手牌清空 |
| 10 | 重置 Reset | 2/14/26/38 | 手牌重抽；25/50/100% 得查验 |

重要：

- **门槛以手牌实例的 `threshold` 为准**（当前 DLL 已按 `RequiredAlcohol` 修正），不要用 `GetSkillRank`；该函数返回的是已解锁等级，可能高于手上这张卡的实际等级。
- `usable` 来自游戏 `CanUseTrick`，是最可靠的门槛/封印判断。
- `blocked`：`none / threshold / coins / trick / unknown`。
- `lv` 影响祝福倍率；`lv=null` 时不要猜高倍率。
- **醉意档位决定倍率**（玩家实测）：醉意 10/22/34/46 以上分别是 ×2/×3/×4/×5。`threshold` 只判"现在能不能打"，倍率按你当前的已解锁档位结算——所以**低醉意打祝福等于白扔低倍率**（§2.10）。上面那条"别用 GetSkillRank 判门槛"只针对可用性；倍率以卡面/实测为准，`hand[].lv` 与本条冲突时按卡面。
- **钟失败的真实语义（实测 Lv1）**：牌照常消耗，但本回合**退回普通干杯**（你选 1 杯、梵从剩余选 1 杯），不是"梵仍喝 2 杯"。日志里表现为 `drink_events` 只有各 1 条。
- **呕吐之吻**：**不先结算你的爆点**，本回合度数整笔转给梵（玩家实测）；牌打出后手牌清空，所以必须**最后打**。

### 2.5 出牌与目标杯流程（实机 ★）

1. `select_trick`：`{"act":"play_card","idx":k}`。
2. 若卡需要目标，进入目标模式：
   - `phase` 变为 `select_glass`
   - `effects` 含 `skill_target`
   - `card_selected` 是卡牌 id（查验=1，祝福=4；双杯可能为 `null`）
   - `allowed` 被填成 `[0,1,2]`
3. 选目标：`{"act":"select_glass","slot":s}`。
4. 目标选完后**回到 `select_trick`**；还需要再 `{"act":"skip_trick"}` 才进入正常选杯。

**不要**给 `play_card` 带 `target` 字段：DLL 路径会拒绝（`unsupported_action`）。目标一律用后续 `select_glass` 完成。

补充（2026-12-12 实测）：

- 打完查验"直接进入选杯"是**游戏本身的两段式施法**，不是工具 bug；此时 `allowed=[0,1,2]` 只用于选目标杯，不是干杯选杯。
- 目标选完回到 `select_trick` 后**手牌仍在**，所以**同一回合可以连续打多张牌**（§2.10 核弹就靠这一点连点祝福）。
- 无目标模式的牌（`错乱之钟`/`双杯`）打完后 `card_selected=null`、`effects=[]`，`allowed` 会先短暂为 `[]`，等 1–2s 再变 `[0,1,2]` 后才选杯。

### 2.6 杯位编号（重要，实机 ★）

`state.glasses[].slot` 与动作 `slot` 是同一套 0..2 编号，但**槽位顺序与画面左右相反**：

- `slot 0` = 画面最右杯
- `slot 1` = 中间杯
- `slot 2` = 画面最左杯

不要按屏幕从左到右猜 `slot`；用 `deg`/`menu` 的度数决策。动作层按 `slot` 工作，画面只用于核对。

### 2.7 梵诡（每喝 3 杯触发一条）

`fam.trick` 是当前生效的梵诡 id；`prompt.trick` 是当前报价。`accept_trick` 接受，`change_trick` 花硬币换掉。

| # | 名称 | 效果 | 建议 |
|---:|---|---|---|
| 01 | 双倍 | 硬币/度数 ×2；梵诡计量也 ×2 | 规则触发加倍，慎用钟 |
| 02 | 三倍 | 全部 ×3；下一回合强制触发梵诡 | 提前备硬币 |
| 03 | 酒后水 | 混入水(−3) | 水是回血位，别送梵 |
| 04 | 地狱生命之水 | 混入 9 度 | 优先送梵 |
| 05 | 炼狱七宗罪 | 特殊酒出现率 ×2 | 高方差 |
| 06 | 阿斯塔龙舌兰 | 梵醉意减半 + 加入 Astaquila（度数动态） | 立刻 Overkill 或换 |
| 07 | 混沌诡计 | 手牌全随机 | 关键牌先打 |
| 08 | 殊死一搏 | 只剩 ≥5 度 | 自饮极危，靠钟/双杯 |
| 09 | 脑雾 | 卡牌门槛 +20 | 直接 Change |
| 10 | （空槽） | — | — |
| 11 | 末日决战 | 只剩水(−3)与 9 度 | 水可醒酒 |
| 12 | 限制 | 只能用随机一种卡 | 多类型提高命中率 |
| 13 | 恶魔谕令 | 梵醉意按她饮酒度数倒扣 | 必须 Change |
| 14 | 终杯宣告 | 只有 Overkill 能赢；非 Overkill 超限→梵重置到上限−6 | 必须 Change 或攒 Overkill |
| 15 | 宿醉 | 随机一张牌变烂醉（+1~+4，2 回合） | 低上限危险 |
| 16 | 障眼洗牌 | 可用卡背面随机排列 | 靠必得查验 |
| 17 | 梵的祝福 | 你喝 ≤ 她的度数 → 你上限 −10 | 抢强杯自饮（注意伤害） |
| 18 | 禁止 | 随机手牌禁用 | 别把斩杀压单牌 |
| 19 | 诡计税 | 用卡花硬币（实测每张 60–100） | 省硬币；`play_card` 必须带 `allow_spend/max_cost` |

**默认接受；只有 07/09/12/13/14/16/17/18/19 值得花钱换**（且 `trick_change.available` 为 true、硬币足够）。09/13/14 尤其优先换。

### 2.8 祝福与 99

- 祝福只放大**目标杯**；**多张祝福可以指向同一杯并叠加**（玩家实机验证，`glasses[].blessings` 是数组），最终值 `min(99, 杯度数 × 倍率连乘)`。
- 因此"一回合把手上所有祝福点到同一杯"能稳定搓出 99 度，这是本手册的**主打法**（§2.10）。
- 祝福还是要靠**钟/双杯/吻**把杯子送进梵嘴里；单靠祝福，梵会躲开。
- 99 不是万能斩杀：梵上限 100 时要先打 1 点；138 时要先打 39 点；Overkill 还要 +10。
- 祝福门槛 10/22/34/46（Lv1/Lv2/Lv3/MAX），装配前要先把醉意喝过门槛。

### 2.9 双杯的正确用法（实机修正 ★）

实机验证：**你选 2 杯自己喝，梵喝剩下的 1 杯**。所以：

- 想让梵喝高度杯 → **选两杯最小的自己喝**，把高度杯留给她。
- 自己喝两杯会叠加，先用 `R` 算能否活：`两杯度数之和 < R`。
- 只有“1-1-高”这类菜单值得；即 `hi > 3*mid`（梵随机）/ `hi > 2*mid`（梵对抗），且 `S - hi < R`、`hi >= 梵剩余`。
- 双杯需要跨两次选择记住已选杯位。若 `card_selected=2`，规则层不建议目标。该字段也可能为 `null`，此时普通选杯建议无法识别双杯，请手动选择。
- **双杯是核弹流的首选处决手段**（无 RNG、不要求贴上限），吻次之，钟最后（§2.10.6）。

### 2.10 核心打法：核弹流（多祝福叠 99 + 强制喂食）★

> 2026-12-12 按玩家实机结论改写，**取代旧的 R-first / 钟压制方案**。三个实机事实决定这套打法：
> 1. 祝福在**同一杯上叠加**，倍率连乘；
> 2. **醉意档位决定祝福倍率**：同一张祝福在醉意 10 / 22 / 34 / 46 以上分别是 ×2 / ×3 / ×4 / ×5，所以要"先泡酒、再搓弹"；
> 3. 呕吐之吻**不先结算爆点**，整笔转给梵。
>
> 旧方案靠磨血，但梵的耐久成长远快于玩家，久拖必翻车。核弹流把一局压缩成"攒牌 → 升档 → 一次处决"。

#### 2.10.0 记号

| 记号 | 含义 |
|---|---|
| `M` / `A` / `R` | 我的上限 / 当前醉意 / `R = M - A` |
| `F_rem` | `fam.max - fam.alcohol`；梵诡 14 生效时改用 `fam.max + 10 - fam.alcohol` |
| `D_hi ≥ D_mid ≥ D_lo` | 本 deal 三杯度数（查验 + 排除法得出） |
| `m` | 当前档位的祝福倍率（见下表） |
| `Πm` | 已点在这一杯上的倍率积 |
| `V` | `min(99, D_hi × Πm)` |
| `nuke_slot` | 核弹杯的 `slot`，本 deal 内固定不变 |

#### 2.10.1 先算三个数

```text
V_need = F_rem                                   （梵诡 14：F_rem + 10）
张数 n = 最小 n 使 D_hi × m^n ≥ V_need            （封顶 99）
处决预算（三选一，优先级见 2.10.6）：
  双杯：D_mid + D_lo ≤ R-1        主处决，无 RNG
  吻  ：R ≤ 4（Lv1；Lv2/3/MAX 分别 R ≤ 3/2/1）
  钟  ：D_lo ≤ R-1                保底，Lv1 有 50% 失败
```

#### 2.10.2 到 99 需要的祝福张数

| `D_hi` | ×2 档 | ×3 档 | ×4 档 | ×5 档 |
|---:|---:|---:|---:|---:|
| 5 | 5 | 3 | 3 | 2 |
| 9 | 4 | 3 | 2 | 2 |
| 15 | 3 | 2 | 2 | 2 |
| 25 | 2 | 2 | 1 | 1 |

只要求 `V ≥ V_need`（不是 99）时按公式少用几张；表是"打满 99"的上界。

#### 2.10.3 升档与处决是同一个约束

升档 = 加醉意 = 减 `R`，而处决都要花 `R`。**只在"升档后仍能处决"时升档**：

- 双杯能承受的最高档：`A ≤ M - (D_mid + D_lo) - 1`。
- 例：`M=56`、`D_mid+D_lo=10` → `A ≤ 45` → 只能到 ×4 档（34–45）。**×5（46+）与"5+5 双杯"互斥**，此时改走钟（`D_lo ≤ R-1`）或吻（`R ≤ 4`）。
- 例：`M=56`、`D_mid+D_lo=16`（如 15+1）→ `A ≤ 39` → 最高 ×4 档。
- 例：`M=56`、`D_mid+D_lo=30`（如 15+15）→ `A ≤ 25` → 只能 ×3 档。

#### 2.10.4 攒牌 + 泡酒（还没到装配条件的回合）

1. 每回合只喝 `D_lo`，控 `R`；用钟磨血（她喝 2 杯），把 `F_rem` 压到能一次打死的范围（≤99；14 号 ≤89）。
2. 泡酒升档：`A_target = min(最高可达档, M - (D_mid + D_lo) - 1)`，喝到刚好进档。
3. 手牌经营：祝福全留；查验 1–2 张；**双杯 1 张（主处决）**；吻 1 张；钟 1 张（保底）。
4. 弃牌只弃 天堂地狱 / 重置 / 兴奋剂 / 多余碎杯 / 多余冷静（每张 +20 币）。
5. `冷静` 会降醉意 = **降档**，装配前别乱打。

#### 2.10.5 装配（同一 deal 内完成）

1. `observe`：读 `menu`、`glasses`、`hand`，确定 `D_hi` 与 `nuke_slot`。
2. 三杯未知 → 先 `play_card(查验)` + `select_glass(未知杯)`；已知两杯 → `menu` 总和减掉已知杯得第三杯。
3. **确认档位**：读这张祝福的 `lv`/`threshold`。比你计划的档低 = 醉意不够，回去泡酒，别用低倍率浪费牌。若 `lv` 与卡面显示不一致，**以卡面为准**；处决后用 `drink_events[].degree` 反推真实倍率（`degree / D_hi` 就是本次算出的 `Πm`），记进账本。
4. 连打祝福：`play_card(idx=祝福)` → `select_glass(nuke_slot)` → `observe` 确认 `glasses[nuke_slot].blessings` 多了一条；直到 `D_hi × Πm ≥ V_need`。
5. 装配期禁用：**碎杯**（砸目标杯）、**天堂地狱**（改度数）、**重置**（换手牌）、**冷静**（降档）。

#### 2.10.6 处决（优先级：双杯 > 吻 > 钟）

| 顺序 | 条件 | 操作 | 风险 |
|---|---|---|---|
| ① **双杯** | `D_mid + D_lo ≤ R-1` | `play_card(双杯)` → `select_glass(D_mid)` → `select_glass(D_lo)`，**绝不选 `nuke_slot`** | 无 RNG；自己吃两小杯 |
| ② **吻** | `R ≤ 4`（Lv1）且手上有吻 | `play_card(吻)`（**手牌最后一张**）→ `select_glass(nuke_slot)` | 无 RNG；清空手牌；要求几乎满醉 |
| ③ **钟** | `D_lo ≤ R-1` | `play_card(钟)` → `select_glass(D_lo)` | Lv1 50% / Lv2 30% / Lv3 10% / MAX 必成；**失败=普通干杯，核弹作废** |

为什么这个顺序：

- 双杯既不掷骰子，也不要求你贴着自己的上限，只要两小杯还喝得下；
- 吻同样不掷骰子，但门槛是"几乎满醉"（`R ≤ 4`）且会清空手牌，只能当收尾；
- 钟是唯一会掷骰子的，Lv1 一半概率把整颗核弹打水漂，所以排最后，只在没有双杯、又够不到吻时用。

#### 2.10.7 不能处决时（止损）

- **装配前提是至少有一种处决可行**：`D_mid+D_lo ≤ R-1`（双杯）或 `R ≤ 4`（吻）或 `D_lo ≤ R-1`（钟）。三种都不成立 → 本 deal 不要装配，继续磨血/泡酒，祝福留到下一 deal。
- 已经装了祝福却送不出去：优先钟（哪怕 50%）；连钟都没有就正常干杯认赔，**绝不能自己喝核弹杯**。
- 钟失败：核弹随本 deal 一起消失，重新攒；不要立刻再打第二张钟。
- `R ≤ 1` 且没有吻/碎杯：只能喝最小杯赌不爆，或碎杯跳过选杯（§2.10.5 的例外场合）。

#### 2.10.8 梵诡适配

| id | 影响 | 处理 |
|---|---|---|
| 09 脑雾 | 祝福门槛 +20，装配打不出 | Change |
| 13 恶魔谕令 | 梵按饮酒度数倒扣 | Change |
| 14 终杯宣告 | 必须 Overkill：`V_need` 改 `F_rem + 10` | 优先 Change；换不掉就多攒一张祝福 |
| 12 限制 | 只能打一种卡 → 无法连点祝福 | Change |
| 18 禁止 | 随机手牌被封 | Change |
| 17 梵的祝福 | 我喝得比她少 → 我上限 −10 | 双杯（我喝小的）反而安全；别自己喝大杯 |
| 07 混沌诡计 | 手牌全随机 | 先把手里祝福打光 |
| 19 诡计税 | 每张卡 60–100 币 | 装配前备 300+ 币，`play_card` 带 `max_cost:150` |
| 02 三倍 | 杯度 ×3，处决预算也 ×3 | 重算 `D_mid + D_lo ≤ R-1`，别按旧数喝 |

#### 2.10.9 一回合伪代码

```text
D_hi, D_mid, D_lo, nuke_slot = 已知三杯（未知先查验）
V = min(99, D_hi * Πm)
if V < V_need:
    if 有钟 and D_lo <= R-1: 钟                 # 磨血
    else: skip_trick; 喝 D_lo
else:
    while 有祝福 and V < V_need:
        play_card(祝福); select_glass(nuke_slot); observe()   # 确认 blessings 增加
    if D_mid + D_lo <= R-1:        双杯 → select_glass(D_mid) → select_glass(D_lo)
    elif R <= 4 and 有吻:          play_card(吻) → select_glass(nuke_slot)
    elif D_lo <= R-1 and 有钟:     play_card(钟) → select_glass(D_lo)
    else: skip_trick                            # 本 deal 放弃
```

#### 2.10.10 算例

**例 1（本局实际）**：`M=56, A=12, R=44`；`fam.max=138, fam.alcohol=82 → F_rem=56`；`D_hi=5, D_mid=5, D_lo=1`。

- 双杯预算：`5+1=6 ≤ 43` ✔；即便泡到 ×4 档（`A=34, R=22`）仍 ✔。
- 泡酒到 `A≥34`（×4），装配 `5×4×4=80 ≥ 56` → 2 张祝福。
- 处决：双杯选 `5` 与 `1`，自己 +6（`A=40`，未爆），梵吃 80 → `82+80=162 ≥ 148` = Overkill。

**例 2（只能吻）**：`F_rem=99, R=3`，`D_hi=15`，手里 3 张 ×2 祝福 + 吻。

- `15×8=120→99 ≥ 99` ✔；`R=3 ≤ 4` ✔；但双杯要 `D_mid+D_lo ≤ 2`，多数桌不成立 → 走吻。
- 顺序必须是：三张祝福全点 `nuke_slot` → **最后**打吻 → `select_glass(nuke_slot)`。

**例 3（磨血期）**：`F_rem=120 > 99`，核弹必不够。

- 先钟/普通干杯把 `F_rem` 压到 ≤99（14 号 ≤89），同时泡酒升档；期间不要装配。

### 2.11 安全与换单阈值

- 免费首换：`range >= 5` 保留，否则重掷。
- 付费 1：`range >= 3` 才考虑。
- 付费 3：不换。
- 接近爆点 `R <= 6`：不看 range，先看 `min(menu) <= R-1`。
- 梵诡换单报价是浮动的：实测见过 `100 / 200 / 300 / 350`。想拦 13/14 这类必换项，`max_cost` 直接给当前 `trick_change.cost`，不要写死 250（250 会放过 350 的 14 号）。

---

## 3. 工具

### 3.1 架构

```mermaid
flowchart LR
  G[游戏线程] <--> D[进程内 C++ DLL]
  D <-->|Named Pipe JSON-RPC| P[Python bridge]
  P --> S[公开 STATE 白名单]
  S --> A[调用者判断]
  A --> E[语义动作执行器]
  E --> D
```

- DLL 负责反射读状态、Hook `ProcessEvent`、提交语义动作；Python 负责白名单快照、动作校验、确认。
- **公平性**：STATE 不包含未揭示杯位、牌堆顺序、RNG、`CandidateGlasses` 等；不要尝试用 dev inspect 读这些。
- 日常只用 `dll` 后端；`external` 是兼容路径，冷启动慢（约 2–4 分钟）。

### 3.2 文件入口

| 文件 | 用途 |
|---|---|
| `pukey_ai/tool.py` | CLI：`status/observe/wait-phase/act/repl/watch` |
| `pukey_ai/state.py` | 公开快照白名单、账本、杯位推算 |
| `pukey_ai/actions.py` | 动作合法性、提交、确认谓词 |
| `pukey_ai/bridge.py` | Named Pipe RPC |
| `pukey_ai/injector.py` | 注入/卸载 DLL |
| `pukey_ai/policy_rules.py` | 提供 `suggested_action` 和卡牌可用性判断 |
| `pukey_ai/native/` | C++ DLL 源码、`bindings.json`、构建脚本 |
| `pukey_ai/tests/` | [离线回归与实机检查](TESTING.md) |

### 3.3 CLI 速查

```powershell
python -m pukey_ai.tool status
python -m pukey_ai.tool observe
python -m pukey_ai.tool observe | python -m json.tool        # 人读
python -m pukey_ai.tool wait-phase select_trick select_glass --timeout 25
python -m pukey_ai.tool act '{"act":"confirm_board"}' --wait-ms 800
python -m pukey_ai.tool act '{"act":"select_glass","slot":0}'
python -m pukey_ai.tool repl
```

`act` 返回：

```json
{"ok": true, "status": "done", "confirm": "applied",
 "before": {}, "after": {}, "diff": {}}
```

- `ok` 只在 `status=done` 且 `confirm=applied` 时为真。下一次操作前仍需核对阶段与输入锁。
- `confirm`：`applied` / `not_applied` / `unknown`。
- `reason`：失败原因，见 §7。

`repl` 常用命令：

```text
{"cmd":"observe"}
{"cmd":"act","action":{"act":"confirm_board"}}
{"cmd":"wait_phase","phases":["select_trick"],"timeout":20}
{"cmd":"status"}
{"cmd":"quit"}
```

也支持简写：`o`、`w`、`glass 0`、`card 1`、`skip_trick`、`confirm_board`、`reroll_board`、`accept_trick`、`change_trick`、`discard 2`、`confirm_discard`、`coin_flip`、`dismiss_modal`、`wait_phase select_trick`。

### 3.4 STATE 字段

| 字段 | 类型 | 说明 |
|---|---|---|
| `phase` | str/null | `play_board` / `select_trick` / `select_glass` / `suggest_rules` / `coin_flip` / `discard` / `other` / `null` |
| `in_game` | bool | 是否在对局中 |
| `input_locked` | bool | 转场/技能动画锁；true 时不要发动作 |
| `menu_locked` | bool | 菜单锁；true 时不要发动作 |
| `me` | `{alcohol,max,coins,level}` | 玩家 |
| `fam` | `{alcohol,max,trick,trick_gauge,trick_gauge_max,trick_name}` | 梵 |
| `turn` | int | 0 基回合 |
| `round` | int | 全局轮次，可能和 HUD 不一致 |
| `hud_counters` | `{level,round,turn}` | `turn` 与顶层回合值相同，界面显示通常加一 |
| `menu` | int[]/null | 洗牌后公开多重集（排序） |
| `glasses` | `[{slot,deg,deg_source,destroyed,blessings}]` | `deg_source`: `check`/`drink`/`deduced`/null |
| `allowed` | int[]/null | 可选的杯位；转场时可能为空 |
| `hand` | `[{idx,id,lv,name,threshold,cost,blocked,face_up,usable}]` | 当前手牌 |
| `card_selected` | int/null | 目标模式下的卡牌 id（双杯可能为 null） |
| `focus` | `{group,target}` | `hand/glasses/bottles/discard/suggest_rules/modal/none` |
| `focus_glass` / `focus_card` | int/null | 焦点 |
| `change` | `{cost,free_used,free_remaining,available}` | 酒单换单 |
| `trick_change` | `{cost,available}` | 梵诡换单 |
| `prompt` | `{options,default,trick,trick_name}` | 梵诡/硬币弹窗 |
| `modal` | `{id,kind,blocking,dismissable,options}` | 阻断弹窗 |
| `discard` | `{active,need,required,selected,eligible,can_confirm,coin_per_card,selection_known}` | 弃牌 |
| `effects` | str[] | 可见持续效果；目标模式含 `skill_target` |
| `board_bottles` | `[{slot,degree,is_special}]` | 酒桌瓶位 |
| `board_bonus` | `{base_points,same_type_multiplier,special_count,coin_bonus}` | 酒桌奖励预估 |
| `hand_limit` | `{base,bonus,total,initial}` | 手牌上限 |
| `drink_events` | `[{event_id,actor,slot,degree,action_id,deal_id}]` | 已结算饮酒事件 |
| **顶层** `context` | `{bridge_epoch,match_id,deal_id,decision_revision,last_event_id,event_gap}` | 对局/快照身份，不在 `state` 内 |
| **顶层** `meta` | `{active_tags,legal_actions,suggested_action,...}` | 诊断/提示，不在 `state` 内 |

注意：

- `glasses[].deg=null` 不代表不能推断：若 `menu` 只有 2 个不同值且已知两杯，第三杯由总和排除。
- `fam.trick_name` 可能为 null；`prompt.trick_name` 通常有值。
- `card_selected` 是卡牌 **id**，不是手牌序号。
- `focus.target` 可能是 `-1`（焦点丢失/多个聚焦）。
- `context.deal_id` 变化 = 新洗牌，清空杯位知识。
- `discard.coin_per_card`：实测弃 1 张得 20 硬币；`coin_per_card` 就是单价。

### 3.5 动作 JSON

| 动作 | 合法 phase | 示例 | 说明 |
|---|---|---|---|
| `confirm_board` | `play_board` | `{"act":"confirm_board"}` | 慢，15s 确认窗 |
| `reroll_board` | `play_board` | `{"act":"reroll_board"}` | 付费需 `allow_spend/max_cost` |
| `play_card` | `select_trick` | `{"act":"play_card","idx":0}` | **不要带 target**；梵诡 19 下需带 `allow_spend/max_cost` |
| `skip_trick` | `select_trick` | `{"act":"skip_trick"}` | 也可用 `skip` |
| `select_glass` | `select_glass` | `{"act":"select_glass","slot":1}` | 目标模式也用它 |
| `accept_trick` | `suggest_rules` | `{"act":"accept_trick"}` | 默认接受 |
| `change_trick` | `suggest_rules` | `{"act":"change_trick","allow_spend":true,"max_cost":300}` | 需会话 `--allow-spend` |
| `discard` | `discard` | `{"act":"discard","idx":2}` | 选中一张 |
| `confirm_discard` | `discard` | `{"act":"confirm_discard"}` | 选够后确认 |
| `coin_flip` | `coin_flip` | `{"act":"coin_flip"}` | 翻币 |
| `dismiss_modal` | 任意（阻断弹窗） | `{"act":"dismiss_modal","modal_id":"...","option":"close"}` | 关闭教程/提示 |
| `wait` | 任意 | `{"act":"wait","ms":500}` | 被动 |

别名：`glass`→`select_glass`，`card`→`play_card`，`change_menu`→`reroll_board`。

### 3.6 单步调试

- `observe` 只返回状态与建议。正常对局请显式提交 `act`。
- REPL 的 `step` 或 JSON 命令 `auto_step` 会尝试执行一次规则建议，仅用于调试。若无建议，返回 `no_action`。

### 3.7 费用与授权

- 会话默认 `allow_spend=false`。任何 `cost>0` 的动作都会得到 `spend_not_allowed`。
- 需要付费时启动加 `--allow-spend`，动作再带：

```json
{"act":"change_trick","allow_spend":true,"max_cost":300}
```

- `max_cost` 必须 ≥ 当前报价，否则 `cost_changed`。
- 免费动作（`change.cost=0`）不需要授权。
- 不要为了绕过预算限制而重复发送付费动作。

---

## 4. 一局完整操作流程（手动）

### 4.1 开局

```powershell
python -m pukey_ai.tool status
python -m pukey_ai.tool observe
```

确认：

- `level = L2`
- `in_game = true`
- `phase` 非 null/other（若在 `other`，等 1–2s 再看）

### 4.2 每回合循环

```text
loop:
  obs = observe()
  st = obs.state
  if st.in_game is False: 对局结束，退出循环
  if st.phase in (None, "other") or st.input_locked: sleep 0.8; continue
  action = decide(st)          # §5
  if action is None: sleep 0.5; continue
  res = act(action)
  if res.status != "done":    sleep 0.8; continue
  if res.confirm != "applied": sleep 0.8; continue   # 先重新观察，不要盲目重发
  wait_for_phase_change_or_settle()
```

### 4.3 `play_board`

1. 读 `menu`、`board_bonus`、`change`、`me`、`fam`。
2. 默认 `confirm_board`。
3. 仅当以下情况考虑 `reroll_board`：
   - `min(menu) > R-1`（不能安全喝）且 `change.available`；
   - 免费换单且 `range < 5` 且 `board_bonus` 很低；
   - 付费换单遵守 §2.11。
4. 执行：

```powershell
python -m pukey_ai.tool act '{"act":"confirm_board"}' --wait-ms 800
python -m pukey_ai.tool wait-phase select_trick select_glass --timeout 25
```

### 4.4 `select_trick`

1. 先过滤 `hand` 中 `face_up=true and usable=true` 的牌。
2. 按 §2.10 的优先级决策；没有值得打的牌就 `skip_trick`。
3. 打牌：

```powershell
python -m pukey_ai.tool act '{"act":"play_card","idx":1}' --wait-ms 600
```

4. 如果进入目标模式（`phase=select_glass`、`effects` 含 `skill_target`、`card_selected` 非空）：

```powershell
python -m pukey_ai.tool act '{"act":"select_glass","slot":0}' --wait-ms 800
```

- 查验（`card_selected=1`）：选未知杯。
- 祝福（`card_selected=4`）：选要放大的杯；优先已知高度杯。
- 双杯（`card_selected` 可能为 null）：按 §2.9 选两杯自己喝。
- 钟/双杯这类无目标模式的牌：`card_selected=null`、`effects=[]`、`allowed` 先为 `[]`，等 1–2s 变 `[0,1,2]` 再选。
- 目标选完后会回到 `select_trick`；继续出牌或 `skip_trick`。
- 核弹装配就在这一步连续打多张祝福，**全部指向同一杯**，直到 `min(99, D×Πm) ≥ 梵剩余`（§2.10）。

5. 结束出牌：

```powershell
python -m pukey_ai.tool act '{"act":"skip_trick"}' --wait-ms 600
python -m pukey_ai.tool wait-phase select_glass --timeout 20
```

### 4.5 `select_glass`（正常选杯）

1. 等 `allowed` 非空（通常 `[0,1,2]`）。
2. 已知安全杯中度数最小的优先：

```powershell
python -m pukey_ai.tool act '{"act":"select_glass","slot":2}' --wait-ms 800
```

3. 若梵诡 17：必须喝**严格大于**梵当前度数的酒，否则上限 −10；在安全杯里选最大的。
4. 全部未知：按 `menu` 总和减去已知，估算未知杯期望，选最小。
5. 没有安全杯：按 §5 保命，不要硬喝。

### 4.6 `suggest_rules`

1. 读 `prompt.trick` / `prompt.trick_name`。
2. 若 id 在 `{7,9,12,13,14,16,17,18,19}` 且 `trick_change.available`：
   - 付费换单需要会话 `--allow-spend` 与动作预算；
   - 否则接受。
3. 默认：

```powershell
python -m pukey_ai.tool act '{"act":"accept_trick"}' --wait-ms 700
```

4. 接受后可能 1–2s 内 `phase` 仍是 `suggest_rules`；等 `play_board` 或 `fam.trick` 更新。

### 4.7 `discard`

1. 读 `discard.required`、`selected`、`eligible`、`can_confirm`。
2. `selection_known=false` 时不要操作，等下一帧。
3. 选择保留价值最低的牌：

```powershell
python -m pukey_ai.tool act '{"act":"discard","idx":4}'
python -m pukey_ai.tool act '{"act":"discard","idx":5}'
python -m pukey_ai.tool act '{"act":"confirm_discard"}'
```

4. 保留优先级（核弹流）：**祝福 > 双杯/查验/吻 > 钟 > 冷静 > 碎杯/重置/兴奋剂/天堂地狱**（与 §5.5 同一套，祝福一张都不弃）。

### 4.8 `coin_flip`

```powershell
python -m pukey_ai.tool act '{"act":"coin_flip"}'
```

### 4.9 阻断弹窗

- `modal.blocking=true` 时，先处理弹窗，否则其他动作会被拒（`modal_blocking`）。
- `modal.kind` 为 `tutorial/tips` 且 `dismissable=true`：`dismiss_modal`。
- `confirm/choice` 弹窗带选项/费用时，先读 `options`；不要盲目点付费项。
- 未知弹窗出现时停止操作，等用户处理。

### 4.10 结束一局

- `in_game` 连续 2 次为 false（或 `phase=post_game`）→ 对局结束。
- 停止发动作；需要继续下一局再重新 `observe`。
- 中途要放弃时停止提交动作即可。

### 4.11 推荐的单局驱动伪代码

```python
# 用 subprocess 调 CLI，或在一个进程里用 GameSession；核心逻辑相同。
while True:
    obs = observe()
    st = obs["state"]
    if not st.get("in_game"):
        break
    if st.get("input_locked") or st.get("phase") in (None, "other"):
        sleep(0.8); continue
    action = decide(st)          # §5
    if action is None:
        sleep(0.5); continue
    res = act(action)
    if res.get("confirm") != "applied":
        sleep(0.8)               # 重新 observe，不盲目重发
```

---

## 5. 决策表（可直接实现）

### 5.1 `play_board`

```text
R = me.max - me.alcohol
手上有多张祝福（准备装配）：优先 max(menu) 大的桌；只要 min(menu) <= R-1 就 confirm_board
否则：
  if min(menu) > R-1 and change.available:
      reroll（免费优先，否则按 §2.11 的付费预算）
  elif 免费换单 and range(menu) < 5 and board_bonus 弱:
      reroll
  else:
      confirm_board
```

### 5.2 `select_trick`

按顺序：

1. **保命**：`min(menu) > R-1` → 碎杯/吻/冷静/兴奋剂/天堂地狱/重置 中第一个可用的（这是唯一该用碎杯的场合）。
2. **买信息**：有未知杯且有可用查验 → 打查验，目标选未知杯；已知两杯时用排除法补第三杯（`menu` 总和）。
3. **升档 / 泡酒**：还没到装配条件时，只喝 `D_lo` 控 `R`，把醉意推到目标档位 `A ≤ M - (D_mid+D_lo) - 1`（§2.10.3）。
4. **装配核弹**：先确认至少一种处决可行（双杯/吻/钟，§2.10.7）；目标杯已知（`nuke_slot`）且祝福还没堆够 `V_need` → 继续打下一张祝福，**全部指向 `nuke_slot`**；每张后 `observe` 确认 `blessings` 增加、`lv` 符合当前档位。
5. **处决**：`min(99, D_hi × Πm) ≥ V_need` 时，按 **双杯 > 吻 > 钟**：
   - `D_mid + D_lo ≤ R-1` → **双杯**（选两小杯自己喝，核弹留下）；
   - 否则 `R ≤ 4` 且有吻 → **吻**（手牌最后一张，再选核弹杯）；
   - 否则 `D_lo ≤ R-1` 且有钟 → **钟**（自己喝 `D_lo`）；
   - 都不成立 → 本 deal 不装配/放弃处决（§2.10.7）。
6. **磨血**：有钟且存在安全杯 → 钟（梵喝 2 杯），把 `F_rem` 压进 ≤99。
7. 否则 `skip_trick`。


### 5.3 `select_glass`

```text
if card_selected == 1:            # 查验
    选未知杯（已知就不需要再查）
elif card_selected == 4:          # 祝福
    选 nuke_slot（同一 deal 内固定那一杯）
elif card_selected == 6:          # 碎杯
    选非目标杯（装配期本来就不该打碎杯）
elif 本回合是吻:                  # 吻已打出
    选 nuke_slot（整笔转给梵）
elif 无目标模式（钟/双杯）:        # card_selected=null, effects=[]
    钟：选最小的非核弹杯（把两杯留给梵）
    双杯：连选两杯最小的（核弹留给她）
    等 allowed 变成 [0,1,2] 再选
else:                             # 正常干杯
    fam.trick == 17 -> 安全杯里选度数最大的
    有已知安全杯    -> 选度数最小的
    全未知          -> 任选（等价），别选 nuke_slot
```

> 同一 deal 内要维护 `nuke_slot`：先查验定位最高的已知杯并记下来，后续所有祝福/吻都指向它。

### 5.4 `suggest_rules`

```text
BAD = {7, 9, 12, 13, 14, 16, 17, 18, 19}
if prompt.trick in BAD and trick_change.available and can_pay:
    change_trick
else:
    accept_trick
```

### 5.5 `discard`

- 保留价值（核弹优先）：**祝福 5**、双杯 4、查验 4、吻 4、钟 2、冷静 1、碎杯 1、重置 1、兴奋剂 1、天堂地狱 1。
- 先弃保留价值最低、重复最多的牌；**祝福一张都不弃**。
- 选够 `required` 后 `confirm_discard`（每弃 1 张得 20 币）。

---

## 6. 已知坑与实测修正

| # | 现象 | 处理 |
|---:|---|---|
| 1 | 游戏更新后 `status` 变 L0 / `ERR_SELFTEST_FAILED` | 按 §8 更新 RVA/指纹并重编注入 |
| 2 | 卡面 Lv.1/需求 2，STATE 曾读成 Lv.3/26 | 已修正：以 `RequiredAlcohol` 匹配 `RankRequiredAlcohol`；若仍异常，以 `usable` 和卡面为准 |
| 3 | 查验/祝福目标模式曾被 `input_locked=true` + `allowed=[]` 拒绝 | 已修正；当前目标模式 `input_locked=false`、`allowed=[0,1,2]` |
| 4 | 双杯目标模式不产生 `skill_target/card_selected`，第一杯选完仍显示 3 只杯 | 正常；按 §2.9 连续选两杯，不要依赖 `allowed` 变化 |
| 5 | `slot 0` 不是画面最左杯 | 槽位顺序与画面相反；用度数决策 |
| 6 | 一次干杯曾出现 3 条 `drink_events` | 已按同角色+同度数 750ms 去重；现在每次每方 1 条 |
| 7 | 双杯/多杯的 `degree` 是本次总摄入，不是单杯 | 不要拿它回填单杯度数 |
| 8 | `round` 18 而 HUD 轮 2 | 以 `hud_counters.round` 为准 |
| 9 | 呕吐之吻 `lv=null, threshold=0` | 门槛是相对上限：`max-4/-3/-2/-1`；`blocked=trick` 时不可用 |
| 10 | `fam.trick_name` 为 null | 用 `prompt.trick_name` 或按 id 查表 |
| 11 | `confirm_board` / `select_glass` 返回 `not_applied/no_ui_change` 但界面已变 | 这两个动作慢（最长 15s）；先重新 `observe` 再判断，不要重发 |
| 12 | 转场 `phase=null/other` 持续 10–25s | 正常；每 0.8–1.5s 观察一次，不要发动作 |
| 13 | 游戏窗口失焦后动画可能停住 | 保持游戏在前台；必要时聚焦窗口再等 |
| 14 | 重编 DLL 报 `Permission denied` | 旧 DLL 仍被游戏加载；先 §8.2 shutdown，再编译 |
| 15 | 付费动作被拒 | 会话加 `--allow-spend`，动作带 `allow_spend:true, max_cost` |
| 16 | `play_card` 带 `target` 被拒 | DLL 不支持；目标用后续 `select_glass` |
| 17 | 同时开两个 REPL/CLI 抢管道 | 管道单实例；顺序调用，不要并发 |
| 18 | 查验/祝福一打完就进"选杯" | 正常：两段式施法选目标，不是工具 bug；选完回 `select_trick` |
| 19 | 钟/双杯打完 `card_selected=null`、`effects=[]`、`allowed=[]` | 无目标模式，等 `allowed=[0,1,2]` 再选杯 |
| 20 | 诡计税下 `play_card` 一直 `cost_changed` | 动作带 `allow_spend:true, max_cost:150`；实测每张 60–100 币 |
| 21 | `change_trick` 报价 100–350 浮动 | `max_cost` 填当前报价；写死 250 会放过 350 的 14 号 |
| 22 | 三倍落地后 `menu` 变成 `[3,15,15]` | 直接用 `menu` 原值算 `R`，不要再乘 3 |
| 23 | 弃牌阶段硬币反而增加 | `discard.coin_per_card` 实测 20 币/张 |

---

## 7. 错误码与处理

| `reason` | 含义 | 处理 |
|---|---|---|
| `input_locked` | 转场/动画锁 | 等 0.5–1.5s 重试观察 |
| `menu_locked` | 菜单锁 | 等 |
| `wrong_phase` / `illegal_phase` | 快照过期/阶段不对 | 重新 `observe`；不要重发 |
| `target_not_selectable` | `slot` 不在 `allowed` 或杯无效 | 检查 `allowed`；等非空 |
| `card_unusable` | `usable=false` | 看 `blocked`（门槛/硬币/封印） |
| `spend_not_allowed` | 未授权付费 | 加 `--allow-spend` + 动作预算 |
| `cost_changed` | 报价高于 `max_cost` | 重新读报价，更新 `max_cost` |
| `insufficient_coins` | 硬币不足 | 放弃付费动作 |
| `modal_blocking` | 有阻断弹窗 | 先 `dismiss_modal` |
| `stale_snapshot` | `decision_revision`/匹配 ID 过期 | 重新 `observe` |
| `not_in_game` | 不在对局 | 等下一局 |
| `no_ui_change` | 已提交但未见变化 | 先观察；慢动作可能已生效 |
| `outcome_unknown` | 结果未知 | 等 2–5s 观察；不要连发 |
| `phase_timeout` | 确认窗内未观察到变化 | 重新观察；必要时放弃该动作 |
| `focus_unknown` | 弃牌/焦点对象读不到 | 等下一帧；不要盲点 |
| `ERR_SELFTEST_FAILED` | DLL 自检失败 | §8 |

---

## 8. 游戏更新后的重建（L0 / 指纹不符）

### 8.1 判断

- `status` 的 `level` 变 `L0`，或 `pe.hooked=false`；
- `selftest` 第一条 `build_fingerprint` 的 `ok=false`；
- `observe` 返回 `ERR_SELFTEST_FAILED`；
- 对比游戏 exe 的 size/mtime 与 §1 的表。

### 8.2 卸载旧 DLL

旧 DLL 被加载时无法覆盖文件。最简单的办法是先退出游戏。需要保留游戏进程时，先核对目标进程 ID，再请求桥接退出。以下命令仅适用于已连接的桥接。

```powershell
Get-Process *PUKEY* | Select-Object Id,ProcessName,MainWindowTitle
$gamePid = [int](Read-Host "请输入已核对的游戏进程 ID")
python -c "from pukey_ai.bridge import BridgeClient; c = BridgeClient.connect($gamePid, timeout=10); print(c.shutdown(timeout=10))"
```

若返回 `cleanup_failed`，停止覆盖文件，退出游戏后再构建。


### 8.3 重新定位

```powershell
@'
from pukey_ai.mem import GameMemory
from pukey_ai import locate
m = GameMemory().attach()
r = locate.locate(m)          # 首次约 2–3 分钟；会重写 offsets.json
print("fingerprint", r["fingerprint"])
print("name_table_rva", hex(r["name_table_rva"]))
print("classes", sorted(r["classes"]))
'@ | python -
```

冷启动约 2–3 分钟。把 `name_table_rva` 写入 `ue58.h` 的 `names_rva`。

### 8.4 找 `objects_rva`

在游戏进程镜像的 `.data` 中扫描 `GUObjectArray`（`chunks,count,capacity,used_chunks,max_chunks`），并用第 0/1 个对象名为 `/Script/CoreUObject`、`Object` 校验：

```python
# 关键校验：
# chunks 是 8 字节对齐的指针数组；item0.object 的 name 为 "/Script/CoreUObject"
# item1.object 的 name 为 "Object"
```

本次结果：`0x891db00`。

### 8.5 找 `pe_rva`

在 exe 的 `.text` 中搜索 `ProcessEvent` 序言：

```text
40 55 56 57 41 54 41 55 41 56 41 57 48 81 EC 00 01 00 00
```

本次命中 `0x14cf1c0`（另一个远处命中是无关函数）。用运行时自检验证：`pe.hooked=true` 且 `vt_index>=0`。

### 8.6 更新并重编

| 文件 | 改什么 |
|---|---|
| `pukey_ai/native/ue58.h` | `names_rva`、`objects_rva`、`pe_rva` |
| `pukey_ai/native/dllmain.cpp` | exe `size` 与 `mtime` |
| `pukey_ai/native/bridge_state.h` | `build_id` |
| `pukey_ai/offsets.json` | 由 `locate` 自动重写 |

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File pukey_ai/native/build.ps1
python -m pukey_ai.tool status
```

首次 `status` 会自动注入并跑自检；期望回到 L2。

---

## 9. 验证清单（AI 收工前）

- [ ] `status`：`level=L2`、`ready` 全 true、`pe.hooked=true`、`bindings_count=11`
- [ ] `observe`：`in_game=true`、`phase` 是已知阶段、`me/fam` 数字合理
- [ ] 至少完成：`confirm_board`、`play_card`、`select_glass`、`skip_trick`、`accept_trick`
- [ ] 每次动作后都重新 `observe`，没有连续重发非幂等动作
- [ ] 对局结束条件：`in_game=false` 连续 2 次，或 `phase=post_game`
- [ ] 涉及代码改动时按 [测试指南](TESTING.md) 运行离线回归。

---

## 附录 A：常用命令模板

```powershell
# 状态
python -m pukey_ai.tool status
python -m pukey_ai.tool observe

# 酒桌
python -m pukey_ai.tool act '{"act":"confirm_board"}' --wait-ms 800
python -m pukey_ai.tool act '{"act":"reroll_board"}'

# 出牌
python -m pukey_ai.tool act '{"act":"play_card","idx":0}' --wait-ms 600
python -m pukey_ai.tool act '{"act":"skip_trick"}' --wait-ms 600

# 目标杯 / 正常选杯
python -m pukey_ai.tool act '{"act":"select_glass","slot":0}' --wait-ms 800

# 梵诡
python -m pukey_ai.tool act '{"act":"accept_trick"}' --wait-ms 700
python -m pukey_ai.tool --allow-spend act '{"act":"change_trick","allow_spend":true,"max_cost":300}'

# 弃牌
python -m pukey_ai.tool act '{"act":"discard","idx":3}'
python -m pukey_ai.tool act '{"act":"confirm_discard"}'

# 等待
python -m pukey_ai.tool wait-phase select_trick select_glass --timeout 25
python -m pukey_ai.tool wait-phase play_board --timeout 30
```

## 附录 B：阶段与动作对照

| phase | 可用动作 |
|---|---|
| `play_board` | `confirm_board`、`reroll_board` |
| `select_trick` | `play_card`、`skip_trick` |
| `select_glass` | `select_glass`（普通或目标） |
| `suggest_rules` | `accept_trick`、`change_trick` |
| `discard` | `discard`、`confirm_discard` |
| `coin_flip` | `coin_flip` |
| 任意（阻断弹窗） | `dismiss_modal` |
| 任意 | `wait` |

## 附录 C：策略速记

- **主目标是一杯 99 的核弹杯，不是慢慢磨血。** 梵的耐久成长远快于你，磨血方案容易翻车。
- 攒：祝福全留、查验 1–2、双杯 1（主处决）、吻 1、钟 1（保底）；只弃垃圾。
- 装：先查验锁定高杯（记住 `slot`），再连点祝福到**同一杯**，倍率连乘（`blessings[]` 累加）。
- 档：醉意 10/22/34/46 → ×2/×3/×4/×5；升档会吃 `R`，按 `A ≤ M-(D_mid+D_lo)-1` 卡住。
- 送：**双杯（无 RNG）> 吻（R≤4，最后打）> 钟（50% 失败，保底）**。
- 磨血只为把梵剩余压到 ≤ 99（梵诡 14 下 ≤ 89）。
- 碎杯/天堂地狱/重置/冷静 在装配期禁用；装配+处决必须同一 `deal_id`。
- 梵不是盲选；单靠祝福她会躲，所以必须用钟/双杯/吻送。
- 水 = −3；自己喝回血，给梵喝资敌。
- Last Call（14）下非 Overkill 超限会把梵拉回上限−6；优先 Change，核弹要留到能一次打到 +10。

## 附录 D：术语

| 术语 | 含义 |
|---|---|
| `R` | `me.max - me.alcohol`，安全余量 |
| 爆 | `alcohol >= max` |
| Overkill | 梵最终 `>= fam.max + 10` |
| Change | 换酒单/换梵诡，消耗硬币 |
| 全信息 | 已知三杯度数（查验两次或排除法） |
| 技能目标模式 | 出牌后等待选杯，`effects` 含 `skill_target` |
| 账本 | Python 侧记录的已揭示杯位，按 `deal_id` 重置 |
