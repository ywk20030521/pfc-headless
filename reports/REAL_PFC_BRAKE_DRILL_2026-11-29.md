# 真机 PFC 刹车演练报告（2026-11-29）

**性质**：真实 PFC3D Console + 真实 itasca-mcp-bridge + HL 监测闭环，非协议级模拟。
**实例**：隔离 workdir `_hl_brake_drill`，端口 9101，PFC3D 9.0.0 Console（PID 25032）。
**结论**：HL 的 `probe → monitor(L3) → brake(interrupt_task)` 在真实引擎上完整跑通并成功刹车。

---

## 1. 环境启动

- 用 engine Python（`D:\Itasca\PFC900\exe64\python310\python.exe`，自带 psutil 5.9.6）通过 `ConsoleRuntime.start()` 启动。
- 官方参数：`pfc3d9_console.exe --run ...\.pfc-console\bridge_bootstrap.py`。
- bridge 健康检查：`runtime_mode=console`，v0.6.17。
- 所有 API 经 itasca-mcp 文档工具核实，无编造。

## 2. 工况构造（高不平衡力 → 数值发散）

1. 基线：`ball generate` 50 球 + 稀疏 → `max_unbalanced_force=0`（L0）。
2. 高力工况：`ball.create` 30 个半径 2.0、中心间距 0.3 的重叠球，`ball attribute density 2500`，`model large-strain on`，`contact model linear`，`contact property kn/ks 1e8`。
3. 探针实测：`contact_count=435`，`max_unbalanced_force=7.6e9`（远超 L3 阈值 1e6）。
4. 后台长任务 `drill_l3`（`cycle 100` × 100000）持续运行。

## 3. 真机演练发现的监测漏洞（并已修复）

任务跑到 cycle 222903 时数值发散：
- `mechanical_time=2.7e154`（溢出）
- `timestep=1.0`（饱和）
- 球飞散出 domain → `contact_count=0`、`max_unbalanced_force=0`

**原 `classify()` 只看不平衡力，会误判为正常（L0）**。这是真机才暴露的漏洞。
修复：新增 `NUMERICAL_DIVERGENCE`（L3，mechanical_time > 1e12）与 `TIMESTEP_SATURATED`（L2，timestep ≥ 1.0）规则，并加 1 项测试。副本全量测试：**81 tests OK**。

## 4. 完整闭环（真实数据）

| 步骤 | 命令 | 真实结果 |
|---|---|---|
| 1 | `run probe` | 生成 `itasca_execute_code` 描述符，通过 bridge 在真实引擎执行 |
| 2 | 探针输出 | `PFC_RUNTIME_SNAPSHOT {cycle:27904, mechanical_time:2.7e154, timestep:1.0, ...}` |
| 3 | `run monitor` | **level=L3, brake=true**, reasons=`[NUMERICAL_DIVERGENCE, TIMESTEP_SATURATED]` |
| 4 | runtime_event | `severity=L3`, `requires_user_decision=true` |
| 5 | `run brake` | 生成 `itasca_interrupt_task(task_id=drill_l3)` + 证据保存前置条件 |
| 6 | **真实执行** | `interrupt_task(drill_l3)` → `interrupt_requested: true`; `program stop` 已发 |
| 7 | 确认 | 任务状态 `interrupted`（"Script interrupted by user: long_cycle.py"），cycle 冻结在 222903 不再增长 |

## 5. 边界声明

- 当前后台任务由 bridge 的 `execute_task` 提交，刹车用 bridge 原生 `interrupt_task`，与 HL 生成的描述符 tool/task_id 完全一致。
- HL 仍遵守"生成描述符、Host 执行"边界；本次 Host 由演练脚本承担。
- RE 科学归因 / IT 用户显示未在本次演练覆盖（属 RE/IT 侧工作）。
- 演练结束后已停止隔离 Console 实例，未触碰任何其它实例。
