# HL 职能重划分与 itasca-mcp 实时监控制度（PFCI-ARCH-6.0）

**状态**：本地副本 `pfc-headless-local` 的职能与能力草案，原 `pfc-headless` 未改动。
**依据**：`PFC Interaction Skill — 总体架构与科研工作流技术规范 V1.0`（PFCI-ARCH-6.0）。
**日期**：2026-11-28。

---

## 1. 直接回答：HL 是否负责 PFC 运行时的实时监测、显示、异常刹车？

**是——HL 是运行控制与实时监测的唯一主责，但"显示"和"科学归因"不属于 HL。**

按规范逐条对号（PFCI-ARCH-6.0 §2.4 / §3.3 / §4.2）：

| 事项 | 主责 | 依据 |
|---|---|---|
| 实时运行状态采集与运行事件输出 | **HL** | §2.4 核心职责 6 |
| 异常分级 L0–L3 的**机械判定与安全刹车** | **HL** | §3.3 步骤 4：L3 立即安全停止、L2 检查点暂停 |
| 暂停 / 停止 / 恢复 / 重跑 | **HL** | §2.4 核心职责 8；§4.2 运行状态控制 |
| 运行状态的**科学异常归因** | RE | §2.2 / §4.2：RE 负责异常科学分析，HL 提供证据 |
| 异常与结果的**用户显示** | IT | §2.1 / §7：IT 负责运行状态展示与交互 |
| 跨 Skill 调度与用户授权 | IT | §4.1：唯一调度原则 |

**一句话**：HL 负责"看住运行、必要时刹车、把现场证据保存下来"；RE 负责"解释为什么异常"；IT 负责"告诉用户并协调下一步"。三者严格分离，HL 不越界做科学归因，也不绕过 IT 找用户授权。

---

## 2. 为什么需要 itasca-mcp 对接？

规范原则 10 要求"轻量化 Skill + Agent Harness + 现有 PFC 工具链"。`itasca-mcp` 就是这条现有工具链，且它提供了**正是运行监测所需**的能力（已从 GitHub README 与 MCP 工具 schema 核实）：

| itasca-mcp 工具 | 能力 | 对应 HL 需求 |
|---|---|---|
| `itasca_execute_code` | **Live REPL alongside running tasks**：任务运行中不停止即可查询模型状态 | 实时探针（cycle / 不平衡力 / 颗粒数） |
| `itasca_check_task_status` | 轮询任务进度与输出 | 任务生命周期状态 |
| `itasca_interrupt_task` | 优雅中断运行任务 | L3 安全刹车 |
| `itasca_list_tasks` | 任务历史 | 追溯 |

关键点：`itasca_execute_code` 在引擎主线程、任务 cycle 间隙执行，**不改变运行状态**，因此监测本身是无侵入的。

---

## 3. 探针使用的真实 PFC API（已核实，非编造）

通过 `itasca-mcp` 的 Python API 文档工具查询确认（PFC 9.0）：

- `itasca.cycle() -> int`：当前循环步
- `itasca.mech_age() -> float`：累计机械时间
- `itasca.timestep() -> float`：时步
- `itasca.ball.count() -> int`：球数（O(1)）
- `itasca.wall.count() -> int`：墙数
- `itasca.contact.count() -> int`：接触数
- `itasca.ballarray.force_unbal() -> numpy array {ball,3}`：球不平衡力数组（取模最大值作为刹车指标）

探针代码片段在 `scripts/pfc_headless/runtime_monitor.py::PROBE_CODE`，输出单行 JSON（`PFC_RUNTIME_SNAPSHOT ...`）供解析。

---

## 4. 四级异常分级与刹车策略（规范 §3.3 落地）

| 级别 | 触发条件（实现） | HL 动作 | 是否需用户决策 |
|---|---|---|---|
| L0 | 正常（力低于阈值、状态正常） | 记录，继续 | 否 |
| L1 | 球数漂移、任务状态未知 | 记录 + 继续监测 | 否 |
| L2 | 不平衡力超 L2 阈值 / 进程存活但无进展 / cycle 倒退或异常跳变 | 在安全检查点暂停，通知 RE 分析 | 是（经 IT） |
| L3 | 进程死亡但任务活跃 / 不平衡力爆炸超 L3 / 硬性停止条件 | **立即刹车** + 保存证据 + 通知 IT/RE | 是（经 IT，但刹车不等用户） |

L3 严格遵循规范"不等待用户响应"：先刹车保现场，再走 IT 汇报与用户决策。

---

## 5. 实现结构（本地副本）

新增/修改文件：

- `scripts/pfc_headless/runtime_monitor.py`（新增）：探针描述符、分级、刹车描述符、规范 §8.3 `runtime_event`。
- `scripts/headless.py`：run 域新增三个子命令
  - `run probe`：生成 `itasca_execute_code` 实时探针描述符
  - `run monitor`：回灌快照 → L0–L3 分级，可选生成 runtime_event
  - `run brake`：对 L3 verdict 生成 `itasca_interrupt_task` 刹车描述符
- `tests/test_runtime_monitor.py`（新增）：17 项测试。

**架构约束保持**：HL 只生成 MCP 操作描述符（`status: AGENT_ACTION_REQUIRED`），由 Host/IT 执行，不与 RE/CV/SV 互相委托，不直接向用户要授权。

### 命令示例

```powershell
# 1) 生成实时探针描述符（交给 Host 执行 itasca_execute_code）
python headless.py run probe --project <proj> --run-id <run> --json-out probe.json

# 2) 将探针结果（JSON 快照）分级
python headless.py run monitor --project <proj> --run-id <run> `
  --snapshot snapshot.json --emit-event --research-task-id <task> --json-out verdict.json

# 3) 仅当 L3 时生成刹车描述符
python headless.py run brake --project <proj> --run-id <run> `
  --verdict verdict.json --json-out brake.json
```

---

## 6. 验证记录

- 新模块测试：17 项通过。
- 副本全量测试：**80 tests OK**（原 63 + 新 17）。
- 端到端（真实 Project 对象 + 隔离项目）：L3 快照 `max_unbalanced_force=2.4e6`
  → `run monitor` 得 `level=L3, brake=True, reasons=[FORCE_EXPLOSION]`，并生成 `severity=L3` 的 `runtime_event`
  → `run brake` 得 `itasca_interrupt_task(task_id=task_demo_001)` + 证据保存前置条件 + IT/RE 通知后置动作。
- API 真实性：全部探针 API 经 itasca-mcp 文档工具查询确认。

---

## 7. 边界与未做事项（诚实声明）

- 本原型**不直接调用 MCP**：遵循既有"skill 生成描述符、host 执行"架构；agent/IT 负责把描述符实际执行并把结果回灌。
- 未接入真实 PFC Console 做 L3 真机刹车演练（需授权引擎与运行中的高不平衡力工况）；本验证用真实 Project 对象 + 构造快照完成协议级闭环。
- 阈值默认值为保守起点（L2=1.0、L3=1e6、cycle 跳变=1e7），实际项目应通过 `--thresholds` 按模型尺度标定。
- RE 侧消费 `runtime_event` 并出具科学归因、IT 侧用户展示，属于 RE/IT 的后续工作，本副本只定义协议与 HL 侧产出。
