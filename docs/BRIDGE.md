# PUKEY 进程内 DLL 桥接架构与接口契约

> RPC 信封使用 `v=1`，公开快照使用 `snapshot_schema=2`。对应实现见 [管道服务](../native/pipe_server.cpp) 和 [Python 客户端](../bridge.py)。
> 默认后端使用进程内 DLL 与 Python 单步控制层，另保留 `--backend external`。构建参数见 `native/build.ps1`。

---

## 1. 目标构建与底层布局

目标可执行文件：`PUKEY_GODDESS_SHOT_TRICK-Win64-Shipping.exe`
当前源码匹配的构建指纹见 [dllmain.cpp](../native/dllmain.cpp)，版本标识见 [bridge_state.h](../native/bridge_state.h)。更新时按 [实战手册](AI_PLAYBOOK.md) §8 复核。下表中的地址常量取自 [ue58.h](../native/ue58.h)。

| 结构 / 符号 | 实机核验偏移 / RVA | 校验不变式 |
|---|---|---|
| `FNamePool.Blocks[]` | RVA 见 `names_rva` | 块 128KB、64KB 对齐；条目头 `u16`：`len = h >> 6`, `wide = h & 1`；`id = (block<<16)\|(off>>1)`；必须解析出 `CurrentCoins`/`MainGameSubsystem`/`BlueprintGeneratedClass` |
| `GUObjectArray.ObjObjects` | RVA 见 `objects_rva` | `struct FChunkedFixedUObjectArray { FUObjectItem** Objects(+0x00); int32 NumElements(+0x08); int32 MaxElements(+0x0C); int32 NumChunks(+0x10); int32 MaxChunks(+0x14); }`；`NumElements <= MaxElements`, `NumChunks <= MaxChunks`, `Objects[0]` 第 0 项为 `/Script/CoreUObject`，第 1 项为 `Object` |
| `FUObjectItem` | stride `0x18` (24B) | `+0x00 ClusterRootIndex(i32)`, `+0x04 Flags(i32)`, `+0x08 Object(UObject*)`, `+0x10 SerialNumber(i32)`；`NumElementsPerChunk = 65536` |
| `UObject` | size `0x28` | `+0x00 vtable`, `+0x08 ObjectFlags(u32)`, `+0x0C InternalIndex(i32)`, `+0x10 ClassPrivate(UClass*)`, `+0x18 NamePrivate(FName: u32 index + u32 number)`, `+0x20 OuterPrivate(UObject*)` |
| `UField` | size `0x30` | `+0x28 Next(UField*)` |
| `UStruct` | — | `+0x40 SuperStruct(UStruct*)`, `+0x48 Children(UField*)`, `+0x50 ChildProperties(FField*)`, `+0x58 PropertiesSize(i32)` |
| `UFunction` | size `0xE0` | `+0xB0 FunctionFlags(u32)`, `+0xB4 NumParms(u8)`, `+0xB6 ParmsSize(u16)`, `+0xB8 ReturnValueOffset(u16)`, `+0xD8 Func(void*)` |
| `FField` / `FProperty` | — | `+0x00 vtable`, `+0x08 ClassPrivate(FFieldClass*, +0x00 FName)`, `+0x10 Owner(FFieldVariant, UClass*\|1)`, `+0x18 Next(FField*)`, `+0x20 NamePrivate(FName)`, `+0x28 FlagsPrivate(u32)`, `+0x30 ArrayDim(i32)`, `+0x34 ElementSize(i32)`, `+0x38 PropertyFlags(u64)`, `+0x44 Offset_Internal(i32)` |
| `FBoolProperty` | — | `+0x70 FieldSize(u8)`, `+0x71 ByteOffset(u8)`, `+0x72 ByteMask(u8)`, `+0x73 FieldMask(u8)`；读 bool 必须用 `(*(u8*)(obj + Offset_Internal + ByteOffset) & FieldMask) != 0` |
| `UObject::ProcessEvent` | `vtable[0x4A]`（索引 74），RVA 见 `pe_rva` | 核对 `status.pe.hooked` 与 `status.pe.vt_index`。 |

**安全原则**：
- DLL 启动时必须跑完整自检（`FNamePool`、`GUObjectArray`、`UStruct`/`UFunction`/`FField`/`FBoolProperty`、`ProcessEvent`），所有项都通过才上报 `level="L2"`，否则 `execute`/`invoke` 一律返回 `ERR_SELFTEST_FAILED`。
- 所有内存解引用通过 `safe_read`（`ReadProcessMemory(GetCurrentProcess(), ...)` 或 SEH 保护）避免坏指针崩溃。
- 游戏状态读取和动作执行经游戏线程调度。线程停滞时，先检查 `status` 和动作状态，不要直接重发。
- `shutdown` 成功表示开始退出。清理失败时桥接保留查询和重试入口，详见 [生命周期实现](../native/dllmain.cpp)。

