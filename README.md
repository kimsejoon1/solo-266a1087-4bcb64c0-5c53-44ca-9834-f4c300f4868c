# Kubernetes 转码 Pod 抢占演练台

用 Flask 模拟一次 Kubernetes 上的紧急抢占：值班员填写**紧急 Pod 所需的 CPU 核数、大页数和重转时长上限**，
从模拟工作节点勾选**拟停的低优先级 Pod**。引擎只允许停同一 NUMA 分区内的低优先级 Pod，校验重转时长之和
不超过上限、停机后分区余量足够。所有停机收到成功回执后才会启动紧急 Pod；任一停机失败即取消启动，已发出的
停机仍按回执继续更新 Pod 状态与分区余量。

## 启动（Docker Compose）

```bash
docker compose up --build
# 打开 http://localhost:5000
```

状态保存在进程内存中，因此容器固定为 **1 个 gunicorn worker**（多 worker 会出现状态不一致）。重启容器即重新播种模拟节点。

## 本地运行

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
gunicorn --bind 127.0.0.1:5000 --workers 1 wsgi:application
# 或：python3 -m preempt.app
```

## 使用步骤

1. **紧急 Pod 需求**：选择 NUMA 分区，填写所需核数、大页数、重转时长上限。
2. **模拟工作节点**：只有「同分区 + 低优先级 + 运行中」的 Pod 可勾选；非低优先级、跨分区、已停机
   Pod 的勾选框被禁用并标注原因。每行可调「模拟停机耗时（秒）」与「成败（成功/失败）」，
   修改即时保存，仅在演练开始前生效；进行中的演练使用开始时的快照。
3. 勾选后页面实时调用 `POST /api/drills/plan` 预校验，通过则显示预计重转合计、停机后分区余量。
4. **开始抢占演练** 后，所选停机的信号同时发出（并行驱逐），各 Pod 按自己的模拟耗时到点回执：
   - 成功回执：Pod → 已停机，核/大页归还分区；
   - 失败回执：Pod → 停机失败，资源不归还，**立即取消紧急 Pod 启动**；
   - 其余已发出的停机**不会撤销**，回执到点仍会更新状态和余量。
5. 全部回执到齐：无失败则紧急 Pod 启动并占用分区资源；有失败则保持「已取消启动」。
   页面显示停机进度、每个 Pod 结果、演练用时（最后一次回执时刻 − 开始时刻）、分区当前余量，
   并保留每次演练记录。重转时长之和是“同时发令、各按自己耗时收敛”的总预算，也是预计总用时。

同一时刻只允许一个演练进行，回执全部到齐后才能发起下一次。

## 页面/接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 演练台页面 |
| GET | `/api/state` | 完整状态（分区、Pod、演练），每次请求都会推进到期的回执 |
| POST | `/api/drills/plan` | 预校验，不产生副作用 |
| POST | `/api/drills` | 开始演练（JSON 或表单） |
| POST | `/api/pods/<uid>/settings` | 设置模拟停机耗时 / 成败 |
| POST | `/api/reset` | 恢复模拟节点初始状态 |
| GET | `/healthz` | 容器健康检查 |

## 测试

```bash
python3 -m pytest -q
```

`tests/` 用可注入的虚拟时钟覆盖：跨分区/高优先级/非运行 Pod 拒绝、时长之和超限、余量不足、
重复勾选、全部成功启动紧急 Pod、失败取消启动且后续回执仍收敛、失败 Pod 资源不归还、
单演练互斥、HTTP 接口与真实时钟路径等。

## 目录

```
preempt/model.py    领域对象（Pod / 分区 / 停机请求 / 演练）
preempt/engine.py   校验、事件推进、回执处理、紧急 Pod 启动
preempt/app.py      Flask 路由与种子节点
preempt/templates/  页面模板
preempt/static/     样式与前端轮询逻辑
tests/              pytest 用例
```
