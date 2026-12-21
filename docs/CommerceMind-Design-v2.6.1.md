# CommerceMind V2.6.1 ｜ 单 Agent 电商导购与客服

2026-12-21 · 设计与实施基线 · 适用 Windows / WSL2 单机开发

**本次修订**　沿用 V2.6 的单图、工具与独立确认接口。没有新增服务或任务编号。只读差异可按下表定位。基础设施配置以附录 A 的现场回执为准，本次未在用户主机运行。

| 要解决的问题 | 落点 | 验证 |
|---|---|---|
| 换品类误继承、切店后迟到输出 | 3.2、8 | A16、A25 |
| 断点先于消息落盘、连接中断、跨标签页指代 | 3.3、6.1 | A18、A20、A21 |
| 售后重放与首次执行顺序 | 4.1 | A17、F14b |
| 索引未同步时误填缓存、旧 Worker 回写 | 5.2、5.3 | A19、A23 |
| 模型超时计费、租约回收 | 7.1 | A22、A24 |
| 分阶段验收 | 附录 B 和配套手册第 05、07、08 节 | 25 项业务用例，26 类故障 |

**先跑通一个买家的完整体验。** 买家说“六千以内，写 Python”，接着问“昨天的订单到哪了”，回来说“电脑内存至少 32GB”。系统应保留预算和用途，只改变内存条件。买家第二天回来仍能看到原来的卡片，但新推荐必须使用当前价格。售后按钮连点两次也只能创建一份申请。

## 1　取舍与交付边界

首版采用一个 LangGraph 对话图、一组有明确权限的工具和普通 Python 业务服务。明确查询直接调用服务，只有下一步取决于工具结果时才进入有限的 ReAct 循环。前后端分离，API 采用模块化单体，推理、任务处理与遥测写入可以单独运行。

| 主题 | V2.6.1 决定 | 什么时候再扩展 |
|---|---|---|
| 编排 | 取消默认 Supervisor、四个独立 Agent 和通用规划器 | 同一评测集证实工具分组后仍频繁选错，再拆相关子图 |
| 记忆 | 一会话一线程，保存一个当前导购需求，保留最近订单引用 | 用户频繁交替管理多个购物目标，再评估独立任务线程 |
| 补充 | 正常结束本轮，下一轮合并字段 | 长时间人工审批确需恢复代码位置时再引入独立操作线程 |
| 确认 | 业务提案卡与独立决定接口 | 首版不用 interrupt，也不提供通用 resume API |
| 检索 | 默认 ES + Milvus，Neo4j 按兼容性问题调用 | 精排在质量和延迟对照通过后开启 |
| 缓存 | 商品静态字段、候选、公开精确 FAQ、短时向量复用 | 全局向量缓存、语义回答缓存、通用节点缓存暂缓 |
| 运维 | 复用现有 Compose，按需启动服务组 | 真实资源瓶颈出现后再考虑跨机部署 |

**交付顺序**　最小演示先做双店登录、规则导购、补充条件、重启恢复和价格核验。P0 加入模型、检索、知识问答、前端三入口和可观测性。P1 增加本人订单、模拟物流、售后与客服接管，完成上面的跨业务场景。P2 可选长期偏好。真实支付、自动退款、多任务并行生成和生产高可用不在本版范围内。

**开发里程碑**　Demo A 验证双店、规则图和断线恢复；Demo B 验证一次真实模型导购与双路检索；Demo C 验证商品同步、缓存、知识发布与真实追踪。P0 再验三端、配额和质量，P1 完成交易与恢复演练。各里程碑只引用已有任务。未授权付费调用时继续用固定模型开发，真实模型演示保持未验收。

**证据边界**　MVP 0.1 的三节点规则图、Cookie 会话和演示数据库独立保留。已知旧代码会丢失上轮预算、把 512GB 当金额、在图执行期间持有会话行锁，并读取整店在库商品。新工程用这些反例做回归。本版描述目标，实际基础设施证据见附录 A。

## 2　请求执行图

```mermaid
flowchart TD
  U[Vue 3] --> A[FastAPI 身份与归属校验]
  A -->|聊天| R[去重并领取会话执行权]
  A -->|确认卡点击| C[动作服务]
  R --> G[LangGraph 读取状态]
  G --> D{能否确定处理路径}
  D -->|明确请求| S[只读业务服务]
  D -->|缺信息| Q[生成一个问题]
  D -->|需要模型| M[模型选择工具或回答]
  M -->|受限调用| T[参数与权限校验]
  T --> B[服务查询或准备提案]
  B -->|仍需判断且预算充足| M
  B -->|可以结束| V[校验与渲染]
  M -->|直接回答| V
  S --> V
  Q --> V
  V --> P[保存断点和本轮快照]
  P --> E[发送已验证结果]
  C --> X[业务事务与幂等回执]
```

**正常请求**　入口先验证当前会话成员、额度、输入尺寸和消息号。图内先按明确的 UI 事件或高确定性规则识别请求。歧义输入可由一次模型调用同时提出字段变化和工具选择。未识别的输入不猜测订单或执行动作。模型不能直接指定身份、数据库语句、任意网络地址或执行最终写入。

**入口只分流一次。** 有明确对象的卡片或订单号走确定性服务。公开政策先查有效的精确 FAQ，再按需检索生成。复杂请求才进入模型工具循环。直接服务如需写入聊天记录，也走本轮去重与快照协议。模型始终看不到决定接口。

**短事务**　T1 领取会话执行权并写输入和 run，提交后释放连接。图执行期间按需开独立查询事务。模型、外部检索和用户等待均不占用业务连接。T2 按执行版本提交最终消息、商品顺序及运行结果，释放执行权。每次工具调用和敏感内容发出前复核授权与会话版本。

| 技术层 | 落地选择 |
|---|---|
| 客户端 | Vue 3 + TypeScript + Vite + Pinia + Vue Router。Element Plus 管理表单，Axios 普通 API，Fetch 读取 POST SSE |
| 服务端 | Python 3.12、FastAPI、Uvicorn、Pydantic、SQLAlchemy AsyncSession、asyncpg、Alembic |
| 图与模型 | LangGraph StateGraph、受限工具节点、AsyncPostgresSaver、psycopg 3 异步池、一个模型适配入口 |
| 数据与事件 | PostgreSQL 16、Redis、MinIO、Kafka KRaft、Celery Worker 与单实例 Beat |
| 检索 | BGE-M3、Milvus、ES BM25、Neo4j、RRF，BGE-Reranker 默认关闭 |
| 可观测 | OpenTelemetry、Langfuse、PostgreSQL Span、Alloy、Loki、Prometheus、Grafana |

## 3　一段对话怎么延续

### 3.1 谁保存什么

| 权威位置 | 保存内容 | 约束 |
|---|---|---|
| iam 与 agent.conversations | tenant_id、user_id、conversation_id、内部 thread_id、会话版本、active_run_id、执行版本与租约 | thread 唯一且不可由客户端指定。业务用户与租户均须匹配 |
| cm_checkpoint | 当前导购条件、最近订单引用、待答字段、展示批次引用、状态版本、最后完成的 run 标记 | 同一会话复用线程。只有通过授权的图封装可访问，不将业务库 RLS 推断为 Saver 的权限保护 |
| agent.messages | 消息序号、已提交的卡片顺序、当时价格、来源和批次 | 每会话 seq 唯一，按前端引用批次解析，提交不证明已送达，当前价格另查 |
| agent.runs | client_message_id、请求摘要、执行版本、状态、trace_id、完成快照 | 会话与消息号唯一。相同请求重放返回已有结果，改内容返回 409 |
| agent.actions、售后申请表 | 提案、订单项、摘要、版本、过期时间、决定及最终结果 | 每会话最多一个待确认提案，申请的 tenant_id + action_id 唯一 |
| 模型用量账本 | 每次 attempt 的预留、已结算、待核实用量 | 业务费用以账本为准。Redis 和追踪仅辅助诊断 |

Graph State 只保存短摘要、最小引用和本轮必要内容。业务消息保留用户可见历史。模型上下文按需构建，不把数据库整行、完整订单或密钥写入断点。Graph State 中的提案引用只用于定位，卡片状态始终从动作表读取。取消 V2.5 的 agent.tasks 和 resume_receipts 新建要求。已存在旧表时先保留，迁移见第 10 节。

### 3.2 补充和切换