---

## 2. Named Pipe JSON-Lines RPC 协议

- **管道名**：`\\.\pipe\pukey_bridge_<pid>`
- **编码与帧格式**：UTF-8 无 BOM，每条消息一行 JSON，以 `\n` 结尾，单帧上限 `4 MiB`（`4194304` 字节）。
- **连接模型**：管道按连接处理请求。空闲读超时为 15 秒，断开时释放会话。REPL 等待输入前主动释放连接，下一条请求重新握手。
- **通用信封**：
```jsonl
{"v": 1, "id": "req-1", "method": "snapshot", "params": {"after_event_id": null}}
{"v":1,"id":"req-1","ok":true,"t_us":123456789,"result":{"context":{},"state":{},"meta":{}}}
{"v":1,"id":"req-1","ok":false,"t_us":123456789,"error":{"code":"ERR_PROTO","msg":"Invalid event cursor","detail":{}}}
```

### 2.1 RPC 方法定义

| `method` | `params` | `result` 要点 | 权限模式 |
|---|---|---|---|
| `hello` | `mode` 为 `play`（默认）或 `dev`，`allow_spend` 默认为 `false` | 返回进程、构建、桥接实例、快照版本、模式、级别、能力、自检及生命周期 | play / dev |
| `ping` | `{}` | `{"pong": true, "gt_alive": bool, "pe_calls": int, "pe_rate_hz": int}` | play / dev |
| `status` | `{}` | `{"level": str, "mode": str, "bridge_epoch": str, "selftest": [...], "guobjectarray": {"rva": hex, "num": int}, "pe": {"vt_index": int, "rva": hex, "hooked": bool}, "ready": {...}, "bindings_count": int}` | play / dev |
| `snapshot` | `{"after_event_id": int\|null}` | `{"context": {...}, "state": {...}, "meta": {...}}`（详见 §2.2） | play / dev |
| `execute` | `{"action_id": str, "action": str, "args": {...}, "allow_spend": bool, "max_cost": int\|null, "expect_match_id": str\|null, "expect_revision": int\|null}` | `{"action_id": str, "status": "done"\|"rejected"\|"unknown_action", "confirm": "applied"\|"not_applied"\|"unknown", "reason": str\|null, "spent": int, "detail": {...}}` | play / dev |
| `action_status` | `{"action_id": str}` | 同 `execute` 返回结构（按 `(bridge_epoch, action_id)` 查询已记录结果，找不到返 `ERR_NOT_FOUND`） | play / dev |
| `inspect` | `{"what": "widgets"\|"objects"\|"class"\|"read"\|"bindings", ...}` | `play` 仅允许 `widgets` 和 `bindings`；`dev` 开放全部（仍过滤公平黑名单或显式标出） | widgets/bindings: all; rest: dev |
| `trace_start` | `{"class_filters": [...], "func_filters": [...], "exclude": [...], "exec_hooks": [...]}` | `{"resolved_functions": int, "exec_hooks": int}` | dev |
| `trace_stop` | `{}` | `{"recorded": int, "dropped": int}` | dev |
| `trace_poll` | `{"since": int, "max": int}` | `{"events": [...], "next": int, "dropped": int}` | dev |
| `invoke` | `{"obj": {"ptr": hex}\|{"class": str, "pick": "first_live"}, "func": str, "params": {...}, "allow_side_effects": bool}` | `{"ret": ..., "out": {...}}` | dev |
| `load_bindings` | `{"path": str}` 或 `{"bindings": {...}}` | `{"loaded": int}` | play / dev |
| `shutdown` | `{}` | 成功时 `lifecycle=shutting_down`，恢复失败时检查 `cleanup_failed` | play / dev |

### 2.2 `snapshot` 返回结构（v2 公开白名单契约）

以下为字段示例。顶层 `turn` 与 `hud_counters.turn` 都来自 `CurrentTurn`，实测从 0 开始。关卡内轮次优先看 `hud_counters.round`。

