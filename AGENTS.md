# CommerceMind V2.6.1 工程协作约定

- 基线与任务：`docs/CommerceMind-Design-v2.6.1.md`、`docs/CommerceMind-Harness-v2.6.1.md`、`docs/CommerceMind-Tasks-v2.6.1.json`。以 V2.6.1 为最新验收基线。
- 开工前读取 Harness 第 01–05 节、`.harness/progress.md` 最近交接及目标任务验收。
- 保留 `infra/`、`infra/.env`、已有容器与数据卷；`cm_mvp` 如存在只是独立历史演示，不共享账号和卷。
- 采用单 Agent 架构，不引入设计未要求的 Supervisor、通用任务调度器或额外抽象层。
- 默认 `MODEL_MODE=fixture`、`ALLOW_PAID_LLM=0`。未经明确任务授权不得发起付费模型调用；API Key 等敏感值不得写入文档、日志、状态或聊天输出。
- Python 3.12，使用用户新建的 conda 环境 `D:\conda3\envs\commercemind\python.exe`（实测 3.12.4）。`graphrag` 环境是 Python 3.11.18，不作为后端基线环境。Embedding 模型目录：`embedding/bge-m3`；Reranker 模型目录：`reranker/bge-reranker-large`。
- 每轮以真实执行结果为准，更新 `.harness/state.json`、`.harness/progress.md`、`.harness/runs/<run_id>/`，严格区分真实测试、模拟测试、未执行与不适用。
- 禁止占位实现、禁止通过修改状态代替验收；禁止 `docker compose down -v`、删除数据卷、重置数据库或输出密钥。
- 预检：`D:\conda3\envs\commercemind\python.exe scripts\doctor.py --target core`
- 验收：`D:\conda3\envs\commercemind\python.exe scripts\verify.py --task <任务编号>`
- 前端：`frontend/` 为 pnpm 工作区（Node 22.22.2、pnpm 12.30.1）；安装 `corepack pnpm install`，类型检查/测试/构建 `corepack pnpm typecheck|test|build`；M0-04 验收由 `verify.py --task M0-04` 统一执行。