1. 先识别对象。当前 shopping_context 包含服务端生成的 goal_id、version、category、用途、硬约束和待答字段。修改同一目标只递增 version。询问订单或政策不替换导购目标。明确换品类则新建 goal_id，清除旧硬条件、待答字段、偏好与当前指代，仅复制用户明确要求沿用的字段。
2. 使用一个 Pydantic 补丁模型。set 替换单值，add/remove 修改集合，clear 清除某字段，unlimited 表示明确不限。未提及字段保持原值。相同字段的冲突操作先澄清。金额按元解析、用分存储，区分 GB、TB、型号、人民币与日期。禁止把裸数字自动套用到不相关的字段。
3. 普通缺参只保存待答字段并返回 question 和 done。用户表示预算不限就继续。连续两次无法推进时展示筛选器或人工入口。每次新消息走正常图输入，避免自动恢复旧确认。
4. “第二款”只按第 6.1 节确定的批次和原顺序解析。原商品下架则说明变化。商品类别、预算、库存等硬条件必须满足，重量等偏好只影响排序。
5. 已切换购物目标后要求“回到之前的电脑”，可从授权历史重建候选条件，先让用户核对再建立新目标。历史不足或引用歧义时问一个澄清问题。不会为每个商品创建独立线程。补丁应用前比对读取时的 goal_id 与 version，若已变更，丢弃旧补丁并重新判断。
6. 例如电脑预算 6000 元、内存至少 32GB → “我还想买鼠标” → “预算 200”。新目标仅保留鼠标和 20000 分。若中间仅问订单，原电脑条件应完整保留。

示例为“电脑预算六千，写 Python”之后补充“至少 32GB 内存”。

```json
{
  "before": {"category":"laptop","budget_max_minor":600000,"usage":["programming"]},
  "patch": {"set":{"memory_min_gb":32}},
  "after": {"category":"laptop","budget_max_minor":600000,"usage":["programming"],"memory_min_gb":32}
}
```

### 3.3 保存与故障恢复

主图在启动时注入 AsyncPostgresSaver。每 API 进程一个异步池，autocommit=True、dict_row，连接范围 1–4。由独立迁移角色单次执行 await saver.setup() 并授权运行角色，服务启动只验读写能力。锁定依赖后以真实 PostgreSQL 验收。

- 同会话只允许一个执行者。相同请求先验权、再查去重，其他输入遇忙返回 409。租约超时先核实旧执行者已退出，再决定能否接管，禁止两个进程同时推进一个 thread。
- T1 记录 run_id、输入摘要、预期会话执行版本和上一个已提交断点引用。最终节点持久化 run_id、目标版本、拟用 batch_id、候选引用与必要恢复信息。等待 Saver 确认断点落盘后，按当前事实核验并执行 T2。T2 在同一业务事务中条件更新 run、插入唯一回复和批次、激活有效草稿、保存已提交断点引用并释放执行权。版本不匹配则回滚。T2 成功后才允许发最终内容。
- 若进程只留下中间断点，按 run 与节点记录核验。确认无副作用的步骤允许在原执行上下文继续；无法确认标记 RECONCILING 并阻止同线程新执行，提供独立的只读查询入口。无法取回导购条件时明示需要重新输入，禁止默认取消预算。
- 确认卡决定独立于对话线程。检查点失效不改变已提交业务事实。签发新提案后若聊天提交失败，提案先保持草稿，只有 T2 成功才激活卡片。过期草稿由定时任务清理。

| 观察到的状态 | 处置 | 客户端行为 |
|---|---|---|
| T1 成功，原执行者仍活跃 | 原号同摘要返回 202 和 run_id，不抢占 | 查询运行状态；新消息遇忙 409 |
| 最终断点已存，T2 未提交 | 核实旧执行者退出及断点的线程、run、版本。恢复者领取新执行版本，按原 run 重核商品、动作与权限，补一次 T2 | 对账期间返回 202，禁止展示未提交批次 |
| T2 成功，断流或进程退出 | 以已提交快照为准。重放前复核归属，卡片另取实时状态 | 同号同摘要返回 200 JSON，不再生成 |
| 仅中间断点、执行者未知或版本冲突 | 标记 RECONCILING。无法自动判定时交运维核对，禁止沿最新断点盲目继续 | 状态标明核实中，允许查询已提交历史 |
| 确认尚无副作用且明确无法继续 | 标记 FAILED，保留证据；从最后已提交上下文安全恢复，必要时新建替代线程并停用旧映射 | 明示失败与重试条件，不能重放未知写入 |

会话执行只允许一条有效线程映射。业务库对会话与客户端消息号、每个 run 的最终回复、每个批次 ID 分别设唯一约束。进程重启由已有维护任务扫描未决 run，也可在状态查询时触发核验。恢复过程复用同一业务服务，严禁直接修改 Saver 内部表。

## 4　工具边界与业务校验

**工具按需暴露**　商品与公开政策工具仅返回当前租户可见的资料。订单工具逐次验证本人归属。售后工具只允许读资格与准备草稿。按入口、会话和角色选定稳定工具集合，确需跨业务时只组合获准的工具，不另设模型路由调用。白名单不能替代执行时校验。


| 工具 | 输入 | 允许返回 |
|---|---|---|
| search_products | 语义查询、结构化硬条件、偏好 | 本店已核验的有限候选和来源 |
| get_product_detail、compare_products | 已授权 SKU 集合 | 当前规格、价格和有证据的差异 |
| check_compatibility | 两个明确的商品或标准引用 | 已验证兼容、不兼容或依据不足 |
| search_knowledge | 问题、适用商品与政策范围 | 生效版本片段与引用 |
| list_orders、get_order_detail、get_logistics | 日期范围或订单引用 | 仅本人订单及脱敏轨迹 |
| check_return_eligibility | 订单项和数量 | 业务服务核验的资格与原因 |
| prepare_return | 本人订单项、数量和原因 | 可重入的草稿引用，不能提交售后 |

按业务暴露最小工具集合。静态提示词只保留身份、工具边界、输出规范。业务规则随相关工具按需加载，指令由服务端提供，文档和商品描述只当证据。工具参数禁止额外字段，模型不能扩大原始硬条件。同工具、同参数、同数据版本且无新信息时终止重复调用。

**结果校验**　模型只选候选 ID、证据引用和理由。Python 剔除陌生或重复 ID、虚构引用和不满足规格的理由。涉及价格、库存、申请状态的事实由服务端字段渲染。政策引用还要核实适用商品、地区、例外和生效期。无法核对自由文本时返回审核原文或可信模板。无须每轮再调一个裁判模型。

### 4.1 售后确认与重放顺序

```mermaid
sequenceDiagram
    participant U as 买家
    participant A as API
    participant P as 业务库
    U->>A: 申请退货
    A->>P: 验权并准备草稿
    A->>P: 提交消息并激活提案
    A-->>U: 确认卡和本轮结束
    U->>A: 点击确认并携带动作版本
    A->>P: 验当前访问权并核对请求摘要与原动作
    alt 已有相同结果
        P-->>A: 原申请号
    else 摘要或决定冲突
        P-->>A: 拒绝冲突
    else 结果未知
        P-->>A: 返回核实中，按原业务号对账
    else 首次有效决定
        A->>P: 锁定待决定动作并复读状态，校验版本和期限
        A->>P: 仅首次确认时复核业务资格
        A->>P: 首次有效确认写申请和事件，拒绝仅关提案并记回执
        P-->>A: 申请号
    end
    A-->>U: 返回可信业务状态
```

**按下列顺序实施，同一顺序也用于并发重读。**

1. 每次先验证当前身份、租户与本人访问权。撤权后即使知道旧幂等键也不返回原申请信息。按租户、主体、接口和 Idempotency-Key 建立唯一记录，摘要包括 action_id、提交时的 expected_version 和 decision。同键不同摘要返回 409。
2. 查原动作和已提交回执。相同决定且原始请求版本匹配时返回原回执，即使现在提案已过期或已不再符合申请资格。更换请求键也不能绕过业务唯一约束。相反决定或不同载荷冲突返回 409。未决或 UNKNOWN 返回 202，按原业务号核对，绝不再发一次申请。
3. 首次决定才检查待确认状态、版本、摘要与期限。过期返回 410。confirm 重新核实订单归属、数量、售后资格与有效权限。reject 关闭待确认提案并记录回执，无需重新满足退货资格。修改数量、原因、订单项或转人工使原卡失效。文字“好的”不能触发写操作。
4. 在短事务中锁定动作行或执行版本条件更新，竞争失败重新读取终态。申请表唯一约束为 tenant_id + action_id。按订单项锁定或条件扣减可申请数量，防止用不同动作号超额申请。确认成功时申请、动作结果、幂等回执、审计和唯一成功 Outbox 记录共同提交。消息可能重复送达，消费端按事件 ID 去重。