```json
{
  "context": {
    "bridge_epoch": "35392-1",
    "match_id": "m-1",
    "deal_id": "d-3",
    "decision_revision": 42,
    "last_event_id": 12,
    "event_gap": false,
    "capabilities": ["snapshot_v2", "discard", "modal", "drink_events", "semantic_actions"]
  },
  "state": {
    "phase": "play_board",
    "in_game": true,
    "input_locked": false,
    "menu_locked": false,
    "me": {"alcohol": 0, "max": 10, "coins": 348, "level": 4},
    "fam": {"alcohol": 0, "max": 12, "trick": 11, "trick_name": "...", "trick_gauge": 2, "trick_gauge_max": 5},
    "turn": 0,
    "round": 18,
    "hud_counters": {"level": 4, "round": 2, "turn": 0},
    "menu": [1, 5, 5],
    "board_bottles": [{"slot": 0, "degree": 1, "name": "...", "is_special": false}],
    "board_bonus": {"base_points": 11, "same_type_multiplier": 1.5, "special_count": 1, "coin_bonus": 31},
    "glasses": [{"slot": 0, "deg": null, "deg_source": null, "destroyed": false, "blessings": 0}],
    "allowed": null,
    "hand": [],
    "hand_limit": {"base": 5, "bonus": 2, "total": 7, "initial": 1},
    "card_selected": null,
    "focus_glass": null,
    "focus_card": null,
    "focus": {"group": "play_board_buttons", "target": "confirm"},
    "change": {"cost": 0, "free_used": 0, "free_remaining": 1, "available": true},
    "trick_change": {"cost": 200, "available": true},
    "prompt": null,
    "modal": null,
    "discard": null,
    "effects": [],
    "drink_events": []
  },
  "meta": {
    "active_tags": [],
    "camera_mode": null,
    "active_widgets": []
  }
}
```

**信息公平红线（DLL 与 Python 双重强制）**：
- 杯子度数来自公开揭示、可归属到具体杯位的饮酒事件或账本的排除推断。无法确认杯位时保持 `null`。
- `board_bottles` 仅在 `play_board` 公开选酒阶段输出；离开 `play_board` 后恒为 `null`。
- 严禁暴露：`DrinkDeck`、`CandidateGlasses`、`PendingNextFamSkill*`、`bWonCoinFlip`（结算前）、`FixResult.*`、`BCS_BartenderSelectGlassAlgorithmDataAsset`、`bIsKnownToPlayer`、原始对象内存地址（`play` 模式）。

### 2.3 统一语义动作与错误码

**Python 工具接受的动作**（兼容别名由客户端归一化）
- `confirm_board`（酒桌确认「就是它了」）
- `reroll_board` / `change_menu`（酒桌「更改」，受费用门保护）
- `play_card` / `card` 只提交手牌下标 `idx`。需要目标时，随后单独提交 `select_glass`。
- `skip_trick`（跳过出牌）
- `select_glass` / `glass`（`{"slot": int}`，含技能目标杯）
- `accept_trick`（接受梵诡，零费用）
- `change_trick`（更改梵诡，受费用门保护）
- `discard`（`{"idx": int}` 或 `{"idxs": [int]}`）
- `confirm_discard`（提交弃牌）
- `dismiss_modal`（`{"modal_id"?: str, "option"?: str}`）
- `coin_flip`（硬币翻转确认）
- `skip`（按当前 phase 归一化：`play_board -> confirm_board`，`select_trick -> skip_trick`，`suggest_rules -> accept_trick`）
- `choose`（兼容入口，映射到明确选项 ID，禁止用 `default` 绕过费用门）
- `wait` 在 Python 端等待，不向游戏提交动作。原生 RPC 仍识别历史名称 `handback`，Python 工具已拒绝该动作。

### 2.4 提交与确认

同一次提交使用唯一的 `action_id`，按原 ID 查询 `action_status`。若结果为 `pending`，继续查询，避免用新 ID 重放。业务生效后还要检查 `detail.next_ready`。桥接实例或对局发生变化时重新观察。


**费用门硬规则（默认零扣费）**：
- 任何 `cost > 0` 的动作必须同时满足：调用方/会话开启 `allow_spend=True`、请求显式带 `allow_spend=True` 且 `max_cost >= cost`、余额 `coins >= cost`、按钮 `available == True`。
- 费用为 `null`（未知）时一律拒绝，原因码 `cost_unknown`。

**统一原因码 / 错误码**：
`modal_blocking`, `focus_unknown`, `stale_snapshot`, `target_not_selectable`, `cost_unknown`, `spend_not_allowed`, `insufficient_coins`, `cost_changed`, `button_disabled`, `wrong_phase`, `input_locked`, `card_unusable`, `no_ui_change`, `phase_timeout`, `bridge_disconnected`, `outcome_unknown`, `selftest_failed`, `unbound_action`, `unsupported_action`, `gamethread_stalled`, `forbidden_field`, `side_effect_not_allowed`, `not_found`, `proto_error`。