提案激活后有效期初值 10 分钟。例如 12:00 激活、12:09 提交成功后掉线、12:11 重试，同一用户仍有权访问时返回原申请号。若首次请求在 12:11 才到达则返回 410。

## 5　检索、缓存与商品更新

### 5.1 按请求选择路径

| 请求 | 路径 | 失败时 |
|---|---|---|
| 已知 SKU、订单号、当前价格 | 按授权查 PostgreSQL 或业务适配器 | 无法核实时明确说明 |
| 具体型号 | ES keyword 优先，型号不被改写，回表 | 有界 SQL 精确查询 |
| 模糊商品需求 | BGE-M3 → Milvus 与 ES BM25 并行，各取 50 | 单路保持原序，双路失效再用限定条件 SQL |
| 兼容性 | 候选核实后查 Neo4j，最多两跳，返回已审核关系 | 不根据相似度承诺兼容 |
| 知识政策 | 已审核公开 FAQ 精确匹配，或对授权 chunk 做双路检索 | 返回当前政策入口，无充分证据转人工 |

按租户和可靠硬条件前置过滤，各路 SKU 去重后从 1 编号。RRF 计算各路 1/(60+名次) 之和，缺席贡献 0，同分优先精确型号再按稳定 ID。文档按 chunk_id 另行融合。图谱只提供关系证据。先取前 30 个批量核验价格、库存、可见性、规格和版本。目标 5 个，数量不足时在时限内扩候选或受限 SQL 补查，尤其防范降价后旧索引漏召。合格项少于 5 个时如实展示。不能因服务异常宣称全店无货。

BGE-M3 稠密向量 1024 维，COSINE、HNSW 起测。单独 GPU 进程，FP16 推理，离线批量 8，在线优先。模型输入最多 512 Token，含标题及特殊标记。知识文件原件进 MinIO，按标题段落切分，起测 450 Token、重叠 60，记录页码、版本、适用范围和权限。知识撤回立即在权威读取路径失效。可选 Reranker 仅重排前 10 个已核验候选。

### 5.2 首版缓存合同

所有共享键都含环境、租户、业务类型和格式版本。摘要来自规范化输入，原文和凭证不进键。命中前先核验成员和可见范围。

| 对象 | 键的附加条件 | 初始策略 |
|---|---|---|
| 商品静态详情 | SKU + 当前商品版本 | Redis 10 分钟，实时字段回表 |
| 搜索候选 | 查询、硬条件、排序、地区、语言、索引与目录版本、授权范围 | Redis 3 分钟，个性化与不完整结果不共享 |
| 公开 FAQ | 规范化问题、渠道、地区、政策版本、适用品类、语言 | Redis 10 分钟以内，不能超过政策有效期 |
| 查询向量 | 同会话、语义文本指纹、模型和预处理版本 | 请求内复用，跨轮复用仅限同进程有界内存的最近向量，最多 256 个会话、10 分钟。未命中就重算 |
| 模型前缀 | 供应商实际报告的匹配前缀 | 只计一次缓存收益，仍计入上下文 |

跨进程不保证向量命中，不将向量写入 Checkpoint。补预算且语义查询没变可复用向量，检索条件改变必须重新召回。切店、撤权、切模型或预处理变化时不可复用。敏感查询绕过缓存。相同作用域用进程内 SingleFlight 合并并发回源。Redis 失联走受限回源，不能取消授权、计费、限流或幂等。缓存有效命中率为 HIT/(HIT+MISS)，ERROR、BYPASS、COALESCED 分列，零分母显示 N/A。

**缓存准入与读命中共用同一判断。** 复用现有业务版本、Outbox 和 jobs。每个租户与目录分区记录当前业务版本，以及该次查询涉及的各目标所需版本与已连续可查询版本。商品跨类目时更新新旧两个范围。无法证明完整性的跨分区查询绕过共享候选缓存。

| 步骤 | 执行规则 |
|---|---|
| 读版本 | 在一致的业务快照中获取目录版本、所需目标及目标版本。仅比较相同作用域和版本序列。模型或索引代次变化也进入缓存键 |
| 判定就绪 | 本次每个必要目标已连续可查询，且无待处理缺口才读写候选缓存。普通查询不等待 Neo4j。只改价格而向量内容和过滤字段均未变时，无需推进向量目标 |
| 尚未就绪 | 绕过旧键，在限时内扩大召回或用有界 SQL 补查。结果标记覆盖不全，不回填残缺列表或负缓存。查无完整证据不得承诺无货 |
| 写回 | 回填前重新核对初始版本与就绪条件，变化时放弃写入。即便版本在最后一刻变化，旧请求也只能写原版本键。读取时仍实时核价 |

例如版本 12 与 14 已完成、13 仍在重试，目标连续进度最多为 12。仅在确认缺口完成或该版本被显式证明无需更新后推进。每个目标只跟踪自身应处理的变更，不能用不同实体的最大版本充当全局进度。首版可通过检查对应范围的未完成 jobs 和尚未消费的源变更实现。

### 5.3 后台事件

```mermaid
flowchart TD
    T[商品或知识事务] --> V[发布版本与目录版本]
    T --> O[Outbox]
    O --> K[Kafka]
    K --> C[缓存失效]
    K --> J[Inbox 与持久 jobs]
    J --> B[Redis Broker]
    B --> W[Celery Worker]
    W --> I[按版本更新相关索引]
    W --> P[记录结果]
    P -->|失败或租约超时| J
```

沿用 infra 已建主题，事件 type 包括 product.updated、inventory.changed 和 knowledge.published，另处理下架、删除与撤回。新增类型不要求另建主题。按租户与实体分区。业务更新同事务推进版本，旧回填只写旧键。Kafka 确认后标记 Outbox 已发，消费者在 Inbox 和 jobs 落库后提交位点。任务按租户、实体、来源版本和目标去重。Worker 领取租约，按当前快照更新。删除留墓碑，旧事件不能复活对象。Beat 单实例扫描漏派、超时和版本差异，重试有上限，死信可人工重放。聊天主路径不等待消息队列。

**执行幂等与顺序**　Inbox 按消费者组和 event_id 去重。jobs 唯一键为 tenant_id、entity_type、entity_id、source_version、target、operation。相同变更写 ES 和 Milvus 是两项工作。Worker 领取时递增执行版本，写前查当前权威版本和墓碑，写后验证目标可查询才标成功。任务完成更新必须匹配原执行版本。目标支持条件写时使用版本保护，无法原子比较时使用带版本的实体 ID 并只读当前有效版本。禁止旧 worker 覆盖新结果。若写后崩溃，重派先核对目标，已完成即补记。定时对账抽查目标实际数据，缺失可重开原作业并撤销相应缓存就绪标记。

## 6　接口与 Vue 3 展示

统一前缀 /api/v1。所有用户可见资源按当前会员和归属查询。前端不传 tenant_id、thread_id 或可执行工具参数。金额统一为最小货币单位并带币种。用请求头 Idempotency-Key 保护写接口，聊天以 client_message_id 为幂等键。

| 接口 | 契约 |
|---|---|
| POST /auth/login、/auth/refresh、/auth/switch、/auth/logout | 店铺选择后签发访问凭证，切店更新会话版本 |
| POST /conversations、GET /conversations/{id}/messages | 建立聊天，按 seq 分页恢复可见历史和有效卡片 |
| POST /chat/stream、GET /runs/{id} | Fetch 读取 SSE，断线后按 run 查状态和快照 |
| GET /cart、PUT /cart/items/{sku_id} | 本人购物车，数量非负、0 移除，变更前核价并按版本防覆盖，禁止聊天文本直接改数量 |
| GET /products/{id}、GET /orders、GET /orders/{id} | 核价、本人订单及授权物流，列表游标分页 |
| GET /actions/{id}、POST /actions/{id}/decision | 读实时卡片状态，决定仅接收 confirm 或 reject 与 expected_version |
| POST /tickets、POST /tickets/{id}/claim、POST /tickets/{id}/resolve | 人工接管、限权领取、关闭或交还 |
| POST /admin/products/import、POST /admin/knowledge/{id}/publish | 限本店运营角色，返回作业号与发布版本 |
| GET /metrics/overview、GET /traces/{id} | 后端授权、脱敏和按范围汇总 |

聊天请求示例

```json
{"conversation_id":"c1","client_message_id":"m2","text":"内存至少32GB"}
```

示例使用短 ID。服务端以空行分隔事件。先发进度，最终卡片和文本只在通过校验且快照可恢复后发送。

```text
id: 1
event: start
data: {"run_id":"r2","conversation_id":"c1"}

id: 2
event: status
data: {"stage":"checking_products"}

id: 3
event: products
data: {"batch_id":"b2","items":[{"sku_id":"P02","memory_gb":32,"price_minor":579900,"currency":"CNY"}]}

id: 4
event: done
data: {"run_id":"r2","degraded":false}

```

普通澄清走 question → done。售后走 action_card → done，卡片含 action_id、version、summary、expires_at。点击后单独 POST /actions/a7/decision，示例如下。

```json
{"decision":"confirm","expected_version":2}
```

可选 citations、token 仅发已核验内容。终态 done 或 error 二选一。断线未取得 run_id 时用原消息号重发，已受理则返回 JSON 快照。前端检查 Content-Type，禁止换号自动重做写操作。越权资源统一不可见，冲突 409，过期 410，非法结构 422，限流 429，依赖不可用 503。已开始的流用 error 携带 code、request_id、retryable，不泄漏内部异常。

### 6.1 商品批次与断线续查

T2 提交的是服务端快照，不代表买家已经看到。首版每批用一个完整 products 事件，保存 batch_id、会话、目标、run、消息序号、最终有序 SKU、当时展示价格和来源。Vue 收到完整事件、解析成功并渲染后，才在当前标签页记录可引用批次。半个事件、仅收到进度、渲染失败都不更新。事件号只在同一 run 内有序。

```json
{"conversation_id":"c1","client_message_id":"m3","text":"第二款呢","reference_batch_id":"b1"}
```

- reference_batch_id 为可选的历史引用，参与请求摘要。商品卡片追问优先携带卡片自己的批次。文本“第二款”携带本标签页最近相关批次。服务器核验用户、租户、会话、目标、已提交状态和序号范围。同会话换目标时先澄清。越权批次不可见。缺批次、越界或歧义时询问或重新展示，禁止静默选择全局最新结果。
- 断线后按 run 拉取完整快照，按消息号和批次去重渲染。没有 run_id 时按原请求重发。历史价格标明为当时快照，当前询价需另查。已完成的服务端 run 即使未成功投递也不重复执行。断流时客户端可能看不到终态，查询结果为准。
- 收到新版本或切店通知后，清理当前标签页的旧引用和流。每次查询状态、发送敏感卡片、对话补发、写入前均核对当前授权。撤权后停止后续私有输出；已交付的内容无法靠关闭连接追回。

消费端支持聊天、商品对比、订单、售后卡和工单。商家端维护 SKU、库存、知识发布及索引进度。平台端看租户、配额和脱敏追踪。切店中止旧流、清空私有 Pinia 状态、拒收旧会话版本。Nginx 禁止缓冲 SSE，客户端按 UTF-8 增量解码，心跳不计首字。

## 7　并发、费用与故障边界

初值用于本机测量。API 2 进程，业务池每进程 10+2，Saver 池每进程 1–4。同步 SDK 与 bcrypt 分开使用有界线程池，分别起测 8 和 4。CPU 密集文档解析交 Celery。每个并发数据库任务使用独立 AsyncSession。跨进程模型配额由业务库原子预留和租约控制，单进程信号量只管本地。

| 预算 | 目标上限 | 达到上限的行为 |
|---|---|---|
| 在线请求 | 总计 35 秒，模型主路最多 15 秒，备用最多 10 秒 | 所有重试共享剩余时间 |
| 模型并发 | 全局 4，单租户 2，单用户 1 | 短等待，超限拒绝或走已核验模板 |
| 整轮执行 | 输入 16000、输出 4096 Token，6 次模型、8 次工具、3 次检索、4 次 ReAct | 同时满足所有上限，给收尾预留预算，停止额外循环 |
| 单次模型 | 输入最多 8192、输出 1024，受模型窗口与本轮余额约束 | 先裁重复证据和旧闲聊，保留当前硬条件、工具配对和必要依据 |

每次实际请求按 attempt_id 预留最坏费用。按供应商模型、币种和有效期归一用量，缓存读取只按对应费率结算一次。无 usage 时置为待核实，不能视为零。无费率、未授权或余额不足时停止新增付费调用。模拟与真实费用分离。模型、缓存、工具 Span 记录输入、缓存读取、输出、延迟、估算与实付标志。

### 7.1 模型调用、费用和执行租约

| 状态 | 含义 | 准许的后续处理 |
|---|---|---|
| RESERVED | 已原子预留本次最坏费用及本轮请求预算 | 完整用量可结算；确认未发送且未计费可释放 |
| UNKNOWN | 超时、断流或缺账单，计费未明 | 保留预留并按供应商请求号对账，不能因租约回收而退费 |
| SETTLED | 已落实际金额并释放差额 | 重复回执不重复扣款，冲突走人工复核 |
| RELEASED | 有证据证明本次未计费 | 记录证据和时间，迟到冲突回执进入复核 |

每次真实重试或备用调用使用新 attempt_id，共用 run_id。旧尝试费用未知时仍占用预留。单用户并发 1 时，须确认原调用已停止并释放并发位后才能切备用，剩余额度、时限或并发不足就返回可信模板。默认每 5 分钟扫描，未知满 24 小时转人工，不自动抹零。没有供应商对账接口时留存待核实记录并计入未知率。

全局、租户、用户三个并发维度在业务库同事务领取。进程内信号量只是局部保护。每个执行者持有 owner、递增版本与到期时间。初值租期 45 秒、每 10 秒续期。使用数据库时钟，续期和释放必须匹配 owner 与版本。续期失败停止启动新调用并拒收迟到业务输出。租约过期且本地执行者已结束，清理器按条件释放本地并发占位。若无法证明供应商执行已结束，保持保守配额，查询请求状态或按已核实的上游最长执行期处理，无法核实则告警人工判断。迟到用量仍按原 attempt_id 结算。会话写入权另按 3.3 处理。

**降级顺序**　可选组件故障时缩小能力，后台同步异常时保留持久待办，无法证明身份、归属、业务事实或写操作结果时停止相关功能。模型失败允许可信模板。全图断点不可用时只能显式进入无记忆只读搜索，不能默默丢弃用户条件。故障注入与恢复标准见配套手册第 08 节。

## 8　数据隔离与可观测性

- PostgreSQL 使用非表所有者业务角色、事务内租户变量与强制 RLS。租户表写入有 WITH CHECK，订单还查本人。独立管理和迁移账户，切换连接后重复验证。Redis、ES、Milvus、Neo4j 路径、MinIO 前缀、Worker 与追踪查询均复验授权。
- Kafka、Celery、对账及 Span Writer 用各自最小权限服务账号。只从可信 job 查租户和对象，事务内设置上下文，禁止复用请求会话或用户令牌。用户委托作业执行前重验当前授权；系统索引作业不依赖创建人的登录是否过期，但必须复核店铺有效性、对象归属、版本和删除状态。
- bcrypt 保存密码哈希。短期 JWT + 可撤销刷新会话，刷新令牌只存摘要，轮换并检测重放。浏览器刷新凭证采用 HttpOnly、Secure、SameSite，并校验来源与 CSRF。角色分消费者、运营、客服、租户管理员、平台管理员，跨租户明细限时授权并审计。
- 结构化日志经 Alloy 到 Loki。OTel SDK → Collector → 自研 Span Writer → PostgreSQL，按时间分区，限制队列与连接数。Langfuse SDK 负责模型观测，避免重复导出。业务库专用审计与动作提交同事务，遥测丢失不能代表动作失败。
- 按 trace_id 关联 run、工具和后台事件。Prometheus 与 Grafana 展示延迟分位数、首个有效内容、模板率、缓存有效命中、索引延迟、Kafka lag、模型费用及未知用量。用户 ID、任务 ID 不作指标标签。默认不记录完整对话、地址、凭证、原始工具载荷。
- 长期记忆默认关闭。撤权后旧会话不得恢复旧偏好。删除请求先阻断读取，再清理对应消息、断点、向量和缓存，记录各目标结果。备份还原后先重放撤销清单再恢复访问。

## 9　首个可验收场景

甲店 P01 售 5499 元、16GB，P02 售 5799 元、32GB，P03 售 6299 元、32GB。乙店 P01 售 3999 元、32GB。全为合成样例。V2.6.1 使用独立种子，旧 MVP 的价格和规格不套用本组断言。

| 步骤 | 输入或操作 | 能观察到的结果 |
|---|---|---|
| 1 | 甲店问“6000 以内，写 Python” | 固定排序 P01、P02，记录本轮实际卡片顺序 |
| 2 | 追问“第二款是什么” | 解析为 P02，展示同一 SKU；对照测试中先下架则明确变化 |
| 3 | 重启 API，补“内存至少 32GB” | 预算与用途不丢，只返回 P02 |
| 4 | 把 P02 改为 6299 元，延迟 Kafka | 缓存旧候选不能导致超预算展示，允许无匹配 |
| 5 | 切换乙店并重放旧会话 | 旧会话不可见，乙店新会话仅能看到本店数据 |
| 6 | P1 独立重置合成样例，导购间插入查本人订单 | 订单不改变导购条件。回到电脑时能继续补内存 |
| 7 | P1 生成申请卡，问政策，再重复确认 | 政策请求不触发申请。有效确认产生唯一业务记录，过期卡不执行 |

## 10　升级、回退与工业参考

保留 cm_dev 的现有基础设施。若尚未实现 V2.5 任务接口，直接采用本版。若现场已有多线程任务，先统计活跃任务和未决动作。按会话选择用户明确指定的导购上下文，将其余历史只读保留。未决售后按原动作号对账，禁止从旧消息推断确认。新旧图按版本分开读取，禁止直接改写 Saver 内部表。先增字段和读兼容，再按租户切换，回退恢复原读路径并保留已提交业务事实。备份分别覆盖业务库、断点库、对象和密钥，隔离还原后校验授权、动作、库存、消息与索引版本。

**设计参考**　下列材料提供工程思路。会话边界、工具数量、限额和里程碑由本项目自行选择。

- [Shopify Sidekick 工程实践](https://shopify.engineering/building-production-ready-agentic-systems) 提供按需指令与业务评估思路。
- [Shopify 扩展接口](https://shopify.dev/docs/apps/build/sidekick) 用于参考查询与动作确认的边界。
- [Intercom Fin Procedures](https://www.intercom.com/help/en/articles/13449439-building-fin-procedures) 用于参考客服流程与人工交接。
- [Anthropic 工作流与 Agent 选型](https://www.anthropic.com/research/building-effective-agents) 用于评估固定工作流和动态工具决策。
- [LangGraph 短期记忆](https://docs.langchain.com/oss/python/langgraph/add-memory) 与 [持久化](https://docs.langchain.com/oss/python/langgraph/persistence) 用于核对锁定版本的 Saver 接入和线程恢复。

## 附录 A　复用本地基础设施

以下为原验收基线及运维配置参考。仅核对差异，不覆盖现有 .env。应用开关在配套 Harness 第 07 节单独定义。

### A.1　本地实测基线

依据本地《CommerceMind 本地基础设施部署验收报告》2026-12-20 23:49:39 版。以下数据为当次快照，后续运行状态以新回执为准。

| 范围 | 已验证 | 未覆盖 |
|---|---|---|
| cm_dev | 18/18 常驻同时运行，4/4 一次性任务正常退出，86 通过，0 失败，2 未执行 | 全业务负载及生产高可用 |
| Redis | Cache 认证、随机值读写、30 秒 TTL、删除及淘汰配置；Broker 和 Langfuse Redis 独立 | 业务缓存命中、减少查询次数与成本 |
| 数据与中间件 | PG 角色与库隔离、临时 1024 维向量检索、ES 限权、Neo4j 读写、Kafka 发收、MinIO 跨桶拒绝 | 正式商品索引、业务消费者和真实推理 |
| 可观测性 | 合成日志到达 Loki；OTLP Span 被接收；Langfuse 服务可用 | 缺少 Span Writer，且 Langfuse 项目密钥尚未签发，不能声称真实 Trace 已入库 |
| 复启与容量 | 原 20 项密钥未改变，16 卷保留，MinIO 标记可读，容器约 5.74 GiB，引擎可见 15.5 GiB | 各数据库全量恢复、负载峰值与密钥异机备份需另验 |
| cmh_local | 22 服务配置可解析，开发与测试的 22 项密钥、项目和端口不同 | 测试栈尚未实际启动 |

本机工程位于 E:/Study/CommerceMind/infra。保留现有 compose.yaml、启动脚本和 .env。不要用旧包回灌。正式开发沿用已验收的容器 DNS。cm_mvp 只做历史对照，不共享账号和卷。

### A.2　主机与环境

| 项目 | 要求 |
|---|---|
| 目标机 | Windows、i7-14700HX、32 GB 内存、RTX 4070 Laptop 8 GB。当前阶段无需 GPU、CUDA、模型权重或 LLM API Key |
| 工具 | Docker Desktop 启用 WSL 2 Linux 容器、Docker Compose V2、Ubuntu、Python 3。优先使用 WSL 文件系统下的工程目录 |
| 资源 | 先核实 Docker 引擎实际可见内存和数据盘剩余空间。建议初始预留 60 GB 磁盘，按索引和日志增长调整。22 GB WSL 上限只是候选值，不自动修改宿主机 |
| 开发 | 项目 cm_dev，变量文件 .env，APP_ENV=development |
| 测试 | 项目 cmh_local，变量文件 .env.test，APP_ENV=test。独立随机值、数据库卷、端口和网络 |
| 持久化 | 禁止固定 container_name、同名外部卷及跨项目共享凭证。开发默认 restart 为 no，日志轮转初值 10 MB × 3 |
| 连接 | 应用容器通过同项目服务 DNS 访问。数据库、Broker、etcd 默认无宿主机端口。所有管理入口仅绑定 127.0.0.1 |

预检命令在 WSL 中执行。只报告名称、版本和资源，不打印容器环境。

```bash
docker context show
docker version
docker compose version
docker compose ls
docker volume ls
docker info --format '{{.MemTotal}}'
free -h
df -h .
ss -lnt
```

发现已存在的同名项目先核实工作目录、卷归属及凭证来源。远程 Docker context、来源不明的数据卷或需要覆盖真实凭证时暂停相关操作。不能因名称相同就接管现有数据库。

### A.3　服务、端口与初始化

以下按本机回执整理。MinIO 已固定运行镜像 digest，Langfuse Web 与 Worker 实测均为 4.101.0。拉取前检查平台可用性和维护状态。新装选择受维护的同系列补丁，记录实际 tag 与 digest；旧卷严禁未经迁移直接跨主版本启动。以下为容器内地址。

| 组 | 服务与端口 | 目标配置 |
|---|---|---|
| core | postgres:5432 | PostgreSQL 16，业务库 commercemind，pgdata 卷。管理、迁移、应用三种角色，见附录 A.4 |
| core | redis-cache:6379 | Redis 7.4，192 MB 数据上限，allkeys-lru，关闭快照与 AOF，只放可再生缓存 |
| core | minio:9000，控制台 9001 | S3 兼容对象存储，objects 卷。初始化 cm-documents、cm-vectors 两个私有桶，使用不同服务凭证 |
| worker | redis-broker:6379 | Redis 7.4，256 MB，noeviction、AOF、broker 卷。满载拒绝写入并报告，不淘汰任务 |
| worker | kafka:9092，控制器 9093 | 单节点 KRaft，旧基线 3.9.1。内部公告 kafka:9092，副本 1，固定集群 ID，events 卷。已有卷保留原 ID |
| ai | etcd:2379 | 与 Milvus 镜像匹配，本地 3.5.25，metadata 卷，只供向量服务 |
| ai | milvus:19530，健康 9091 | Standalone，本地 2.6.27，vectors 卷。依赖 etcd 和 minio 健康，固定 cm-vectors 桶及数据前缀 |
| ai | elasticsearch:9200 | ES 8 系单节点，开启认证，初始 JVM 堆 1 GB，search 卷。先用内建分析器，不安装未经匹配的插件 |
| ai | neo4j:7687，浏览器 7474 | Neo4j 5.26 Community，初始堆 256–512 MB、页缓存 256 MB，graph 卷 |
| observe | otel-collector:4317/4318 | OTLP gRPC / HTTP 接收，批处理和内存保护。日志走 Alloy 到 Loki；业务 Span Writer 具备实现后才启用对应导出 |
| observe | prometheus:9090、grafana:3000 | Prometheus 抓自身及可用 exporter，开发留存 7 天。Grafana 预配 Prometheus、Loki 数据源，两者独立持久卷 |
| observe | alloy:12345、loki:3100 | Loki 单机持久化，初始留存 72 小时并配置实际清理。Alloy 只读采集指定日志目录，先用合成日志验证，不挂 Docker 管理 socket |
| langfuse | langfuse-web:3000、langfuse-worker:3030 | Web 与 Worker 固定同一官方发行版本，按该版本示例配置。仅部署自托管追踪，不启用 AI Gateway |
| langfuse | clickhouse:8123/9000、langfuse-redis:6379 | ClickHouse 单节点独立卷，HTTP 查询与 native 迁移分开。独立 Redis，AOF、noeviction，与缓存、Celery 分开 |
| langfuse | 复用 postgres 和 minio | 单独的 langfuse 数据库、数据库所有者、cm-langfuse 私有桶及限制到该桶的服务账号 |

**业务侧预留**　Kafka 主题 product.events、inventory.events、order.events、knowledge.events、agent.completed、index.failed.dlq，按业务域建组。首期业务主题 3 分区、死信 1 分区，单机副本 1。非空环境先核对已有主题，不做缩分区或删除。向量维度 1024、COSINE，暂用临时集合验证。正式表、索引和图谱由后续业务迁移创建。

Celery Worker、Beat、Flower、Outbox 发布器、Kafka 业务消费者、Span Writer、BGE-M3 和 Reranker 依赖业务代码或模型，本轮仅准备连接与存储。Langfuse Worker 属于现成服务，纳入本轮。没有 Collector 到 PostgreSQL 的写入实现时，只能声明 OTLP 已接收，不能宣称 Span 已入业务库。

#### 本机入口

| 用途 | 开发地址 | 测试端口 |
|---|---|---|
| Grafana | http://127.0.0.1:3001 | 13001 |
| Langfuse | http://127.0.0.1:3000 | 13000 |
| Prometheus | http://127.0.0.1:9090 | 19090 |
| MinIO 控制台，按需 | http://127.0.0.1:9001 | 19001 |
| Langfuse 媒体预签名使用的 MinIO S3 API，按需 | http://127.0.0.1:9100 | 19100 |

8080 留给业务前端，数据库调试通过容器内客户端或临时 loopback 覆盖文件。若端口冲突，选空闲本地端口并同步回调 URL、预签名地址及验收记录。容器内的 localhost 指自己，不能用 localhost 连接另一个服务。

### A.4　环境变量与密钥来源

**用户本轮无需提供外部密钥。** 首次安装由本地 Harness 生成独立的服务密码。旧环境优先读取原有密钥文件或密码管理器，只检查存在性和格式。缺失已有卷对应密码时暂停该服务，禁止重建卷或把新随机值当成旧密码。

#### A.4.1 普通参数和旧版兼容

以下为旧包 .env.example 的完整字段。空值表示由初始化器在本机生成，不允许空口令启动。测试环境替换前两个字段。

```dotenv
COMPOSE_PROJECT_NAME=cm_dev
APP_ENV=development
MODEL_MODE=fixture
ALLOW_PAID_LLM=0
ENABLE_RERANK=0
ENABLE_LONG_MEMORY=0
EMBED_MODEL=BAAI/bge-m3
EMBED_DIM=1024
EMBED_BATCH=8
EMBED_MAX_LENGTH=512
LLM_GLOBAL_LIMIT=4
LLM_TENANT_LIMIT=2
LLM_USER_LIMIT=1
POSTGRES_DB=commercemind
PG_ADMIN_PASSWORD=
PG_MIGRATOR_PASSWORD=
PG_APP_PASSWORD=
CACHE_PASSWORD=
BROKER_PASSWORD=
MINIO_ROOT_PASSWORD=
NEO4J_PASSWORD=
ES_PASSWORD=
JWT_SIGNING_KEY=
PG_HOST=postgres
PG_PORT=5432
PG_USER=cm_app
CACHE_HOST=redis-cache
BROKER_HOST=redis-broker
KAFKA_BOOTSTRAP_SERVERS=kafka:9092
MILVUS_URI=http://milvus:19530
ES_URL=http://elasticsearch:9200
NEO4J_URI=bolt://neo4j:7687
MINIO_ENDPOINT=minio:9000
VITE_API_BASE=/api/v1
```

| 旧字段 | 容器内映射与权限 |
|---|---|
| PG_ADMIN_PASSWORD | postgres 的 POSTGRES_PASSWORD，用户 cm_admin。只负责初始化和维护 |
| PG_MIGRATOR_PASSWORD | cm_migrator，仅迁移进程使用。拥有业务 schema 建表权限 |
| PG_APP_PASSWORD | cm_app，NOSUPERUSER、NOBYPASSRLS、非表所有者。后续迁移按表授予必要访问权限 |
| CACHE_PASSWORD、BROKER_PASSWORD | 分别供 redis-cache 与 redis-broker 的 requirepass 和对应客户端。探针只读取本实例凭证 |
| MINIO_ROOT_PASSWORD | 配合 MINIO_ROOT_USER=cm_root，仅 MinIO 初始化和维护。旧包直接供 Milvus 使用，按下节切换 |
| ES_PASSWORD | Elasticsearch 的 ELASTIC_PASSWORD，管理员 elastic。运行期改用受限账号 |
| NEO4J_PASSWORD | 初装映射 NEO4J_AUTH=neo4j/对应口令。旧卷修改环境变量不会更新已有密码 |
| JWT_SIGNING_KEY | 后续应用签名专用。不得交给数据库、Langfuse 或 Vue |

旧 scripts/cm_env.py 严格比较模板和实际字段，并把所有空值当 64 位十六进制密钥。新增变量前应同步更新模板、生成器和校验器，改为显式分类。保留原九项，已有文件只补缺失项。后置凭证、布尔开关、端口和账号 ID 不能按通用密码生成。旧脚本仅认识 core、events、search、stack 四种组合，不要直接向它传入新的模式名。

#### A.4.2 新增字段与注入范围

以下为项目侧命名，Harness 负责映射到选定镜像的原生变量。服务端和对应客户端共享同一个逻辑密钥；不同用途分别生成。名称字段为普通配置。

| 项目变量 | 来源及注入目标 |
|---|---|
| DOCS_S3_ACCESS_KEY、DOCS_S3_SECRET_KEY | 本地创建 MinIO 用户 cm-docs，限定 cm-documents 桶；只给文档服务 |
| MILVUS_S3_ACCESS_KEY、MILVUS_S3_SECRET_KEY | 本地创建 cm-milvus 用户，限定 cm-vectors 桶。映射到 Milvus 的 MINIO_ACCESS_KEY_ID、MINIO_SECRET_ACCESS_KEY |
| LF_S3_ACCESS_KEY、LF_S3_SECRET_KEY | 本地创建 cm-lf 用户，限定 cm-langfuse 桶，供 Langfuse Web 和 Worker |
| ES_APP_PASSWORD | 由初始化任务实际创建 cm_search 用户并配置业务索引权限后交给检索客户端。只写 .env 不会创建账户 |
| GRAFANA_ADMIN_USER、GRAFANA_ADMIN_PASSWORD | 初始用户名 cm_admin 与独立随机密码，映射 GF_SECURITY_ADMIN_USER、GF_SECURITY_ADMIN_PASSWORD，关闭匿名访问 |
| LF_PG_PASSWORD | 为 cm_langfuse 角色创建独立口令，拥有 langfuse 库，不授予业务表权限。Web 与 Worker 使用由此生成的 DATABASE_URL |
| LF_REDIS_PASSWORD | langfuse-redis 的服务密码，Web 和 Worker 的 REDIS_AUTH。REDIS_HOST=langfuse-redis，REDIS_PORT=6379 |
| LF_CLICKHOUSE_PASSWORD | ClickHouse 服务及两端 CLICKHOUSE_PASSWORD，CLICKHOUSE_USER=cm_langfuse，独立于 PG 身份 |
| LF_NEXTAUTH_SECRET | Web 的 NEXTAUTH_SECRET，独立随机值 |
| LF_SALT | 两端共用的 SALT，随机生成一次并持久保留 |
| LF_ENCRYPTION_KEY | 两端共用的 ENCRYPTION_KEY，32 个随机字节编码为 64 个十六进制字符，必须有受保护的异机备份 |
| LF_INIT_EMAIL、LF_INIT_PASSWORD | 可选首个 Langfuse 用户。未指定邮箱时跳过自动建号，由用户首次进入本地 Web 完成注册；不影响服务健康检查 |
| LANGFUSE_PUBLIC_KEY、LANGFUSE_SECRET_KEY | Web 项目创建后由 Langfuse 签发，后续供后端 SDK 或授权导出器使用。初次基础设施部署允许缺失，不随机伪造，不传给 Vue |
| LLM_API_KEY、LLM_FALLBACK_API_KEY | 暂不填、不申请。MODEL_MODE=fixture、ALLOW_PAID_LLM=0，禁止为验收请求外部模型 |

新装 S3 Access Key 可用表内短用户名，Secret Key 使用 32 字节随机值的十六进制编码。初始化实际创建桶、用户和策略，再用目标凭证读写小文件并验证不能读取另一桶。旧 Milvus 必须核对原桶与前缀，先验证新账号可读旧对象，再切换，禁止直接切空桶。对于旧的无认证 Kafka、Milvus 和 etcd，仅允许可信 Docker 私网和合成数据。若启用认证，先按镜像文档实际创建身份并连通验证。

#### A.4.3 Langfuse 连接合同

| 组件变量 | 开发值或构造规则 |
|---|---|
| NEXTAUTH_URL | http://127.0.0.1:3000，与浏览器入口一致 |
| DATABASE_URL | 使用 cm_langfuse、LF_PG_PASSWORD、postgres:5432、langfuse 构造 PostgreSQL URI，必要时编码用户名与密码 |
| CLICKHOUSE_URL / CLICKHOUSE_MIGRATION_URL | http://clickhouse:8123 和 clickhouse://clickhouse:9000 |
| CLICKHOUSE_CLUSTER_ENABLED | false，单节点 |
| TELEMETRY_ENABLED | false |
| LANGFUSE_S3_EVENT_UPLOAD_* | BUCKET=cm-langfuse，REGION=us-east-1，ENDPOINT=http://minio:9000，FORCE_PATH_STYLE=true，PREFIX=events/，ACCESS_KEY_ID 与 SECRET_ACCESS_KEY 引用 LF_S3 对 |
| LANGFUSE_S3_MEDIA_UPLOAD_* | 使用同桶、凭证和路径风格，PREFIX=media/。Worker 走内网，Web 生成浏览器预签名链接时按版本配置外部 ENDPOINT 和内部 INTERNAL_ENDPOINT |
| LANGFUSE_S3_BATCH_EXPORT_ENABLED | false，首轮不启用批量导出 |

PostgreSQL、ClickHouse、独立 Redis、S3 私有桶和账号先就绪，再启动 Langfuse。以锁定发行版的官方 compose 核实参数名和必需依赖。若需要自动首次建号，将 LF_INIT_EMAIL、LF_INIT_PASSWORD 映射到 LANGFUSE_INIT_USER_EMAIL、LANGFUSE_INIT_USER_PASSWORD，并补齐相应组织及项目参数。首次建号后停止注入初始化密码。

#### A.4.4 密钥生成、保管与轮换

1. 优先在 WSL Linux 文件系统工作，设置 umask 077。普通独立密码和签名材料可用 Python secrets.token_hex(32) 分别生成。生成器直接写文件，不向终端打印。使用排他创建或受保护的临时文件原子合并。服务签发的凭证保持原格式。
2. .env 与 .env.test 权限 0600，密钥目录 0700。忽略 .env、.env.*、secrets/、密钥备份、.harness/runs/，仅放行无值的 .env.example。先验证忽略规则。禁止把实际密码写到 README、Git、聊天、命令参数、调试日志、截图和报告。
3. .env 只负责 Compose 插值。各容器按需注入，禁止整份挂给所有服务。镜像支持文件凭证时优先 Compose secrets 和 /run/secrets/。VITE_ 只能含公开值。校验用 config --quiet 或 --services，不输出展开后的配置。防止当前 shell 的同名变量覆盖目标文件。
4. 首次部署后将有效密钥及其对应项目、卷和版本备份到用户控制的加密存储。数据库卷备份无法替代密钥备份。LF_SALT 和 LF_ENCRYPTION_KEY 禁止随重新部署自动轮换。若丢失，应先恢复原值。
5. 轮换需要先确认服务端支持的改密流程。能并行授权时创建新凭证、切换客户端、验证后撤销旧值。只能单密码时安排短暂停机和回滚。仅编辑 .env 无法轮换已有 PostgreSQL、Neo4j、MinIO 服务账户或 Grafana 用户。

### A.5　启动顺序与验收回执

以下仅用于重建或差异复核，已有 INF-01 回执时不重复部署。新增 profile 解析通过后再执行部署。命令示例假设所有服务已定义在同一 compose.yaml，若采用覆盖文件，应在每条命令使用同一组 -f。下列命令仅供本地 Harness 执行。

```bash
cm_compose() {
  docker compose --env-file .env -p cm_dev -f compose.yaml "$@"
}
cm_compose --profile "*" config --quiet
cm_compose --profile "*" config --services
cm_compose --profile core up -d --wait --wait-timeout 360
cm_compose --profile core --profile worker up -d --wait --wait-timeout 360
cm_compose --profile core --profile ai up -d --wait --wait-timeout 420
cm_compose --profile core --profile observe up -d --wait --wait-timeout 420
cm_compose --profile core --profile langfuse up -d --wait --wait-timeout 600
cm_compose --profile "*" ps -a
docker stats --no-stream
```

逐行执行。每组完成后先验收再继续；服务端建库、建桶、权限和主题由幂等初始化任务完成。依赖需要等待初始化时使用 service_completed_successfully，长驻服务使用健康检查。一次性任务退出码 0 为正常结束。

**资源控制**　切换 profile 不会自动停止之前的容器。每组测空闲内存、换页和 OOM。可用内存持续低于 2 GiB 或持续换页时暂停加组，先停本次启动且已验收的非核心服务，保留数据卷。避免一次启动所有组。禁止执行 down -v、volume prune、系统清理或停用其他项目。分组可用与全栈同时可用要分别报告。

| 组 | 必须验证 |
|---|---|
| core | cm_app 可查询且非超级用户、无 BYPASSRLS；迁移身份独立。Redis 带认证读写与 TTL。MinIO 各桶读写及越权拒绝 |
| worker | 独立 Broker 为 noeviction、AOF 开启。Kafka 用独立验收主题发收同一条带随机编号的消息，核对业务主题 |
| ai | etcd 健康。临时集合写入并搜回 1024 维测试向量。ES 临时索引写读。Neo4j 临时节点查询后回滚。只清理本人创建的测试对象 |
| observe | Prometheus 可抓目标，Grafana 数据源连通，合成日志可在 Loki 查回。发送 OTLP 测试 Span，核对 Collector 接收计数并标注是否真正落库 |
| langfuse | Web 可访问、Worker 无持续迁移错误，PG、ClickHouse、Redis、S3 连通。项目密钥未签发时，真实 Trace 写入标为待验证 |
| 二次启动 | 重复运行无意外改密、数据不丢、无重复创建冲突。开发和测试配置的项目、卷、端口、密钥均隔离 |

返回报告按“服务、最终镜像、健康状态、读写结果、入口、账号名、密钥文件及变量名、失败原因与下一步”逐项填写。状态使用通过、失败、阻塞、未执行。报告最后列出当前仍运行的服务及峰值资源，无明文密钥。不要将配置解析成功视为已部署。

### A.6　核对资料

- [Docker Compose 插值与优先级](https://docs.docker.com/compose/how-tos/environment-variables/variable-interpolation/)
- [Compose Secrets](https://docs.docker.com/compose/how-tos/use-secrets/)
- [Compose Profiles](https://docs.docker.com/compose/how-tos/profiles/)
- [启动依赖和健康检查](https://docs.docker.com/compose/how-tos/startup-order/)
- [Langfuse 官方 Compose](https://github.com/langfuse/langfuse/blob/main/docker-compose.yml)
- [Langfuse 自托管参数](https://langfuse.com/self-hosting/configuration)
- [Milvus 2.6.4 Standalone 参考编排](https://github.com/milvus-io/milvus/releases/download/v2.6.4/milvus-standalone-docker-compose.yml)

### A.7　检查点配置与命名兼容

cm_checkpoint 库及两类角色已验收。运行账号 DML 成功、DDL 被拒绝，检查点库与业务库及 Langfuse 库双向访问隔离通过。检查点表刻意保留为零，待 M1-04 迁移。以本机 CHECKPOINT_DB、CHECKPOINT_APP_PASSWORD、CHECKPOINT_MIGRATOR_PASSWORD 为准。历史 CHECKPOINT_DB_NAME、CHECKPOINT_DB_PASSWORD 只作为应用兼容别名，双写值冲突时拒绝启动且不得打印密钥。主机、端口、用户和池大小是建议的应用侧配置，接入时先核对现有模板。

```dotenv
CHECKPOINT_DB_HOST=postgres
CHECKPOINT_DB_PORT=5432
CHECKPOINT_DB=cm_checkpoint
CHECKPOINT_DB_USER=cm_checkpoint
CHECKPOINT_APP_PASSWORD=
CHECKPOINT_MIGRATOR_USER=cm_checkpoint_migrator
CHECKPOINT_MIGRATOR_PASSWORD=
CHECKPOINT_POOL_MIN_SIZE=1
CHECKPOINT_POOL_MAX_SIZE=4
```

- 迁移角色拥有该逻辑库及所用 schema。撤销 PUBLIC 默认连接及 schema 创建权限，按角色授予连接、USAGE 和必要读写权限。检查业务库与 Langfuse 库没有向检查点用户开放通用访问。迁移后验证运行角色可保存和读取检查点且不能改表。
- INF-01 只验库、角色及连接隔离。库表由 M1-04 的独立迁移任务创建，依赖包不可用时标记待执行。业务库和检查点库分别备份，恢复后对账未决动作。
- 两个 API 进程按业务池每进程上限 12，加检查点池每进程上限 4，合计 32 个连接。还需预留 Worker、Span Writer、Langfuse、迁移和管理员连接。实际池大小根据监测调整。

## 附录 B　交付清单

36 项任务共用同版 JSON 和开发手册。A01–A25 的输入与断言见手册第 07 节。F01–F26 是 26 类故障，F06、F14、F23 按范围分成 a/b 两例，合计 29 个可执行子项。具体门槛见手册第 05、08 节。

| 编号 | 前置 | 交付内容 | 验收 | 业务用例 | 故障复验 |
|---|---|---|---|---|---|
| INF-01 | — | 复核现有基础设施 | 附录 A 原回执与差异，未验证项单列 | — | — |
| M0-01 | — | FastAPI 工厂、live、doctor 与 verify | 无外部依赖返回 200，零收集和失败子进程都不能通过 | — | — |
| M0-02 | M0-01、INF-01 | 异步数据库、迁移、测试栈隔离 | 空库升 head，断库 live 200、ready 503 | — | — |
| M0-03 | M0-02 | 错误响应、CI、OTLP 到业务 Span Writer | 业务 Span 入库可查，Writer 故障与业务池隔离；完整 F15 移到 M5-02 | — | — |
| M0-04 | M0-01 | Vue 工作区与共享 HTTP 客户端 | 消费者入口构建，模拟错误可展示 request_id | — | — |
| M1-01 | M0-02 | 租户、成员、RLS | 同一连接交替双店，缺上下文及错误写入均被拒 | — | F17 |
| M1-02 | M1-01 | bcrypt、JWT、轮换、RBAC | 旧刷新凭证重放被拒，通用本人资源授权有单测，真实订单归属在 M6-01 验证 | — | — |
| M1-03 | M1-02、M0-04 | 登录切店和版本控制 | 撤权后旧响应不可见，旧请求不能覆盖新店 | — | — |
| M1-04 | M1-02 | 独立 Saver 迁移和连接池 | 运行角色无 DDL，固定图重启后读回同一线程，跨店被拒 | — | F13、F17 |
| M1-06 | M1-04 | 会话归属、消息、run 与短事务 | 短事务、单活、输入去重与模拟等待释放连接，固定图验证 T1/T2 崩溃恢复 | — | F08、F13 |
| M2-01 | M1-02 | 商品库存、合成种子、有界 SQL | 同店重复导入无增量，金额单位正确，无库存或异店商品拒绝 | — | — |
| M4-07 | M1-06、M2-01 | 单图规则导购与字段补丁 | 进程重启保留条件，旧目标补丁不能污染新目标，验证服务端断点恢复 | A01–A05、A16、A18 | — |
| M4-04 | M4-07、M1-03 | 消费者 SSE、卡片、历史快照 | 浏览器完成步骤 1–3 与切店，校验半包、原号重发和双标签页批次 | A06、A18、A20–A21 | F14a |
| M0-05 | M0-03 | 异步 Redis、SingleFlight、熔断 | 50 个同进程重叠请求只加载一次，取消后无残留 | — | F07 |
| M2-02 | M2-01 | Outbox 与 Kafka 消费 | 同事务写事件，暂停再恢复无事件缺口 | — | F10 |
| M2-03 | M2-02 | Inbox、jobs、Celery 与补偿 | 真实队列与两个测试目标验证版本幂等、写后崩溃、系统身份与补偿 | A23 | F11、F12 |
| M2-04 | M2-03、M0-05 | 商品版本与静态缓存 | 旧回填不能污染新键，涨价缺货立即生效 | — | F10、F12 |
| M3-01 | M2-01 | ES 型号与关键词召回 | 型号优先、硬条件回表、合法空集独立处理 | — | — |
| M3-02 | M2-03 | BGE-M3 与 Milvus | 真实 1024 维查询，超时退化，隔离实测 GPU 指标 | — | F04 |
| M3-03 | M3-01、M3-02 | 双路 RRF、按需 Neo4j、候选补查 | A07，普通搜索零图调用，兼容性无证据不承诺 | A07 | F05 |
| M3-04 | M3-03 | 知识切片、发布、引用 | 过期撤回立即不可引用，索引滞后时不推荐旧政策 | — | F20 |
| M3-06 | M2-04、M3-03 | 短时向量复用与候选缓存 | 验证索引缺口、真实双目标 Worker 恢复、向量复用与条件变化重检索 | A08、A19、A23 | F04、F07 |
| M4-01 | M1-06 | 模型网关、预算与费用账本 | 模拟主备超时，预留、未知费和重复结算分离 | A09、A22 | F01、F25 |
| M4-02 | M4-04、M4-01、M3-04 | 同一主图接入有限工具循环、模板和校验 | 最小工具集、固定路径和局部循环，禁止错误 ID 与无依据政策 | A10 | F02、F03、F17 |
| M4-05 | M3-06、M4-02 | 公开精确 FAQ 与授权隔离 | 公开重复命中跳过生成，跨店、撤回与私有问句禁用 | — | F20、F23a |
| M3-05 | M3-04、M3-06 | 检索评估与 GPU 资源保护 | 单路、双路与按需图谱对照。精排关闭仅验证回退，启用后加真实测试 | — | F06a、F21、F22，启用时加 F06b |
| M5-01 | M4-05、M3-05 | 商家端、发布进度与管理接口 | 商品版本冲突可见，发布失败保留旧版，运营看不到私聊 | — | — |
| M5-02 | M5-01、M0-03 | 平台端、Grafana、Langfuse | 三端构建，真实 Trace 与业务 Span 可关联，遥测丢失可见 | — | F15、F18 |
| M5-03 | M5-02 | 全局限额、租户公平性与保护 | 验证跨进程配额回收、总预算保护、流中撤权和租户公平性 | A24–A25 | F07、F08、F09、F16、F25 |
| M5-04 | M5-03 | P0 质量与成本报告 | 复验 P0 用例和第 9 节步骤 1–5，报告模拟与真实用量、三端和质量 | A01–A10、A16、A18–A25 | — |
| M6-01 | M5-04 | 购物车、本人订单、物流、商品关系维护 | A11，购物车按用户隔离且变更前核价，异主订单不可见，撤销关系立即生效 | A11 | F17 |
| M6-02 | M6-01 | 售后提案卡、决定接口、业务幂等 | 提案、原回执优先、并发改参、撤权与草稿失败分支 | A12–A14、A17、A25 | F13、F14b、F19 |
| M6-03 | M6-02 | 工单与人工交还 | A15，同工单只允许一人领取，接管后停止旧流和确认 | A15 | F24 |
| M7-01 | M6-03 | 全量回归和负载对照 | 全量业务回归与本阶段适用故障，F26 只记 pending，分列降级和真实成功 | A01–A25 | F01–F25 范围内必验子项，启用时加 F06b |
| M7-02 | M7-01 | 隔离还原和发布回退演练 | 独立目标完成 F26，还原与撤权复核，合并 M7-01 证据生成最终发布报告 | — | F26 |
| M8-01 | M7-02 | 可选的长期偏好和反馈 | 仅启用长期偏好时运行，核验授权、撤销、清理与备份恢复后的旧偏好阻断 | — | F23a，启用时加 F23b |
