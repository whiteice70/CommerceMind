#!/usr/bin/env python3
"""Task verification entry point for CommerceMind V2.6.1.

Runs the task's configured real test command, rejects zero-test collection,
failing subprocesses and skipped required tests, and writes redacted evidence
under .harness/runs/<run_id>/.

Exit codes: 0 = passed, 1 = assertion/test failure, 2 = missing mapping/args.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNS_DIR = ROOT / ".harness" / "runs"
FRONTEND_DIR = ROOT / "frontend"

TASK_SPECS: dict[str, dict] = {
    "M0-01": {
        "title": "FastAPI 工厂、live、doctor 与 verify",
        "tests": [
            "tests/unit/test_health.py",
            "tests/unit/test_doctor.py",
            "tests/unit/test_verify_contract.py",
        ],
        "min_tests": 10,
        "mode": "unit",
        "boundaries": [
            "真实执行 pytest 单元测试：应用工厂、/health/live、doctor 行为与 verify 合同",
            "未连接真实数据库、Redis、Kafka、LLM、浏览器或 GPU；这些由后续任务验收",
        ],
    },
    "M0-02": {
        "title": "异步数据库、迁移、测试栈隔离",
        "tests": [
            "tests/unit/test_health.py",
            "tests/unit/test_doctor.py",
            "tests/unit/test_verify_contract.py",
            "tests/unit/test_db_config.py",
            "tests/unit/test_readiness.py",
            "tests/integration/test_m0_02_database.py",
        ],
        "min_tests": 18,
        "mode": "unit+integration",
        "env": {"CMH_TEST_STACK": "1"},
        "boundaries": [
            "真实执行：pytest 单元测试 + 隔离 cmh_local PostgreSQL 测试栈（127.0.0.1:15432）空库 Alembic 升 head 与 ready 探针",
            "断库检查使用不可达本地端口模拟连接失败；未验证 Redis/Kafka/模型/浏览器",
        ],
    },
    "M0-04": {
        "title": "Vue 工作区与共享 HTTP 客户端",
        "runner": "frontend",
        "min_tests": 15,
        "mode": "frontend-unit+typecheck+build",
        "test_packages": [
            {
                "package": "@commercemind/http-client",
                "min_tests": 12,
                "junit": "junit-http-client.xml",
                "output": "vitest-http-client.txt",
            },
            {
                "package": "@commercemind/consumer",
                "min_tests": 3,
                "junit": "junit-consumer.xml",
                "output": "vitest-consumer.txt",
            },
        ],
        "typecheck_packages": ["@commercemind/http-client"],
        "build_package": "@commercemind/consumer",
        "build_artifact": "frontend/apps/consumer/dist/index.html",
        "boundaries": [
            "真实执行：pnpm 工作区安装的 Vitest 测试（共享 HTTP 客户端 12 项 + 消费者入口 3 项，jsdom）、TypeScript/vue-tsc 类型检查与 Vite 生产构建",
            "错误展示由 Axios 适配器模拟 503 响应驱动共享 HTTP 客户端规范化链路；未连接真实后端、真实浏览器或 SSE，真实接口联调由后续任务验收",
        ],
    },
    "M0-03": {
        "title": "错误响应、CI、OTLP 到业务 Span Writer",
        "runner": "fullstack",
        "mode": "unit+integration+frontend",
        "mode_desc": "pytest 单元/集成 + 隔离 PostgreSQL + 真实 OTel SDK/Collector/Span Writer 链路 + 前端 Vitest/类型检查/构建（CI 工作流等价命令）",
        "min_tests": 340,
        "backend_min_tests": 295,
        "frontend_min_tests": 48,
        "backend_timeout_seconds": 360,
        "tests": [
            "tests/unit/test_health.py",
            "tests/unit/test_doctor.py",
            "tests/unit/test_verify_contract.py",
            "tests/unit/test_db_config.py",
            "tests/unit/test_readiness.py",
            "tests/unit/test_tenant_context.py",
            "tests/unit/test_passwords.py",
            "tests/unit/test_tokens.py",
            "tests/unit/test_rbac.py",
            "tests/unit/test_authorization.py",
            "tests/unit/test_csrf.py",
            "tests/unit/test_checkpoint_config.py",
            "tests/unit/test_turns.py",
            "tests/unit/test_catalog.py",
            "tests/unit/test_guide_rules.py",
            "tests/unit/test_chat_stream.py",
            "tests/unit/test_error_responses.py",
            "tests/unit/test_observability.py",
            "tests/unit/test_ci_contract.py",
            "tests/integration/test_m0_02_database.py",
            "tests/integration/test_m1_03_auth_http.py",
            "tests/integration/test_m0_03_span_writer.py",
        ],
        "env": {"CMH_TEST_STACK": "1"},
        "test_packages": [
            {
                "package": "@commercemind/http-client",
                "min_tests": 12,
                "junit": "junit-http-client.xml",
                "output": "vitest-http-client.txt",
            },
            {
                "package": "@commercemind/consumer",
                "min_tests": 36,
                "junit": "junit-consumer.xml",
                "output": "vitest-consumer.txt",
            },
        ],
        "typecheck_packages": ["@commercemind/http-client"],
        "build_package": "@commercemind/consumer",
        "build_artifact": "frontend/apps/consumer/dist/index.html",
        "boundaries": [
            "真实执行：pytest 单元/集成 + 隔离 cmh_local PostgreSQL 临时库：统一 404/405/422/500 安全错误信封与 request_id；observe.spans 按月 RANGE 分区 + 默认分区、cm_span_writer 仅 SELECT/INSERT 且与 cm_app 隔离；真实 OTel SDK -> 临时 Collector 容器（仓库 config.yaml，otlphttp/span_writer）-> 独立 Span Writer 进程 -> PostgreSQL，以及 OTLP/HTTP protobuf 与 JSON、去重、权限拒绝恢复；Writer 队列有界、表锁/权限故障下业务 API 健康与认证正常、独立连接池/角色与业务池隔离；可选 API OTel 中间件 span 入库及 Collector 离线不阻塞请求；CI 工作流契约与等价后端/前端测试构建命令",
            "未漂移/部署 cm_dev：本轮不重启共享 cm_dev 容器、不应用 cm_dev 业务库迁移（0002–0006 仍仅在隔离库验证）；CI 工作流未在 GitHub 托管 runner 实际运行；完整 F15（Langfuse/Loki/Span 离线缓冲、告警与恢复计数）按计划留在 M5-02；未验证多进程/高并发长时间压测、真实 Langfuse Trace、真实模型费用 Span；collector 容器仅测试临时启动并删除",
        ],
    },
    "M0-05": {
        "title": "异步 Redis、SingleFlight、熔断",
        "tests": [
            "tests/unit/test_health.py",
            "tests/unit/test_doctor.py",
            "tests/unit/test_verify_contract.py",
            "tests/unit/test_db_config.py",
            "tests/unit/test_readiness.py",
            "tests/unit/test_tenant_context.py",
            "tests/unit/test_passwords.py",
            "tests/unit/test_tokens.py",
            "tests/unit/test_rbac.py",
            "tests/unit/test_authorization.py",
            "tests/unit/test_csrf.py",
            "tests/unit/test_checkpoint_config.py",
            "tests/unit/test_turns.py",
            "tests/unit/test_catalog.py",
            "tests/unit/test_guide_rules.py",
            "tests/unit/test_chat_stream.py",
            "tests/unit/test_error_responses.py",
            "tests/unit/test_observability.py",
            "tests/unit/test_ci_contract.py",
            "tests/unit/test_cache.py",
            "tests/integration/test_m0_02_database.py",
            "tests/integration/test_m0_03_span_writer.py",
            "tests/integration/test_m0_05_redis_cache.py",
            "tests/integration/test_m1_01_tenants_rls.py",
            "tests/integration/test_m1_02_auth_rotation.py",
            "tests/integration/test_m1_03_auth_http.py",
            "tests/integration/test_m1_04_checkpoint_saver.py",
            "tests/integration/test_m1_06_turns.py",
            "tests/integration/test_m2_01_catalog.py",
            "tests/integration/test_m4_04_chat_sse.py",
            "tests/integration/test_m4_07_guide_graph.py",
        ],
        "min_tests": 350,
        "mode": "unit+integration",
        "env": {"CMH_TEST_STACK": "1", "CMH_TEST_REDIS": "1"},
        "boundaries": [
            "真实执行：pytest 单元/集成 + 隔离 cmh_local Redis 缓存（127.0.0.1:16379，requirepass）+ PostgreSQL 临时库：异步 Redis 客户端、带环境/租户/类型/版本与规范化哈希的缓存键；SingleFlight 合并 50 个同进程重叠请求仅回源一次，取消单个等待者不影响其他等待者，全部取消后共享加载被取消且注册表/任务无残留；熔断 closed→open→half_open 单探测→closed 与过期许可忽略；命中率 HIT/(HIT+MISS) 及 ERROR/BYPASS/COALESCED 分列、零分母 N/A；回源并发预算与队列超时；真实 Redis TTL 与哈希键；协议代理切断 Redis 后 50 并发同键合并回源、权限逐请求核主库、熔断开启后零新连接、回源并发受限、恢复后探测预热并恢复缓存命中",
            "F07 本轮覆盖通用异步缓存层与通用 Redis 故障域；商品静态详情/搜索候选/FAQ 业务接入、缓存失效与版本就绪规则由 M2-04/M3-06/M4-05 验收；未验证 Redis 集群/主从高可用、跨进程 SingleFlight 或长时间压力；未修改共享 cm_dev 容器/数据",
        ],
    },
    "M1-01": {
        "title": "租户、成员、RLS",
        "tests": [
            "tests/unit/test_health.py",
            "tests/unit/test_doctor.py",
            "tests/unit/test_verify_contract.py",
            "tests/unit/test_db_config.py",
            "tests/unit/test_readiness.py",
            "tests/unit/test_tenant_context.py",
            "tests/integration/test_m0_02_database.py",
            "tests/integration/test_m1_01_tenants_rls.py",
        ],
        "min_tests": 34,
        "mode": "unit+integration",
        "env": {"CMH_TEST_STACK": "1"},
        "boundaries": [
            "真实执行：pytest 单元测试 + 隔离 cmh_local PostgreSQL（127.0.0.1:15432）新建临时库 Alembic 升 head、cm_app 强制 RLS、同一连接双店交替与 F17 安全事件落库",
            "F17 仅验证数据库事务租户上下文与成员/安全事件路径；模型、缓存、检索与订单层跨店隔离由后续任务验收；未验证真实浏览器/SSE",
        ],
    },
    "M1-02": {
        "title": "bcrypt、JWT、轮换、RBAC",
        "tests": [
            "tests/unit/test_health.py",
            "tests/unit/test_doctor.py",
            "tests/unit/test_verify_contract.py",
            "tests/unit/test_db_config.py",
            "tests/unit/test_readiness.py",
            "tests/unit/test_tenant_context.py",
            "tests/unit/test_passwords.py",
            "tests/unit/test_tokens.py",
            "tests/unit/test_rbac.py",
            "tests/unit/test_authorization.py",
            "tests/integration/test_m0_02_database.py",
            "tests/integration/test_m1_01_tenants_rls.py",
            "tests/integration/test_m1_02_auth_rotation.py",
        ],
        "min_tests": 100,
        "mode": "unit+integration",
        "env": {"CMH_TEST_STACK": "1"},
        "boundaries": [
            "真实执行：pytest 单元测试 + 隔离 cmh_local PostgreSQL 临时库迁移、bcrypt 登录查询、JWT 签发与校验、刷新令牌轮换/旧凭证重放撤销会话、登出与成员角色/归属失效",
            "通用本人资源授权以 OwnedResource 与单测覆盖；真实订单归属与订单接口由 M6-01 验证；登录/切店 HTTP 接口、Cookie/CSRF 与浏览器流程由 M1-03 实现并验收",
        ],
    },
    "M1-03": {
        "title": "登录切店和版本控制",
        "runner": "fullstack",
        "mode": "unit+integration+frontend",
        "mode_desc": "pytest 后端测试 + 前端 Vitest/类型检查/生产构建（HttpOnly Cookie、Origin/CSRF、切店版本与旧响应抑制）",
        "min_tests": 134,
        "backend_min_tests": 110,
        "frontend_min_tests": 18,
        "tests": [
            "tests/unit/test_health.py",
            "tests/unit/test_doctor.py",
            "tests/unit/test_verify_contract.py",
            "tests/unit/test_db_config.py",
            "tests/unit/test_readiness.py",
            "tests/unit/test_tenant_context.py",
            "tests/unit/test_passwords.py",
            "tests/unit/test_tokens.py",
            "tests/unit/test_rbac.py",
            "tests/unit/test_authorization.py",
            "tests/unit/test_csrf.py",
            "tests/integration/test_m0_02_database.py",
            "tests/integration/test_m1_01_tenants_rls.py",
            "tests/integration/test_m1_02_auth_rotation.py",
            "tests/integration/test_m1_03_auth_http.py",
        ],
        "env": {"CMH_TEST_STACK": "1"},
        "test_packages": [
            {
                "package": "@commercemind/http-client",
                "min_tests": 12,
                "junit": "junit-http-client.xml",
                "output": "vitest-http-client.txt",
            },
            {
                "package": "@commercemind/consumer",
                "min_tests": 8,
                "junit": "junit-consumer.xml",
                "output": "vitest-consumer.txt",
            },
        ],
        "typecheck_packages": ["@commercemind/http-client"],
        "build_package": "@commercemind/consumer",
        "build_artifact": "frontend/apps/consumer/dist/index.html",
        "boundaries": [
            "真实执行：pytest 单元/集成 + 隔离 cmh_local PostgreSQL HTTP 层（登录选店、HttpOnly/Secure/SameSite Cookie、Origin/CSRF、刷新重放、切店版本、登出与撤权）+ Vitest 前端认证 store（旧响应/旧错误丢弃）与消费者生产构建",
            "Cookie 流程使用 FastAPI TestClient（HTTPS 基址）验证属性与行为；未运行真实浏览器/端到端点击；业务 SSE、订单归属与检索仍由 M4-04/M6-01 等后续任务验收",
        ],
    },
    "M1-04": {
        "title": "独立 Saver 迁移和连接池",
        "tests": [
            "tests/unit/test_health.py",
            "tests/unit/test_doctor.py",
            "tests/unit/test_verify_contract.py",
            "tests/unit/test_db_config.py",
            "tests/unit/test_readiness.py",
            "tests/unit/test_tenant_context.py",
            "tests/unit/test_passwords.py",
            "tests/unit/test_tokens.py",
            "tests/unit/test_rbac.py",
            "tests/unit/test_authorization.py",
            "tests/unit/test_csrf.py",
            "tests/unit/test_checkpoint_config.py",
            "tests/integration/test_m0_02_database.py",
            "tests/integration/test_m1_01_tenants_rls.py",
            "tests/integration/test_m1_02_auth_rotation.py",
            "tests/integration/test_m1_03_auth_http.py",
            "tests/integration/test_m1_04_checkpoint_saver.py",
        ],
        "min_tests": 150,
        "mode": "unit+integration",
        "env": {"CMH_TEST_STACK": "1"},
        "boundaries": [
            "真实执行：pytest 单元测试 + 隔离 cmh_local PostgreSQL 临时检查点库：独立迁移角色执行 AsyncPostgresSaver.setup() 并显式授权，运行角色读写成对 Saver 表有效、DDL 被拒；psycopg 异步池 1-4 上限、autocommit=True、dict_row；固定图跨进程重启后读回同一租户线程；跨店与缺失租户上下文被拒并落库安全事件",
            "F13 以撤销运行角色写权限模拟断点保存失败，验证旧断点保持、未提交状态不可见、恢复后从上一提交点单写推进；T1/T2 业务事务恢复与草稿激活在 M1-06/M6-02 验收；未修改 cm_dev 业务库",
        ],
    },
    "M1-06": {
        "title": "会话归属、消息、run 与短事务",
        "tests": [
            "tests/unit/test_health.py",
            "tests/unit/test_doctor.py",
            "tests/unit/test_verify_contract.py",
            "tests/unit/test_db_config.py",
            "tests/unit/test_readiness.py",
            "tests/unit/test_tenant_context.py",
            "tests/unit/test_passwords.py",
            "tests/unit/test_tokens.py",
            "tests/unit/test_rbac.py",
            "tests/unit/test_authorization.py",
            "tests/unit/test_csrf.py",
            "tests/unit/test_checkpoint_config.py",
            "tests/unit/test_turns.py",
            "tests/integration/test_m0_02_database.py",
            "tests/integration/test_m1_01_tenants_rls.py",
            "tests/integration/test_m1_02_auth_rotation.py",
            "tests/integration/test_m1_03_auth_http.py",
            "tests/integration/test_m1_04_checkpoint_saver.py",
            "tests/integration/test_m1_06_turns.py",
        ],
        "min_tests": 205,
        "mode": "unit+integration",
        "env": {"CMH_TEST_STACK": "1"},
        "boundaries": [
            "真实执行：pytest 单元测试 + 隔离 cmh_local PostgreSQL 临时业务库（Alembic head，agent 会话/消息/run/批次强制 RLS）与临时检查点库：会话归属与跨租户/同租户异用户不可见、服务端 thread_id；T1/T2 短事务、单活忙拒、client_message_id+摘要去重与完成重放；单连接池下模拟图等待期间业务连接 checkedout=0；固定图在 T1 后/T2 前崩溃恢复仅补一次 T2、旧执行者版本被围栏、无最终断点标记 RECONCILING 并阻断线程",
            "F13 以撤销检查点写权限验证未提交结果不可见且线程停止推进；F08 验证业务池耗尽时有界超时、无无限排队并可恢复；低优先请求限流/暂停非关键后台任务在 M5-03 验收；HTTP/SSE/真实浏览器与草稿/回执分支分别在 M4-04/M6-02 验收",
        ],
    },
    "M2-01": {
        "title": "商品库存、合成种子、有界 SQL",
        "tests": [
            "tests/unit/test_health.py",
            "tests/unit/test_doctor.py",
            "tests/unit/test_verify_contract.py",
            "tests/unit/test_db_config.py",
            "tests/unit/test_readiness.py",
            "tests/unit/test_tenant_context.py",
            "tests/unit/test_passwords.py",
            "tests/unit/test_tokens.py",
            "tests/unit/test_rbac.py",
            "tests/unit/test_authorization.py",
            "tests/unit/test_csrf.py",
            "tests/unit/test_checkpoint_config.py",
            "tests/unit/test_turns.py",
            "tests/unit/test_catalog.py",
            "tests/integration/test_m0_02_database.py",
            "tests/integration/test_m1_01_tenants_rls.py",
            "tests/integration/test_m1_02_auth_rotation.py",
            "tests/integration/test_m1_03_auth_http.py",
            "tests/integration/test_m1_04_checkpoint_saver.py",
            "tests/integration/test_m1_06_turns.py",
            "tests/integration/test_m2_01_catalog.py",
        ],
        "min_tests": 280,
        "mode": "unit+integration",
        "env": {"CMH_TEST_STACK": "1"},
        "boundaries": [
            "真实执行：pytest 单元测试 + 隔离 cmh_local PostgreSQL 临时业务库（Alembic head）：catalog.products/inventory 强制 RLS；商品导入按租户 SKU 幂等（重复导入零增量且版本不变，变更才递增版本），运营/租户管理员可导入而消费者被拒；元转分严格整数转换、金额整数分 + 大写币种入库；有界 SQL 参数化 + 硬条件 + LIMIT<=50 + 1s statement_timeout，库存/停用/异店商品被拒或过滤；scripts/seed.py --dataset smoke 首次/重复导入幂等且不输出密码",
            "未实现 HTTP/商家端管理接口、全文/向量检索、Redis 缓存与 Outbox（M2-02/M2-04/M3/M5）；require_purchasable_product 是购买可售校验，不扣减库存；购物车/订单与真实库存占用由 M6-01 验收",
        ],
    },
    "M3-03": {
        "title": "双路 RRF、按需 Neo4j、候选补查",
        "tests": [
            "tests/unit/test_health.py",
            "tests/unit/test_doctor.py",
            "tests/unit/test_verify_contract.py",
            "tests/unit/test_db_config.py",
            "tests/unit/test_readiness.py",
            "tests/unit/test_tenant_context.py",
            "tests/unit/test_passwords.py",
            "tests/unit/test_tokens.py",
            "tests/unit/test_rbac.py",
            "tests/unit/test_authorization.py",
            "tests/unit/test_csrf.py",
            "tests/unit/test_checkpoint_config.py",
            "tests/unit/test_turns.py",
            "tests/unit/test_catalog.py",
            "tests/unit/test_guide_rules.py",
            "tests/unit/test_chat_stream.py",
            "tests/unit/test_error_responses.py",
            "tests/unit/test_observability.py",
            "tests/unit/test_ci_contract.py",
            "tests/unit/test_cache.py",
            "tests/unit/test_outbox.py",
            "tests/unit/test_workers.py",
            "tests/unit/test_product_cache.py",
            "tests/unit/test_search.py",
            "tests/unit/test_model_gateway.py",
            "tests/unit/test_rag.py",
            "tests/unit/test_hybrid_retrieval.py",
            "tests/integration/test_m0_02_database.py",
            "tests/integration/test_m1_01_tenants_rls.py",
            "tests/integration/test_m1_02_auth_rotation.py",
            "tests/integration/test_m1_03_auth_http.py",
            "tests/integration/test_m1_04_checkpoint_saver.py",
            "tests/integration/test_m1_06_turns.py",
            "tests/integration/test_m2_01_catalog.py",
            "tests/integration/test_m2_02_outbox_kafka.py",
            "tests/integration/test_m2_03_workers.py",
            "tests/integration/test_m2_04_product_static_cache.py",
            "tests/integration/test_m3_01_es_recall.py",
            "tests/integration/test_m4_01_model_gateway.py",
            "tests/integration/test_m3_02_bge_real.py",
            "tests/integration/test_m3_02_milvus_real.py",
            "tests/integration/test_m3_03_hybrid_real.py",
        ],
        "min_tests": 415,
        "timeout_seconds": 600,
        "mode": "unit+integration",
        "env": {
            "CMH_TEST_STACK": "1", "CMH_TEST_REDIS": "1", "CMH_TEST_KAFKA": "1",
            "CMH_TEST_ES": "1", "CMH_TEST_MILVUS": "1", "CMH_TEST_GRAPH": "1",
            "CM_MODEL_PYTHON": "D:/conda3/envs/machine_learn/python.exe",
        },
        "boundaries": [
            "真实执行：pytest 单元/集成；隔离 cmh_local PostgreSQL（Alembic head）、真实 Elasticsearch、真实 Milvus 2.6.27、真实 Neo4j 5.26（127.0.0.1:17687，节点按租户参数隔离，测试后清理）、真实 BGE-M3 GPU 服务。验证双路 RRF 1/(60+rank) 及同分精确型号优先再稳定 SKU；单路保持原序，双路失效走有界 SQL 并标记 degraded/exhaustive=False；候选≤30 批量回表核验价格、库存、可见性、规格、版本，最多返回5；价格下降导致索引漏召由有界 SQL 补查并标记 supplemented；普通搜索 Neo4j 调用计数为0，仅显式兼容性请求在候选可见性核验后按需查图，最多两跳，仅接受本租户 approved=true 关系，图谱断开/无证据/未审核返回 UNKNOWN 且不承诺兼容。",
            "未实现：M3-04 知识切片/发布/引用与 F20；M3-06 向量复用/候选缓存/真实双目标 Worker 恢复；真实精排默认关闭；本轮只读融合服务未接入聊天工具主图（M4-02）；未做大规模检索质量评估（M3-05）或负载压测；共享 cm_dev 未改动。",
        ],
    },
    "M3-04": {
        "title": "知识切片、发布、引用",
        "tests": [
            "tests/unit/test_health.py",
            "tests/unit/test_doctor.py",
            "tests/unit/test_verify_contract.py",
            "tests/unit/test_db_config.py",
            "tests/unit/test_readiness.py",
            "tests/unit/test_tenant_context.py",
            "tests/unit/test_passwords.py",
            "tests/unit/test_tokens.py",
            "tests/unit/test_rbac.py",
            "tests/unit/test_authorization.py",
            "tests/unit/test_csrf.py",
            "tests/unit/test_checkpoint_config.py",
            "tests/unit/test_turns.py",
            "tests/unit/test_catalog.py",
            "tests/unit/test_guide_rules.py",
            "tests/unit/test_chat_stream.py",
            "tests/unit/test_error_responses.py",
            "tests/unit/test_observability.py",
            "tests/unit/test_ci_contract.py",
            "tests/unit/test_cache.py",
            "tests/unit/test_outbox.py",
            "tests/unit/test_workers.py",
            "tests/unit/test_product_cache.py",
            "tests/unit/test_search.py",
            "tests/unit/test_model_gateway.py",
            "tests/unit/test_rag.py",
            "tests/unit/test_hybrid_retrieval.py",
            "tests/unit/test_knowledge.py",
            "tests/integration/test_m0_02_database.py",
            "tests/integration/test_m1_01_tenants_rls.py",
            "tests/integration/test_m1_02_auth_rotation.py",
            "tests/integration/test_m1_03_auth_http.py",
            "tests/integration/test_m1_04_checkpoint_saver.py",
            "tests/integration/test_m1_06_turns.py",
            "tests/integration/test_m2_01_catalog.py",
            "tests/integration/test_m2_02_outbox_kafka.py",
            "tests/integration/test_m2_03_workers.py",
            "tests/integration/test_m2_04_product_static_cache.py",
            "tests/integration/test_m3_01_es_recall.py",
            "tests/integration/test_m4_01_model_gateway.py",
            "tests/integration/test_m3_02_bge_real.py",
            "tests/integration/test_m3_02_milvus_real.py",
            "tests/integration/test_m3_03_hybrid_real.py",
            "tests/integration/test_m3_04_knowledge_real.py",
        ],
        "min_tests": 425,
        "timeout_seconds": 900,
        "mode": "unit+integration",
        "env": {
            "CMH_TEST_STACK": "1", "CMH_TEST_REDIS": "1", "CMH_TEST_KAFKA": "1",
            "CMH_TEST_ES": "1", "CMH_TEST_MILVUS": "1", "CMH_TEST_GRAPH": "1",
            "CM_MODEL_PYTHON": "D:/conda3/envs/machine_learn/python.exe",
        },
        "boundaries": [
            "真实执行：pytest 单元/集成；隔离 cmh_local PostgreSQL（Alembic head，knowledge 表强制 RLS）、真实 MinIO（cm-documents 受限账号 SigV4 原始文档读写）、真实 Elasticsearch 知识严格索引、真实 Milvus 2.6.27 独立知识集合、真实 BGE-M3 GPU 服务及既有真实检索回归。验证标题/页码感知切片（≤450 估计 token、60 重叠、嵌入输入含标题且≤512）、发布写入不可变版本/切片/Outbox 事件/双目标作业并返回版本与作业号、operator/tenant_admin 限权、consumer 禁止发布；双路按 chunk_id RRF 后逐条回表核验租户、当前版本、生效窗口、适用范围与权限，公开/内部可见性与撤权零外部调用；有界 SQL 补查与三路降级标记；无有效证据返回显式转人工；F20 过期与撤回在索引未同步时立即不可引用，新版本索引滞后时 SQL 补查返回当前版，新索引发布后引用正确版本。",
            "未实现：M3-06 真实双目标 Worker 恢复与向量/候选缓存；M4-05 公开精确 FAQ 缓存与私有问句禁用；M4-02 聊天主图接入与引用结果校验；M3-05 检索质量评估与压测；知识文档仅支持 UTF-8 文本/Markdown，未解析 PDF/Office 原件；知识索引写入为显式调用，未接入常驻 Kafka 消费者；共享 cm_dev 未改动。",
        ],
    },
    "M3-06": {
        "title": "短时向量复用与候选缓存",
        "tests": [
            "tests/unit/test_health.py",
            "tests/unit/test_doctor.py",
            "tests/unit/test_verify_contract.py",
            "tests/unit/test_db_config.py",
            "tests/unit/test_readiness.py",
            "tests/unit/test_tenant_context.py",
            "tests/unit/test_passwords.py",
            "tests/unit/test_tokens.py",
            "tests/unit/test_rbac.py",
            "tests/unit/test_authorization.py",
            "tests/unit/test_csrf.py",
            "tests/unit/test_checkpoint_config.py",
            "tests/unit/test_turns.py",
            "tests/unit/test_catalog.py",
            "tests/unit/test_guide_rules.py",
            "tests/unit/test_chat_stream.py",
            "tests/unit/test_error_responses.py",
            "tests/unit/test_observability.py",
            "tests/unit/test_ci_contract.py",
            "tests/unit/test_cache.py",
            "tests/unit/test_outbox.py",
            "tests/unit/test_workers.py",
            "tests/unit/test_product_cache.py",
            "tests/unit/test_search.py",
            "tests/unit/test_model_gateway.py",
            "tests/unit/test_rag.py",
            "tests/unit/test_hybrid_retrieval.py",
            "tests/unit/test_knowledge.py",
            "tests/unit/test_retrieval_cache.py",
            "tests/integration/test_m0_02_database.py",
            "tests/integration/test_m1_01_tenants_rls.py",
            "tests/integration/test_m1_02_auth_rotation.py",
            "tests/integration/test_m1_03_auth_http.py",
            "tests/integration/test_m1_04_checkpoint_saver.py",
            "tests/integration/test_m1_06_turns.py",
            "tests/integration/test_m2_01_catalog.py",
            "tests/integration/test_m2_02_outbox_kafka.py",
            "tests/integration/test_m2_03_workers.py",
            "tests/integration/test_m2_04_product_static_cache.py",
            "tests/integration/test_m3_01_es_recall.py",
            "tests/integration/test_m4_01_model_gateway.py",
            "tests/integration/test_m3_02_bge_real.py",
            "tests/integration/test_m3_02_milvus_real.py",
            "tests/integration/test_m3_03_hybrid_real.py",
            "tests/integration/test_m3_04_knowledge_real.py",
            "tests/integration/test_m3_06_cache_vector_real.py",
        ],
        "min_tests": 435,
        "timeout_seconds": 1200,
        "mode": "unit+integration",
        "env": {
            "CMH_TEST_STACK": "1", "CMH_TEST_REDIS": "1", "CMH_TEST_KAFKA": "1",
            "CMH_TEST_ES": "1", "CMH_TEST_MILVUS": "1", "CMH_TEST_GRAPH": "1",
            "CM_MODEL_PYTHON": "D:/conda3/envs/machine_learn/python.exe",
        },
        "boundaries": [
            "真实执行：pytest 单元/集成；隔离 cmh_local PostgreSQL（Alembic head，新增 catalog.scope_versions/scope_changes 强制 RLS）、真实 Redis、真实 Elasticsearch、真实 Milvus、真实 BGE-M3 GPU、真实 Celery Worker 与 Redis Broker。验证 A08 同语义改预算复用同进程会话向量（≤256 会话/10 分钟/模型与预处理版本分键/敏感旁路/切店撤权不复用）并重新召回，改语义重新向量化，候选缓存键含查询硬条件、授权范围、目录/目标连续版本与索引代次；A19 目录范围版本 13 缺口时 search_docs 连续进度停 12、vector 目标因降价无需更新推进 14，缺口期间绕过共享缓存、有界补查并标记 coverage_complete=False、不回填空集或残缺结果，补齐后候选缓存 MISS→HIT 且 TTL≤180；A23 真实 ES/Milvus 双目标 Worker：写后崩溃重启补记/旧版本死信 StaleVersion/新版本两目标最终一致/旧重试不能覆盖新版；F04 检索层（真实 ES/Milvus/GPU）Embedding 中断跳过向量、暂停、小批探测恢复并复用向量；F07 真实 Redis 代理切断后同键并发合并限量回源、每请求主库鉴权、熔断后旁路、恢复后半开预热命中。",
            "未实现/边界：M4-05 公开精确 FAQ 缓存与私有问句禁用；M4-02 聊天主图接入工具循环与引用校验；M3-05 检索质量评估、Reranker 与 GPU 资源保护压测；知识索引常驻消费者与知识双目标真实 Worker 恢复不在本轮；A23 真实 Worker 仅验证商品双目标，未验证真实网络分区下的跨节点恢复；F04 未实际耗尽 GPU 显存；共享 cm_dev 未改动。",
        ],
    },
    "M4-02": {
        "title": "同一主图接入有限工具循环、模板和校验",
        "tests": [
            "tests/unit/test_health.py",
            "tests/unit/test_doctor.py",
            "tests/unit/test_verify_contract.py",
            "tests/unit/test_db_config.py",
            "tests/unit/test_readiness.py",
            "tests/unit/test_tenant_context.py",
            "tests/unit/test_passwords.py",
            "tests/unit/test_tokens.py",
            "tests/unit/test_rbac.py",
            "tests/unit/test_authorization.py",
            "tests/unit/test_csrf.py",
            "tests/unit/test_checkpoint_config.py",
            "tests/unit/test_turns.py",
            "tests/unit/test_catalog.py",
            "tests/unit/test_guide_rules.py",
            "tests/unit/test_chat_stream.py",
            "tests/unit/test_error_responses.py",
            "tests/unit/test_observability.py",
            "tests/unit/test_ci_contract.py",
            "tests/unit/test_cache.py",
            "tests/unit/test_outbox.py",
            "tests/unit/test_workers.py",
            "tests/unit/test_product_cache.py",
            "tests/unit/test_search.py",
            "tests/unit/test_model_gateway.py",
            "tests/unit/test_rag.py",
            "tests/unit/test_hybrid_retrieval.py",
            "tests/unit/test_knowledge.py",
            "tests/unit/test_retrieval_cache.py",
            "tests/unit/test_tool_loop.py",
            "tests/integration/test_m0_02_database.py",
            "tests/integration/test_m1_01_tenants_rls.py",
            "tests/integration/test_m1_02_auth_rotation.py",
            "tests/integration/test_m1_03_auth_http.py",
            "tests/integration/test_m1_04_checkpoint_saver.py",
            "tests/integration/test_m1_06_turns.py",
            "tests/integration/test_m2_01_catalog.py",
            "tests/integration/test_m2_02_outbox_kafka.py",
            "tests/integration/test_m2_03_workers.py",
            "tests/integration/test_m2_04_product_static_cache.py",
            "tests/integration/test_m3_01_es_recall.py",
            "tests/integration/test_m4_01_model_gateway.py",
            "tests/integration/test_m3_02_bge_real.py",
            "tests/integration/test_m3_02_milvus_real.py",
            "tests/integration/test_m3_03_hybrid_real.py",
            "tests/integration/test_m3_04_knowledge_real.py",
            "tests/integration/test_m3_06_cache_vector_real.py",
            "tests/integration/test_m4_02_tool_loop_real.py",
            "tests/integration/test_m4_07_guide_graph.py",
            "tests/integration/test_m4_04_chat_sse.py",
        ],
        "min_tests": 455,
        "timeout_seconds": 1500,
        "mode": "unit+integration",
        "env": {
            "CMH_TEST_STACK": "1", "CMH_TEST_REDIS": "1", "CMH_TEST_KAFKA": "1",
            "CMH_TEST_ES": "1", "CMH_TEST_MILVUS": "1", "CMH_TEST_GRAPH": "1",
            "CM_MODEL_PYTHON": "D:/conda3/envs/machine_learn/python.exe",
        },
        "boundaries": [
            "真实执行：pytest 单元/集成；隔离 cmh_local PostgreSQL（Alembic head）、真实模型账本/预留结算、真实商品库与真实同一向导主图（build_guide_graph）。验证主图分流：确定性规则补丁/参考批次沿用固定路径，复杂推荐/兼容/对比、未识别请求与政策问题进入同一主图的受限工具循环；工具集仅 search_products、check_compatibility、search_knowledge，Pydantic extra=forbid 参数校验，模型参数只能保持/收窄当前硬条件（预算/内存/品类/库存）不能扩大；模型输出严格协议（call_tool/final/clarify）单次有限修复；同工具同参重复调用立即终止；候选 ID/引用只能来自本轮工具观测，虚构 SKU 与模型编造价格被剔除，价格/库存/标题由服务端权威字段渲染，政策引用逐一回表核验适用品类/生效期后才以审核原文模板引用，否则显式转人工；模型调用/检索调用/ReAct 步数/Token/35s 截止与 ModelGateway 预算上限，超过预算在发出额外模型请求前停止并回退已核验模板；全部模型断开/格式损坏/重复工具/越权工具/参数扩大均降级为可信模板或规则提取+商品模板，卡片来自真实测试 SKU；缺失租户上下文在模型调用前终止并写安全事件，异店候选/引用触发安全事件并立即终止且不进入模型上下文或响应。",
            "未实现/边界：真实付费模型供应商适配器未接入，模型模式保持 fixture（模拟 provider 经真实账本扣费/结算），真实供应商耗时/费用/真实效果未验收；M4-05 公开精确 FAQ 缓存、撤销/私有问句隔离与 F23a 未实现；M4-02 仅接入商品/兼容/知识三类只读工具，订单/售后/写操作工具归后续任务；工具循环节点在单图节点内局部循环（不新增 Supervisor/外部调度器）；未验证真实高并发/长对话压测；共享 cm_dev 未改动。",
        ],
    },
    "M4-05": {
        "title": "公开精确 FAQ 与授权隔离",
        "tests": [
            "tests/unit/test_health.py",
            "tests/unit/test_doctor.py",
            "tests/unit/test_verify_contract.py",
            "tests/unit/test_db_config.py",
            "tests/unit/test_readiness.py",
            "tests/unit/test_tenant_context.py",
            "tests/unit/test_passwords.py",
            "tests/unit/test_tokens.py",
            "tests/unit/test_rbac.py",
            "tests/unit/test_authorization.py",
            "tests/unit/test_csrf.py",
            "tests/unit/test_checkpoint_config.py",
            "tests/unit/test_turns.py",
            "tests/unit/test_catalog.py",
            "tests/unit/test_guide_rules.py",
            "tests/unit/test_chat_stream.py",
            "tests/unit/test_error_responses.py",
            "tests/unit/test_observability.py",
            "tests/unit/test_ci_contract.py",
            "tests/unit/test_cache.py",
            "tests/unit/test_outbox.py",
            "tests/unit/test_workers.py",
            "tests/unit/test_product_cache.py",
            "tests/unit/test_search.py",
            "tests/unit/test_model_gateway.py",
            "tests/unit/test_rag.py",
            "tests/unit/test_hybrid_retrieval.py",
            "tests/unit/test_knowledge.py",
            "tests/unit/test_retrieval_cache.py",
            "tests/unit/test_tool_loop.py",
            "tests/unit/test_public_faq.py",
            "tests/integration/test_m0_02_database.py",
            "tests/integration/test_m1_01_tenants_rls.py",
            "tests/integration/test_m1_02_auth_rotation.py",
            "tests/integration/test_m1_03_auth_http.py",
            "tests/integration/test_m1_04_checkpoint_saver.py",
            "tests/integration/test_m1_06_turns.py",
            "tests/integration/test_m2_01_catalog.py",
            "tests/integration/test_m2_02_outbox_kafka.py",
            "tests/integration/test_m2_03_workers.py",
            "tests/integration/test_m2_04_product_static_cache.py",
            "tests/integration/test_m3_01_es_recall.py",
            "tests/integration/test_m4_01_model_gateway.py",
            "tests/integration/test_m3_02_bge_real.py",
            "tests/integration/test_m3_02_milvus_real.py",
            "tests/integration/test_m3_03_hybrid_real.py",
            "tests/integration/test_m3_04_knowledge_real.py",
            "tests/integration/test_m3_06_cache_vector_real.py",
            "tests/integration/test_m4_02_tool_loop_real.py",
            "tests/integration/test_m4_07_guide_graph.py",
            "tests/integration/test_m4_04_chat_sse.py",
            "tests/integration/test_m4_05_public_faq_real.py",
        ],
        "min_tests": 468,
        "timeout_seconds": 1600,
        "mode": "unit+integration",
        "env": {
            "CMH_TEST_STACK": "1", "CMH_TEST_REDIS": "1", "CMH_TEST_KAFKA": "1",
            "CMH_TEST_ES": "1", "CMH_TEST_MILVUS": "1", "CMH_TEST_GRAPH": "1",
            "CM_MODEL_PYTHON": "D:/conda3/envs/machine_learn/python.exe",
        },
        "boundaries": [
            "真实执行：pytest 单元/集成；隔离 cmh_local PostgreSQL（Alembic head，新增 knowledge.faq_entries 强制 RLS）、真实 MinIO（公开政策原件）、真实 Redis 公开 FAQ 缓存、真实商品库与同一主图（fixture 模拟 provider 经真实账本）。验证审核公开 FAQ 精确匹配（NFKC/大小写/空白/标点规范化），命中后跳过模型生成与双路检索（provider 调用 0、model.reservations 0），重复同问命中 Redis（键含环境/租户/范围/语言/文档与政策版本，值仅存不可变引用摘要、不含原文），缓存 TTL≤600 且不超过政策剩余有效期；每次请求先主库核成员与范围，缓存命中也回表重验当前版本/生效窗/可见性；跨店无 FAQ、不生成他店缓存键、无泄露；撤回/过期/新版本后旧缓存永不复用，新版本返回新内容；含手机号/订单号/私有信息问句在发布时拒绝、查询时旁路共享 FAQ 与缓存；外部用户与 operator 仅可用 public FAQ，internal 文档不进入 FAQ；无模型客户端时主图仍可从审核 FAQ 返回政策。F23a：ENABLE_LONG_MEMORY=0 默认关闭，legacy/重放上下文和请求中的长期偏好字段（含已撤销偏好）在进入提示词、购物条件、排序、状态与共享 FAQ 缓存/答案前丢弃，当前明确输入（旧显式品类/预算 + 本轮内存条件）仍生效，排序仅按显式硬条件过滤；撤权成员读取 FAQ 被拒。",
            "未实现/边界：公开 FAQ 仅支持与知识文档版本绑定的精确问题，不支持语义相似 FAQ（ENABLE_SEMANTIC_FAQ=0 且配置为 1 时拒绝启动）；FAQ 答案模板只引用单个关联 chunk 的审核原文；真实模型供应商与付费调用未接入；长期偏好真实存取、撤销清理与 F23b 属 M8-01（本轮 F23b 不适用，未计为通过）；M3-05 检索质量评估/Reranker/GPU 保护未实现；共享 cm_dev 未改动。",
        ],
    },
    "M3-05": {
        "title": "检索评估与 GPU 资源保护",
        "tests": [
            "tests/unit/test_health.py",
            "tests/unit/test_doctor.py",
            "tests/unit/test_verify_contract.py",
            "tests/unit/test_db_config.py",
            "tests/unit/test_readiness.py",
            "tests/unit/test_tenant_context.py",
            "tests/unit/test_passwords.py",
            "tests/unit/test_tokens.py",
            "tests/unit/test_rbac.py",
            "tests/unit/test_authorization.py",
            "tests/unit/test_csrf.py",
            "tests/unit/test_checkpoint_config.py",
            "tests/unit/test_turns.py",
            "tests/unit/test_catalog.py",
            "tests/unit/test_guide_rules.py",
            "tests/unit/test_chat_stream.py",
            "tests/unit/test_error_responses.py",
            "tests/unit/test_observability.py",
            "tests/unit/test_ci_contract.py",
            "tests/unit/test_cache.py",
            "tests/unit/test_outbox.py",
            "tests/unit/test_workers.py",
            "tests/unit/test_product_cache.py",
            "tests/unit/test_search.py",
            "tests/unit/test_model_gateway.py",
            "tests/unit/test_rag.py",
            "tests/unit/test_hybrid_retrieval.py",
            "tests/unit/test_knowledge.py",
            "tests/unit/test_retrieval_cache.py",
            "tests/unit/test_tool_loop.py",
            "tests/unit/test_public_faq.py",
            "tests/unit/test_rerank_resources.py",
            "tests/unit/test_evaluation.py",
            "tests/integration/test_m0_02_database.py",
            "tests/integration/test_m1_01_tenants_rls.py",
            "tests/integration/test_m1_02_auth_rotation.py",
            "tests/integration/test_m1_03_auth_http.py",
            "tests/integration/test_m1_04_checkpoint_saver.py",
            "tests/integration/test_m1_06_turns.py",
            "tests/integration/test_m2_01_catalog.py",
            "tests/integration/test_m2_02_outbox_kafka.py",
            "tests/integration/test_m2_03_workers.py",
            "tests/integration/test_m2_04_product_static_cache.py",
            "tests/integration/test_m3_01_es_recall.py",
            "tests/integration/test_m4_01_model_gateway.py",
            "tests/integration/test_m3_02_bge_real.py",
            "tests/integration/test_m3_02_milvus_real.py",
            "tests/integration/test_m3_03_hybrid_real.py",
            "tests/integration/test_m3_04_knowledge_real.py",
            "tests/integration/test_m3_06_cache_vector_real.py",
            "tests/integration/test_m4_02_tool_loop_real.py",
            "tests/integration/test_m4_07_guide_graph.py",
            "tests/integration/test_m4_04_chat_sse.py",
            "tests/integration/test_m4_05_public_faq_real.py",
            "tests/integration/test_m3_05_eval_real.py",
        ],
        "min_tests": 478,
        "timeout_seconds": 2400,
        "mode": "unit+integration",
        "env": {
            "CMH_TEST_STACK": "1", "CMH_TEST_REDIS": "1", "CMH_TEST_KAFKA": "1",
            "CMH_TEST_ES": "1", "CMH_TEST_MILVUS": "1", "CMH_TEST_GRAPH": "1",
            "CM_MODEL_PYTHON": "D:/conda3/envs/machine_learn/python.exe",
        },
        "boundaries": [
            "真实执行：pytest 单元/集成 + 真实隔离 PostgreSQL/Elasticsearch/Milvus/Neo4j/MinIO/BGE-M3 GPU 服务。固定 200 条评估集（model/fuzzy/compatibility/policy/multi_turn 各 40，query 全部指向留出族 F07-F12 或留出政策文档，F01-F06 与校准文档作为干扰项，数据集 SHA-256 固定），按商品族留出集真实对照 ES 单路、Milvus 单路、双路混合与按需图谱：逐类型真实计算 Recall@10、MRR、NDCG@10、P95（graph_on_demand 仅兼容性问题调用真实 Neo4j 并报告图谱判定准确率，其余类型与政策查询标记 not_applicable；政策查询走真实知识 ES/Milvus/双路并回表核验）；可选精排 ENABLE_RERANK=0 时标记 not_measured 且 F06b not_applicable（不冒充通过）。精排适配器超时/错误替身验证 F06a：仅对已核验前 10 个候选送适配器，超时/报错回退 RRF 原顺序不变并标记 timeout_fallback/error_fallback 与 degraded，不报告真实模型分数；成功路径仅重排已核验候选。F21 替身验证 OOM：类型化 OOM 后卸载精排、暂停离线并保留 pending、小探测失败保持、成功恢复后重排与离线批次按原项各处理一次无重复。F22 受控内存采样验证持续压力：停止后台评估并输出部分报告、限制导入（CatalogService 返回 IMPORT_LIMITED）、缩小评估模式组合、记录交换峰值与 OOM 计数，恢复样本后退出保护。",
            "未实现/边界：默认 ENABLE_RERANK=0，真实 BGE-Reranker GPU 推理/延迟/超时（F06b）未启用亦未验收，禁止计为通过；F06a/F21/F22 为受控替身与模拟采样，未实际耗尽 GPU 显存或制造 WSL 主机内存压力；评估语料为固定 36 商品+10 政策文档的中等规模留出集，未做 1 万/10 万 SKU 容量或长时间混部压测；精排启用时旁路候选缓存（默认关闭时缓存契约不变）；政策查询不启用精排；共享 cm_dev 未改动。",
        ],
    },
    "M3-02": {
        "title": "BGE-M3 与 Milvus",
        "tests": [
            "tests/unit/test_health.py",
            "tests/unit/test_doctor.py",
            "tests/unit/test_verify_contract.py",
            "tests/unit/test_db_config.py",
            "tests/unit/test_readiness.py",
            "tests/unit/test_tenant_context.py",
            "tests/unit/test_passwords.py",
            "tests/unit/test_tokens.py",
            "tests/unit/test_rbac.py",
            "tests/unit/test_authorization.py",
            "tests/unit/test_csrf.py",
            "tests/unit/test_checkpoint_config.py",
            "tests/unit/test_turns.py",
            "tests/unit/test_catalog.py",
            "tests/unit/test_guide_rules.py",
            "tests/unit/test_chat_stream.py",
            "tests/unit/test_error_responses.py",
            "tests/unit/test_observability.py",
            "tests/unit/test_ci_contract.py",
            "tests/unit/test_cache.py",
            "tests/unit/test_outbox.py",
            "tests/unit/test_workers.py",
            "tests/unit/test_product_cache.py",
            "tests/unit/test_search.py",
            "tests/unit/test_model_gateway.py",
            "tests/unit/test_rag.py",
            "tests/integration/test_m0_02_database.py",
            "tests/integration/test_m1_01_tenants_rls.py",
            "tests/integration/test_m1_02_auth_rotation.py",
            "tests/integration/test_m1_03_auth_http.py",
            "tests/integration/test_m1_04_checkpoint_saver.py",
            "tests/integration/test_m1_06_turns.py",
            "tests/integration/test_m2_01_catalog.py",
            "tests/integration/test_m2_02_outbox_kafka.py",
            "tests/integration/test_m2_03_workers.py",
            "tests/integration/test_m2_04_product_static_cache.py",
            "tests/integration/test_m3_01_es_recall.py",
            "tests/integration/test_m4_01_model_gateway.py",
            "tests/integration/test_m3_02_bge_real.py",
            "tests/integration/test_m3_02_milvus_real.py",
        ],
        "min_tests": 407,
        "timeout_seconds": 600,
        "mode": "unit+integration",
        "env": {
            "CMH_TEST_STACK": "1", "CMH_TEST_REDIS": "1", "CMH_TEST_KAFKA": "1",
            "CMH_TEST_ES": "1", "CMH_TEST_MILVUS": "1",
            "CM_MODEL_PYTHON": "D:/conda3/envs/machine_learn/python.exe",
        },
        "boundaries": [
            "真实执行：pytest 单元/集成；隔离 cmh_local PostgreSQL（Alembic head）、真实 Elasticsearch 等既有回归、真实 etcd+MinIO+Milvus 2.6.27（127.0.0.1:19530，临时 collection 测试后 drop）、真实独立 BGE-M3 GPU 进程（embedding/bge-m3 本地权重，CUDA 12.6 FP16，单独 model-service 进程与 CUDA 运行环境）。验证真实 1024 维查询与归一化、query 单条/离线 batch8 延迟与 GPU 显存峰值/总量、BGE 语义相似度、Milvus HNSW COSINE 排序、租户过滤与删除隔离；超时/不可用/非 1024 维在校验或网络调用边界分类退化，不抛出到上层搜索；群组测试用受控 OOM 替身验证暂停批量、保留待处理项、小批探测恢复与积压续跑。",
            "未实现：M3-03 双路 RRF/Milvus+ES 融合、按需 Neo4j 与候选 SQL 补查；向量缓存/复用（M3-06）；M2-03 真实索引消费者接入 Milvus（本轮显式写入向量并验证版本化 ID）；向量数据未接入聊天检索路径；未做 GPU 并发压测或多卡；真实 OOM 仅受控测试替身，不实际耗尽显存；测试用 GPU 进程运行环境为独立 machine_learn CUDA 环境（model-service/requirements.txt 记录版本），API 主环境不导入 torch；共享 cm_dev 未改动。",
        ],
    },
    "M4-01": {
        "title": "模型网关、预算与费用账本",
        "tests": [
            "tests/unit/test_health.py",
            "tests/unit/test_doctor.py",
            "tests/unit/test_verify_contract.py",
            "tests/unit/test_db_config.py",
            "tests/unit/test_readiness.py",
            "tests/unit/test_tenant_context.py",
            "tests/unit/test_passwords.py",
            "tests/unit/test_tokens.py",
            "tests/unit/test_rbac.py",
            "tests/unit/test_authorization.py",
            "tests/unit/test_csrf.py",
            "tests/unit/test_checkpoint_config.py",
            "tests/unit/test_turns.py",
            "tests/unit/test_catalog.py",
            "tests/unit/test_guide_rules.py",
            "tests/unit/test_chat_stream.py",
            "tests/unit/test_error_responses.py",
            "tests/unit/test_observability.py",
            "tests/unit/test_ci_contract.py",
            "tests/unit/test_cache.py",
            "tests/unit/test_outbox.py",
            "tests/unit/test_workers.py",
            "tests/unit/test_product_cache.py",
            "tests/unit/test_search.py",
            "tests/unit/test_model_gateway.py",
            "tests/integration/test_m0_02_database.py",
            "tests/integration/test_m1_01_tenants_rls.py",
            "tests/integration/test_m1_02_auth_rotation.py",
            "tests/integration/test_m1_03_auth_http.py",
            "tests/integration/test_m1_04_checkpoint_saver.py",
            "tests/integration/test_m1_06_turns.py",
            "tests/integration/test_m2_01_catalog.py",
            "tests/integration/test_m2_02_outbox_kafka.py",
            "tests/integration/test_m2_03_workers.py",
            "tests/integration/test_m2_04_product_static_cache.py",
            "tests/integration/test_m3_01_es_recall.py",
            "tests/integration/test_m4_01_model_gateway.py",
        ],
        "min_tests": 397,
        "timeout_seconds": 600,
        "mode": "unit+integration",
        "env": {"CMH_TEST_STACK": "1", "CMH_TEST_REDIS": "1", "CMH_TEST_KAFKA": "1", "CMH_TEST_ES": "1"},
        "boundaries": [
            "真实执行：pytest 单元/集成；隔离 cmh_local PostgreSQL 临时库（Alembic 0009，model 账本 schema 强制租户 RLS）。验证 A09：输入 12000 含缓存读取 9000 记录原总输入与普通输入 3000、缓存占比 75%，按普通输入/缓存读取/输出分别费率一次结算，重复相同 usage 零增量，冲突 usage 不重复扣款并计入 reconciliation_conflicts；A22：主模型超时无 usage 标记 UNKNOWN 并保留预留、确认停止释放本地用户并发位后备用可调用；备用仅在剩余预算足够时预留，迟到主模型 usage 两次只结算一次且不重复扣款；未确认停止时保持用户并发位且禁止备用；F01：真实 429 未发送释放预留并切备用，主模型恢复后新调用成功；F25：两个独立网关实例并发竞争同一运行预算，一个预留后余额不足阻止第二个请求发起，重复回执零增量。付费真实 provider 在 MODEL_MODE=fixture/ALLOW_PAID_LLM=0 下于账本预留前被拒绝。",
            "未实现：真实供应商 HTTP 适配器与真实付费调用（本阶段 fixture 费率/桩 provider）；默认 5 分钟对账扫描器和未知满 24 小时人工流程仅保留账本状态/冲突记录，M5-03 接入；跨进程数据库并发配额（本轮使用进程内 LocalConcurrencyGate，M5-03 实现业务库全局/租户/用户租约与回收）；模型 HTTP/SSE 接入由图执行 M4-02 完成；未验证多进程压测或供应商对账接口。",
        ],
    },
    "M3-01": {
        "title": "ES 型号与关键词召回",
        "tests": [
            "tests/unit/test_health.py",
            "tests/unit/test_doctor.py",
            "tests/unit/test_verify_contract.py",
            "tests/unit/test_db_config.py",
            "tests/unit/test_readiness.py",
            "tests/unit/test_tenant_context.py",
            "tests/unit/test_passwords.py",
            "tests/unit/test_tokens.py",
            "tests/unit/test_rbac.py",
            "tests/unit/test_authorization.py",
            "tests/unit/test_csrf.py",
            "tests/unit/test_checkpoint_config.py",
            "tests/unit/test_turns.py",
            "tests/unit/test_catalog.py",
            "tests/unit/test_guide_rules.py",
            "tests/unit/test_chat_stream.py",
            "tests/unit/test_error_responses.py",
            "tests/unit/test_observability.py",
            "tests/unit/test_ci_contract.py",
            "tests/unit/test_cache.py",
            "tests/unit/test_outbox.py",
            "tests/unit/test_workers.py",
            "tests/unit/test_product_cache.py",
            "tests/unit/test_search.py",
            "tests/integration/test_m0_02_database.py",
            "tests/integration/test_m1_01_tenants_rls.py",
            "tests/integration/test_m1_02_auth_rotation.py",
            "tests/integration/test_m1_03_auth_http.py",
            "tests/integration/test_m1_04_checkpoint_saver.py",
            "tests/integration/test_m1_06_turns.py",
            "tests/integration/test_m2_01_catalog.py",
            "tests/integration/test_m2_02_outbox_kafka.py",
            "tests/integration/test_m2_03_workers.py",
            "tests/integration/test_m2_04_product_static_cache.py",
            "tests/integration/test_m3_01_es_recall.py",
        ],
        "min_tests": 386,
        "timeout_seconds": 600,
        "mode": "unit+integration",
        "env": {"CMH_TEST_STACK": "1", "CMH_TEST_REDIS": "1", "CMH_TEST_KAFKA": "1", "CMH_TEST_ES": "1"},
        "boundaries": [
            "真实执行：pytest 单元/集成；隔离 cmh_local PostgreSQL 临时库（Alembic 0008）与真实 Elasticsearch 8.17.3（127.0.0.1:19200，cm_search 受限角色，cm-test-* 严格映射索引，测试后删除索引与临时库）。验证精确型号抽取不改写（X1 Carbon/S14-A，排除 16GB 与纯数字预算）；ES keyword 精确 model 加权使具体型号优先，title/model_text BM25 关键词召回；tenant_id 过滤与租户隔离；撤权先主库拒绝；ES 索引过期（涨价/缺货/停用）候选必须回表复核硬条件并剔除；索引漏召（PostgreSQL 降价而 ES 仍为高价）由有界参数化 SQL 补齐并标记 es+sql_supplement；真实健康空集返回 source=es degraded=False reason=no_match，与死端口 SQL fallback degraded=True 区分；真实 ES 服务未启动不可用约束在未执行项说明。",
            "未实现：M3-02 BGE-M3 稠密向量与 Milvus 双路 RRF（M3-03）、候选缓存/图谱/知识召回、索引消费者自动同步（M2-04 已交付 jobs 双目标表，真实 ES 索引消费者与补偿在后续任务）；本轮索引由服务 API 手动写入；未验证 ES 集群/高可用/认证轮换/性能压测；共享 cm_dev 未改动。",
        ],
    },
    "M2-04": {
        "title": "商品版本与静态缓存",
        "tests": [
            "tests/unit/test_health.py",
            "tests/unit/test_doctor.py",
            "tests/unit/test_verify_contract.py",
            "tests/unit/test_db_config.py",
            "tests/unit/test_readiness.py",
            "tests/unit/test_tenant_context.py",
            "tests/unit/test_passwords.py",
            "tests/unit/test_tokens.py",
            "tests/unit/test_rbac.py",
            "tests/unit/test_authorization.py",
            "tests/unit/test_csrf.py",
            "tests/unit/test_checkpoint_config.py",
            "tests/unit/test_turns.py",
            "tests/unit/test_catalog.py",
            "tests/unit/test_guide_rules.py",
            "tests/unit/test_chat_stream.py",
            "tests/unit/test_error_responses.py",
            "tests/unit/test_observability.py",
            "tests/unit/test_ci_contract.py",
            "tests/unit/test_cache.py",
            "tests/unit/test_outbox.py",
            "tests/unit/test_workers.py",
            "tests/unit/test_product_cache.py",
            "tests/integration/test_m0_02_database.py",
            "tests/integration/test_m1_01_tenants_rls.py",
            "tests/integration/test_m1_02_auth_rotation.py",
            "tests/integration/test_m1_03_auth_http.py",
            "tests/integration/test_m1_04_checkpoint_saver.py",
            "tests/integration/test_m1_06_turns.py",
            "tests/integration/test_m2_01_catalog.py",
            "tests/integration/test_m2_02_outbox_kafka.py",
            "tests/integration/test_m2_03_workers.py",
            "tests/integration/test_m2_04_product_static_cache.py",
        ],
        "min_tests": 374,
        "timeout_seconds": 600,
        "mode": "unit+integration",
        "env": {"CMH_TEST_STACK": "1", "CMH_TEST_REDIS": "1", "CMH_TEST_KAFKA": "1"},
        "boundaries": [
            "真实执行：pytest 单元/集成；隔离 cmh_local PostgreSQL 临时库（Alembic 0008）与真实 Redis（127.0.0.1:16379）。商品静态详情键包含环境/租户/类型/当前版本并对 SKU 作用域哈希，TTL≤600s；每次请求先主库复核有效成员/租户/用户并实时读取价格、库存、状态、版本，Redis 仅提供静态字段；正常 HIT/MISS 与损坏载荷校验后回源覆盖；涨价与缺货变更后立即生效并转到新版本键；旧请求在版本更新前读取快照并被延迟，旧回填只写旧键、当前键保持新值且旧请求重读最新权威状态；撤权后即使缓存命中仍拒绝且命中计数不增加；删除墓碑幂等、重复删除不重复事件、当前版本键不生成、旧键不可达且购买校验拒绝。",
            "未实现：商品搜索候选缓存、公开 FAQ 缓存、向量复用及其版本/目录就绪判断（M3-06/M4-05）；真实 Elasticsearch/Milvus 索引与 Kafka 消费者常驻服务；跨进程/高并发压测、Redis 集群/主从；共享 cm_dev 未应用新代码与 0008。",
        ],
    },
    "M2-03": {
        "title": "Inbox、jobs、Celery 与补偿",
        "tests": [
            "tests/unit/test_health.py",
            "tests/unit/test_doctor.py",
            "tests/unit/test_verify_contract.py",
            "tests/unit/test_db_config.py",
            "tests/unit/test_readiness.py",
            "tests/unit/test_tenant_context.py",
            "tests/unit/test_passwords.py",
            "tests/unit/test_tokens.py",
            "tests/unit/test_rbac.py",
            "tests/unit/test_authorization.py",
            "tests/unit/test_csrf.py",
            "tests/unit/test_checkpoint_config.py",
            "tests/unit/test_turns.py",
            "tests/unit/test_catalog.py",
            "tests/unit/test_guide_rules.py",
            "tests/unit/test_chat_stream.py",
            "tests/unit/test_error_responses.py",
            "tests/unit/test_observability.py",
            "tests/unit/test_ci_contract.py",
            "tests/unit/test_cache.py",
            "tests/unit/test_outbox.py",
            "tests/unit/test_workers.py",
            "tests/integration/test_m0_02_database.py",
            "tests/integration/test_m1_01_tenants_rls.py",
            "tests/integration/test_m1_02_auth_rotation.py",
            "tests/integration/test_m1_03_auth_http.py",
            "tests/integration/test_m1_04_checkpoint_saver.py",
            "tests/integration/test_m1_06_turns.py",
            "tests/integration/test_m2_01_catalog.py",
            "tests/integration/test_m2_02_outbox_kafka.py",
            "tests/integration/test_m2_03_workers.py",
        ],
        "min_tests": 368,
        "timeout_seconds": 600,
        "mode": "unit+integration",
        "env": {"CMH_TEST_STACK": "1", "CMH_TEST_REDIS": "1", "CMH_TEST_KAFKA": "1"},
        "boundaries": [
            "真实执行：pytest 单元/集成；隔离 cmh_local PostgreSQL 临时库（Alembic 0008）、真实 Redis Broker（127.0.0.1:16379 DB2，独立缓存 DB0）与真实 Celery Worker 子进程（solo，commencemind.jobs 队列）。验证 Inbox 按 consumer_group+event_id 去重且 jobs 唯一键按 tenant/entity/source_version/target/operation；同一 product.updated 生成 search_docs 与 milvus_vectors 两个独立工作；真实 Kafka Outbox 消费者链路已在 M2-02 验证；Worker 写后 os._exit(91) 崩溃，租约到期/Beat scan 重派后核对目标版本并补记成功（不重复写），新版本到达后目标只保留最新版本且旧版本不可覆盖；F11 停止真实 Redis 后事件事务仍提交、jobs pending 且 dispatch 失败计数，重启后重派成功；F12 真实 product.deleted 写墓碑并删除双目标，重复删除不新增工作，重新打开旧版本工作被 Tombstoned 拒绝且不复活。角色 cm_job_runner 独立且无 BYPASSRLS；显式租户上下文仅由 jobs.tenant_id 绑定。",
            "未实现：真实 Elasticsearch/Milvus 索引（两个独立测试目标表验证协议，M3-06 再复验 A23）；Celery Beat 长驻进程和 Flower 未在本轮启动，Beat 扫描函数与周期配置已提供；Kafka 消费者循环持续运行未设为常驻服务；死信仅数据库状态与手动 replay 函数，未做管理 API；未验证多 Worker 并发、长时间积压、Kafka/Redis 集群高可用；共享 cm_dev 未应用 0008。",
        ],
    },
    "M2-02": {
        "title": "Outbox 与 Kafka 消费",
        "tests": [
            "tests/unit/test_health.py",
            "tests/unit/test_doctor.py",
            "tests/unit/test_verify_contract.py",
            "tests/unit/test_db_config.py",
            "tests/unit/test_readiness.py",
            "tests/unit/test_tenant_context.py",
            "tests/unit/test_passwords.py",
            "tests/unit/test_tokens.py",
            "tests/unit/test_rbac.py",
            "tests/unit/test_authorization.py",
            "tests/unit/test_csrf.py",
            "tests/unit/test_checkpoint_config.py",
            "tests/unit/test_turns.py",
            "tests/unit/test_catalog.py",
            "tests/unit/test_guide_rules.py",
            "tests/unit/test_chat_stream.py",
            "tests/unit/test_error_responses.py",
            "tests/unit/test_observability.py",
            "tests/unit/test_ci_contract.py",
            "tests/unit/test_cache.py",
            "tests/unit/test_outbox.py",
            "tests/integration/test_m0_02_database.py",
            "tests/integration/test_m1_01_tenants_rls.py",
            "tests/integration/test_m1_02_auth_rotation.py",
            "tests/integration/test_m1_03_auth_http.py",
            "tests/integration/test_m1_04_checkpoint_saver.py",
            "tests/integration/test_m1_06_turns.py",
            "tests/integration/test_m2_01_catalog.py",
            "tests/integration/test_m2_02_outbox_kafka.py",
        ],
        "min_tests": 360,
        "timeout_seconds": 600,
        "mode": "unit+integration",
        "env": {"CMH_TEST_STACK": "1", "CMH_TEST_KAFKA": "1"},
        "boundaries": [
            "真实执行：pytest 单元/集成 + 隔离 cmh_local PostgreSQL 临时库（Alembic 0007）与真实 Kafka（127.0.0.1:19092，worker profile，kafka-init 幂等建主题）：Catalog 商品/库存导入与 product.updated/inventory.changed Outbox 事件同一事务提交；重复导入零事件；撤销 Outbox INSERT 时商品更新回滚且恢复授权后重试原子成功；Outbox 租户 RLS 与发布者角色最小权限（跨租户 SELECT、仅投递字段列 UPDATE、无 INSERT/DELETE/改内容、非超级用户非 BYPASSRLS）；lease 未过期跳过、过期回收后发布；cm_outbox_publisher 经真实 Kafka 发布并标记已发（attempts/ack）且重复执行幂等；启用 Kafka 真实消费者禁自动提交、仅在 handler 成功后提交位点，重启同组不重复/不缺口，handler 异常/坏消息/提交异常即停且恢复后从失败位点续读；F10 停止真实 Kafka 后业务继续写 Outbox，发布失败有界超时且保留全部行、仅头行记录失败尝试，重启后最旧未发布年龄下降至无积压并完整有序消费",
            "未实现 Inbox/jobs/Celery 重试与补偿（M2-03）、商品/知识业务缓存失效与索引消费者（M2-04/M3/M4-05）；Outbox 为单机 at-least-once 语义，Kafka ack 后标记前崩溃的重复由 M2-03 按 event_id 去重；未验证多发布器高并发竞争、大量积压/长时压测或 Kafka 集群高可用与认证；未改动共享 cm_dev",
        ],
    },
    "M4-07": {
        "title": "单图规则导购与字段补丁",
        "tests": [
            "tests/unit/test_health.py",
            "tests/unit/test_doctor.py",
            "tests/unit/test_verify_contract.py",
            "tests/unit/test_db_config.py",
            "tests/unit/test_readiness.py",
            "tests/unit/test_tenant_context.py",
            "tests/unit/test_passwords.py",
            "tests/unit/test_tokens.py",
            "tests/unit/test_rbac.py",
            "tests/unit/test_authorization.py",
            "tests/unit/test_csrf.py",
            "tests/unit/test_checkpoint_config.py",
            "tests/unit/test_turns.py",
            "tests/unit/test_catalog.py",
            "tests/unit/test_guide_rules.py",
            "tests/integration/test_m0_02_database.py",
            "tests/integration/test_m1_01_tenants_rls.py",
            "tests/integration/test_m1_02_auth_rotation.py",
            "tests/integration/test_m1_03_auth_http.py",
            "tests/integration/test_m1_04_checkpoint_saver.py",
            "tests/integration/test_m1_06_turns.py",
            "tests/integration/test_m2_01_catalog.py",
            "tests/integration/test_m4_07_guide_graph.py",
        ],
        "min_tests": 305,
        "mode": "unit+integration",
        "env": {"CMH_TEST_STACK": "1"},
        "boundaries": [
            "真实执行：pytest 单元测试 + 隔离 cmh_local PostgreSQL 临时业务库/检查点库（真实 AsyncPostgresSaver + TurnService）：单图规则导购无模型调用；Pydantic 补丁 set/add/remove/clear/unlimited 与预期 goal_id/version 乐观校验；A01–A03 预算/内存/用途/硬盘约束与预算不限；A04 按已提交批次原顺序解析第二款、后端重排/下架/缺失/跨店批次拒绝；A05 进程重启服务端断点恢复后保留条件并正常追问；A16 换品类新建 goal 清空旧约束、旧目标补丁被拒、政策查询不清空；A18 最终断点后并发状态/恢复仅一份回复批次、未提交批次不可引用、T2 重放不重新推理",
            "未接入真实 LLM/Embedding/ES/Milvus/Neo4j/知识库、HTTP/SSE 与前端交互（M4-01/M4-04/M3/M5）；商品目录无硬盘规格数据时明确不确认硬盘条件且不展示可能不符商品；工具调用循环与多轮模型路径不在本任务范围",
        ],
    },
    "M4-04": {
        "title": "消费者 SSE、卡片、历史快照",
        "runner": "fullstack",
        "mode": "unit+integration+browser",
        "mode_desc": "pytest 单元/集成 + 隔离 PostgreSQL 真实 POST SSE + headless Chromium 浏览器端到端 + 前端 Vitest/类型检查/生产构建",
        "min_tests": 370,
        "backend_min_tests": 325,
        "frontend_min_tests": 48,
        "backend_timeout_seconds": 700,
        "tests": [
            "tests/unit/test_health.py",
            "tests/unit/test_doctor.py",
            "tests/unit/test_verify_contract.py",
            "tests/unit/test_db_config.py",
            "tests/unit/test_readiness.py",
            "tests/unit/test_tenant_context.py",
            "tests/unit/test_passwords.py",
            "tests/unit/test_tokens.py",
            "tests/unit/test_rbac.py",
            "tests/unit/test_authorization.py",
            "tests/unit/test_csrf.py",
            "tests/unit/test_checkpoint_config.py",
            "tests/unit/test_turns.py",
            "tests/unit/test_catalog.py",
            "tests/unit/test_guide_rules.py",
            "tests/unit/test_chat_stream.py",
            "tests/integration/test_m0_02_database.py",
            "tests/integration/test_m1_01_tenants_rls.py",
            "tests/integration/test_m1_02_auth_rotation.py",
            "tests/integration/test_m1_03_auth_http.py",
            "tests/integration/test_m1_04_checkpoint_saver.py",
            "tests/integration/test_m1_06_turns.py",
            "tests/integration/test_m2_01_catalog.py",
            "tests/integration/test_m4_07_guide_graph.py",
            "tests/integration/test_m4_04_chat_sse.py",
            "tests/e2e/test_m4_04_browser.py",
        ],
        "env": {"CMH_TEST_STACK": "1"},
        "test_packages": [
            {
                "package": "@commercemind/http-client",
                "min_tests": 12,
                "junit": "junit-http-client.xml",
                "output": "vitest-http-client.txt",
            },
            {
                "package": "@commercemind/consumer",
                "min_tests": 36,
                "junit": "junit-consumer.xml",
                "output": "vitest-consumer.txt",
            },
        ],
        "typecheck_packages": ["@commercemind/http-client"],
        "build_package": "@commercemind/consumer",
        "build_artifact": "frontend/apps/consumer/dist/index.html",
        "boundaries": [
            "真实执行：pytest 单元/集成 + 隔离 cmh_local PostgreSQL 临时业务库/检查点库（真实 AsyncPostgresSaver、TurnService、规则图）与真实 POST SSE 帧；无头 Chromium 经 Vite 代理访问本地 uvicorn，完成设计第 9 节步骤 1–3、API 重启后浏览器刷新与历史快照、切店清空私有状态并拒绝旧会话、半截 products 事件不更新引用且从运行/历史快照恢复一次、丢失响应后刷新按原 client_message_id 重发返回 200 JSON 快照、双标签页各自按已渲染批次解析“第二款”、异店批次不可见、缺批次澄清与越界指代拒绝",
            "浏览器端为 Windows 本机无头 Chromium + Vite 开发代理 + HTTP 本地回路（测试配置关闭 Secure Cookie），未验证 HTTPS/Nginx 无缓冲部署、真实设备/多浏览器、外网或 SSE 长连接压测；actions 卡片、订单、政策 FAQ/检索与真实模型路径分别由 M6/M3/M5/M4-01 验收",
        ],
    },
}

FAULT_SPECS: dict[str, dict] = {
    "F07": {
        "title": "F07 Redis 缓存断开：合并限量回源、权限核主库与逐步预热",
        "tests": [
            "tests/integration/test_m0_05_redis_cache.py::test_fault_f07_redis_disconnect_bounded_coalesced_fallback_and_recovery",
            "tests/integration/test_m3_06_cache_vector_real.py::test_f07_real_candidate_cache_redis_disconnect_bounded_and_recovery",
        ],
        "min_tests": 2,
        "mode": "integration+fault",
        "env": {
            "CMH_TEST_STACK": "1", "CMH_TEST_REDIS": "1",
            "CMH_TEST_ES": "1", "CMH_TEST_MILVUS": "1",
            "CM_MODEL_PYTHON": "D:/conda3/envs/machine_learn/python.exe",
        },
        "boundaries": [
            "真实执行隔离 cmh_local Redis 缓存（127.0.0.1:16379）与本地 TCP 代理：M0-05 通用缓存层验证正常填缓存/命中、切断后 50 并发同键仅一次回源且权限逐请求核主库、连接池预算内连接尝试并有界失败、熔断打开后无新缓存连接且不同键回源并发受限、撤权拒绝、恢复后半开探测命中；M3-06 在真实 ES/Milvus/GPU 上复验搜索候选缓存：代理断开后 8 并发同键搜索每请求主库鉴权、SingleFlight 合并为一次真实检索、熔断旁路仍返回完整结果，恢复后半开预热写入真实 Redis（TTL≤180）并命中。",
            "F07 业务候选缓存已由 M3-06 覆盖；公开 FAQ 缓存与私有问句禁用留 M4-05；未验证 Redis 集群、多进程并发或长时间稳定性。",
        ],
    },
    "F20": {
        "title": "F20 文档过期/下架未同步：回表剔除、无证据转人工、新索引正确版本",
        "tests": [
            "tests/unit/test_knowledge.py::test_f20_unit_stale_index_expired_withdrawn_and_new_version_citation",
            "tests/unit/test_public_faq.py::test_public_faq_stale_cache_races_withdrawal_and_new_version_never_reuse_old_answer",
            "tests/integration/test_m3_04_knowledge_real.py::test_f20_stale_index_expiry_withdraw_handoff_and_new_version_citation",
            "tests/integration/test_m4_05_public_faq_real.py::test_f20_real_faq_expiry_withdraw_new_version_and_scope",
        ],
        "min_tests": 4,
        "mode": "unit+integration+fault",
        "env": {
            "CMH_TEST_STACK": "1", "CMH_TEST_REDIS": "1",
            "CMH_TEST_ES": "1", "CMH_TEST_MILVUS": "1",
            "CM_MODEL_PYTHON": "D:/conda3/envs/machine_learn/python.exe",
        },
        "boundaries": [
            "真实执行：单元伪替身 + 真实隔离 PostgreSQL/MinIO/Redis/Elasticsearch/Milvus/BGE-M3 GPU：过期文档索引仍留有旧切片时回表按生效窗口剔除并转人工；撤回后旧版本立即不可引用；发布新版本但索引尚未更新时拒绝旧切片并由有界 SQL 返回当前版本；新版本索引写入后引用正确版本与新内容，不再返回旧政策。M4-05 扩展真实公开 FAQ 缓存：过期/撤回/新版本后旧 Redis 键仍在也不再返回旧答案，新版本改用新政策版本键并返回新内容，作用域不匹配与跨店不回退旧值；缓存命中前仍回表重验关联 chunk。",
            "未验证真实网络分区下的索引消费者自动追平；知识索引写入由显式索引器触发，常驻消费者与真实双目标 Worker 恢复在 M3-06 验收。",
        ],
    },
    "F06a": {
        "title": "F06a 精排适配器注入超时：固定替身回退 RRF，顺序不变",
        "tests": [
            "tests/unit/test_rerank_resources.py::test_f06a_rerank_timeout_keeps_rrf_order_and_reports_fixed_fallback",
        ],
        "min_tests": 1,
        "mode": "unit+simulated",
        "env": {},
        "boundaries": [
            "受控替身：精排适配器注入超时/错误，双路检索仅将已核验前 10 候选送适配器；超时/错误立即回退 RRF 原顺序且与未启用精排完全一致，标记 timeout_fallback/error_fallback、rerank_applied=False、degraded=True，不报告真实模型性能；成功替身仅重排已核验候选。",
            "F06a 使用固定替身验证回退逻辑，不代表真实模型性能或超时分布；ENABLE_RERANK=0，F06b（真实精排超时）不适用且未计为通过；未实际加载 BGE-Reranker GPU 模型。",
        ],
    },
    "F21": {
        "title": "F21 模拟 CUDA OOM：卸载精排、暂停离线、探测恢复且无重复",
        "tests": [
            "tests/unit/test_rerank_resources.py::test_f21_rerank_oom_unloads_pauses_offline_probes_and_resumes_without_duplicates",
        ],
        "min_tests": 1,
        "mode": "unit+simulated",
        "env": {},
        "boundaries": [
            "受控替身：精排适配器抛出类型化 RerankOOMError 后守卫卸载精排并标记 unloaded，后续精排请求不调用适配器直接回退；OOM 触发离线嵌入暂停并保留全部 pending 不丢失；探测失败保持暂停/卸载，探测成功后恢复，离线批次仅处理原 pending 各项一次无重复，重排恢复可用；OOM 计数进入资源守卫快照。",
            "未实际耗尽 GPU 显存或运行真实 BGE-Reranker 模型；F21 验证的是系统内 OOM 处理、卸载与恢复编排；未验证 CUDA 驱动级故障或跨进程显存泄漏。",
        ],
    },
    "F22": {
        "title": "F22 内存持续逼近上限：停后台评估、限制导入、缩小组合并记录",
        "tests": [
            "tests/unit/test_rerank_resources.py::test_f22_memory_pressure_guard_stops_eval_limits_import_reduces_modes_and_records",
        ],
        "min_tests": 1,
        "mode": "unit+simulated",
        "env": {},
        "boundaries": [
            "受控内存采样（可用内存低于门限或交换持续增长达到采样次数）：进入保护态并停止后台评估（返回部分报告与 memory_pressure 终止原因）、限制导入批次（CatalogService 抛出 IMPORT_LIMITED）、缩小评估模式组合为 es_only/vector_only、记录交换峰值/最低可用内存/OOM 计数与动作计数；恢复样本达到次数后退出保护并恢复导入与完整模式。",
            "未实际把 WSL/宿主机内存推至上限，未真实触发系统换页或 OOM killer；验证的是保护逻辑与可控降载；未验证真实后台评估进程外部杀停或长时间恢复稳定性。",
        ],
    },
    "F05": {
        "title": "F05 逐一关闭三路检索及组合：普通搜索零图、兼容证据不足不承诺",
        "tests": [
            "tests/unit/test_hybrid_retrieval.py::test_f05_eight_route_combinations_normal_zero_graph_and_compat_never_unproven",
            "tests/unit/test_hybrid_retrieval.py::test_f05_hidden_product_does_not_trigger_graph_or_reveal_reference",
            "tests/integration/test_m3_03_hybrid_real.py::test_f05_real_eight_route_states_tenant_and_budget_contract",
        ],
        "min_tests": 3,
        "mode": "unit+integration+fault",
        "env": {
            "CMH_TEST_STACK": "1", "CMH_TEST_ES": "1", "CMH_TEST_MILVUS": "1",
            "CMH_TEST_GRAPH": "1", "CM_MODEL_PYTHON": "D:/conda3/envs/machine_learn/python.exe",
        },
        "boundaries": [
            "逐一组合 ES/向量(BGE+Milvus)/Neo4j 三路可用性共 8 种状态，分别发普通与兼容问题：真实隔离栈上的故障通过适配器注入该路不可用（不实际删容器）；每种模式断言结果属于当前租户、候选核验≤预算、普通问题图谱调用为0、兼容请求图谱不可用/无证据时返回UNKNOWN且不承诺；双路失效 SQL 回退标记 degraded 且 exhaustive=False。",
            "故障注入为适配器层三路逐项开关；未验证真实网络分区/进程 kill 下三路恢复或 M3-04 知识检索。",
        ],
    },
    "F04": {
        "title": "F04 Embedding 中断/模拟显存不足：跳过向量并探测恢复",
        "tests": [
            "tests/unit/test_rag.py::test_f04_embedding_interruption_pauses_batch_probes_small_and_resumes_backlog",
            "tests/unit/test_rag.py::test_f04_probe_failure_keeps_paused_state",
            "tests/unit/test_rag.py::test_f04_backend_oom_is_typed_and_clears_gpu_cache_without_allocating_memory",
            "tests/unit/test_retrieval_cache.py::test_f04_unit_retrieval_vector_interruption_pauses_and_resumes_with_vector_cache",
            "tests/integration/test_m3_06_cache_vector_real.py::test_f04_real_retrieval_embedding_interruption_pause_probe_and_vector_reuse",
        ],
        "min_tests": 5,
        "mode": "unit+simulated+integration",
        "env": {
            "CMH_TEST_STACK": "1", "CMH_TEST_ES": "1", "CMH_TEST_MILVUS": "1",
            "CM_MODEL_PYTHON": "D:/conda3/envs/machine_learn/python.exe",
        },
        "boundaries": [
            "受控测试替身：Embedding 批处理中途 OOM/不可用后暂停批量与查询向量，保留未处理项不丢失；小批探测失败保持暂停，探测成功后恢复并续跑积压；后端 CUDA OOM 路径转为类型化 EmbeddingOOMError 并清理缓存（不实际耗尽显存）。M3-06 进一步在真实 ES/Milvus/GPU 检索层验证 Embedding 中断时跳过向量路由（es_only 降级），暂停期间不再请求模型；小批探测成功后恢复向量路由并写入向量缓存，随后同会话同语义查询复用向量不再请求模型。",
            "未实际填满 GPU 显存或中断真实模型进程；真实 GPU 推理指标由 M3-02 verify 记录；F04 的检索层故障注入位于嵌入客户端边界，未模拟真实显存 OOM；Reranker OOM 回收（F21）归 M3-05。",
        ],
    },
    "F01": {
        "title": "F01 主模型 429/超时：预算内切备用并记录恢复",
        "tests": ["tests/integration/test_m4_01_model_gateway.py::test_f01_primary_429_releases_reservation_and_backup_succeeds", "tests/integration/test_m4_01_model_gateway.py::test_a22_timeout_unknown_backup_and_late_usage_settled_once"],
        "min_tests": 2,
        "mode": "integration+fault",
        "env": {"CMH_TEST_STACK": "1"},
        "boundaries": [
            "真实执行隔离 PostgreSQL 账本与桩 provider：主模型 429 且未派发时释放预留并切备用；主模型超时标记 UNKNOWN、确认停止后备用在预算内成功；主模型恢复后新调用成功。",
            "未调用真实供应商或真实计费；进程内并发位；跨进程配额与对账扫描归 M5-03。",
        ],
    },
    "F25": {
        "title": "F25 并发请求耗尽余额及回执重投：停止新增调用且不重复结算",
        "tests": ["tests/integration/test_m4_01_model_gateway.py::test_f25_concurrent_reservations_exhaust_balance_and_receipt_replay_no_double_charge", "tests/integration/test_m4_01_model_gateway.py::test_a22_insufficient_budget_after_unknown_blocks_backup"],
        "min_tests": 2,
        "mode": "integration+fault",
        "env": {"CMH_TEST_STACK": "1"},
        "boundaries": [
            "真实执行隔离 PostgreSQL 行锁与真实两个网关实例：并发预留竞争耗尽余额时后到请求在 provider 调用前被 BudgetExceeded 阻止；未知预留占用余额时备用因余额不足禁止调用；重复回执幂等零增量，未决调用保留 UNKNOWN 预留。",
            "未执行真实高并发压测或真实供应商账单；跨进程全局配额回收在 M5-03。",
        ],
    },
    "F11": {
        "title": "F11 Broker 中断、Worker 执行中退出：jobs 租约到期重派且结果唯一",
        "tests": ["tests/integration/test_m2_03_workers.py::test_real_celery_dual_targets_inbox_dedup_and_lease_crash_recovery", "tests/integration/test_m2_03_workers.py::test_f12_delete_tombstone_old_replay_and_f11_broker_restart"],
        "min_tests": 2,
        "mode": "integration+fault",
        "env": {"CMH_TEST_STACK": "1", "CMH_TEST_REDIS": "1", "CMH_TEST_KAFKA": "1"},
        "boundaries": [
            "真实执行隔离 cmh_local 真实 Redis/Celery Worker：正常基线成功；写后强制退出 Worker 后租约到期重派，核对目标已写则补记，新版本到达后旧结果不覆盖且双目标最终版本一致；真实停止 Redis 后 jobs 事务提交保留 pending，重启后重派，可见结果唯一。",
            "未验证真实 Elasticsearch/Milvus 或生产高可用；真实故障目标由独立测试表承担。",
        ],
    },
    "F12": {
        "title": "F12 重放旧版本及重复删除：拒绝旧版本并保持墓碑",
        "tests": ["tests/integration/test_m2_03_workers.py::test_f12_delete_tombstone_old_replay_and_f11_broker_restart", "tests/integration/test_m2_04_product_static_cache.py::test_f12_duplicate_delete_invalidates_static_cache_and_keeps_tombstone"],
        "min_tests": 2,
        "mode": "integration+fault",
        "env": {"CMH_TEST_STACK": "1", "CMH_TEST_REDIS": "1", "CMH_TEST_KAFKA": "1"},
        "boundaries": [
            "真实执行隔离 cmh_local PostgreSQL 0008 与真实 Redis/Celery Worker：删除事件 + 墓碑同事务、重复删除去重、旧版本重派被 Tombstoned 拒绝，双目标保持墓碑。",
            "M2-04 已补 CatalogService.delete_product 的墓碑+Outbox 与版本键缓存不可达验证；后续真实 ES/Milvus 与订单删除扩展未验证。",
        ],
    },
    "F10": {
        "title": "F10 Kafka 暂停：Outbox 保留已提交事件并在恢复后追赶",
        "tests": [
            "tests/integration/test_m2_02_outbox_kafka.py::test_fault_f10_kafka_paused_outbox_retained_and_catches_up",
        ],
        "min_tests": 1,
        "mode": "integration+fault",
        "env": {"CMH_TEST_STACK": "1", "CMH_TEST_KAFKA": "1"},
        "boundaries": [
            "真实执行隔离 cmh_local PostgreSQL 临时库（0007）与真实 Kafka 代理（127.0.0.1:19092）：正常基线发布 2 条已提交事件；停止 Kafka 后继续提交两次商品/库存更新写入 4 条待发 Outbox；发布器有界超时失败且全部待发行保留、仅失败头行记录尝试次数/错误类型并释放租约；重启 Kafka 后发布器成功补发 4 条，待发数为 0、最旧未发布年龄从大于 0 降至无积压；新消费者按实体版本有序收到全部 6 条事件且无缺口",
            "F10 本轮覆盖 Outbox 发布与消费侧端到端追赶；业务消费者 Inbox/jobs、死信重放与缓存失效在 M2-03/M2-04 验收；未验证长时间 Kafka 停机积压、多发布器并发、集群高可用或生产认证",
        ],
    },
    "F08": {
        "title": "F08 业务库连接池耗尽：有界等待/等待释放连接/恢复",
        "tests": [
            "tests/integration/test_m1_06_turns.py::test_fault_f08_business_pool_exhaustion_is_bounded_and_recovers",
        ],
        "min_tests": 1,
        "mode": "integration+fault",
        "env": {"CMH_TEST_STACK": "1"},
        "boundaries": [
            "真实执行隔离 cmh_local PostgreSQL 临时业务库：单连接池基线、人为占用唯一连接注入耗尽、验证读/写请求在 pool_timeout 内有界失败且无半写入、释放后立即恢复并完成新回合",
            "F08 本轮覆盖连接池等待有界与等待图执行释放连接；低优先请求限流、暂停非关键后台任务与多租户流量保护在 M5-03 验收",
        ],
    },
    "F13": {
        "title": "F13 断点保存失败：正常/注入/恢复（Saver 单写 + T1/T2 回合）",
        "tests": [
            "tests/integration/test_m1_04_checkpoint_saver.py::test_fault_f13_checkpoint_write_failure_and_single_write_recovery",
            "tests/integration/test_m1_06_turns.py::test_fault_f13_checkpoint_write_failure_blocks_uncommitted_output_and_thread",
        ],
        "min_tests": 2,
        "mode": "integration+fault",
        "env": {"CMH_TEST_STACK": "1"},
        "boundaries": [
            "真实执行隔离 cmh_local PostgreSQL 临时检查点库与业务库：M1-04 验证 Saver 单写失败不推进并可从上一提交点单写恢复；M1-06 验证 T1 后最终断点保存失败不产生助手消息/批次、原线程被阻断，恢复存储后仍只标记 RECONCILING",
            "F13 草稿未激活、既有回执可查与完整售后分支在 M6-02 补验；本轮未接真实 HTTP/SSE",
        ],
    },
    "F02": {
        "title": "F02 所有模型断开：规则提取和商品模板，卡片来自真实测试 SKU",
        "tests": [
            "tests/unit/test_tool_loop.py::test_f02_model_unavailable_and_clarify_safety_compatibility_template",
            "tests/integration/test_m4_02_tool_loop_real.py::test_f02_all_models_disconnected_rule_template_cards_from_real_skus",
        ],
        "min_tests": 2,
        "mode": "unit+integration+fault",
        "env": {"CMH_TEST_STACK": "1"},
        "boundaries": [
            "真实执行：伪模型客户端不可用 + 真实隔离 PostgreSQL 模型账本/真实商品库/同一主图：provider 全部断开时模型未派发调用释放预留，主图回退确定性规则提取与商品模板，返回真实测试 SKU 卡片与服务端价格，degraded=True，无占位/编造内容。",
            "未调用真实付费供应商；真实模型故障切换归 M4-01 F01；真实网络断开与长时间故障未验证。",
        ],
    },
    "F03": {
        "title": "F03 输出格式损坏与重复工具：有限修复、重复调用终止、无越权写入",
        "tests": [
            "tests/unit/test_tool_loop.py::test_f03_malformed_output_gets_bounded_repair_and_duplicate_tool_terminates",
            "tests/integration/test_m4_02_tool_loop_real.py::test_f03_real_graph_malformed_repair_and_duplicate_tool_termination",
        ],
        "min_tests": 2,
        "mode": "unit+integration+fault",
        "env": {"CMH_TEST_STACK": "1"},
        "boundaries": [
            "真实执行：单元伪模型脚本 + 真实隔离 PostgreSQL 模型账本/商品库/主图：格式损坏触发一次有限修复，两次损坏后停止并记录 malformed_output 与模板回退；同工具同参数重复调用不再执行并记录 duplicate_tool_call，回退已核验工具观测模板，卡片来自真实 SKU，模型调用次数/账本预留结算有界，全程只读无越权写入。",
            "未接入真实供应商异常流；越权写工具（订单/售后）在 M6 阶段再验；未验证真实模型超长/恶意输出压力。",
        ],
    },
    "F17": {
        "title": "F17 缺失租户上下文或跨店访问：事务/Saver/模型候选与安全事件",
        "tests": [
            "tests/integration/test_m1_01_tenants_rls.py::test_fault_f17_normal_injection_recovery",
            "tests/integration/test_m1_04_checkpoint_saver.py::test_cross_tenant_and_missing_context_denied_and_security_events_recorded",
            "tests/unit/test_tool_loop.py::test_tool_registry_strict_arguments_hard_conditions_and_tenant_guard",
            "tests/integration/test_m4_02_tool_loop_real.py::test_f17_missing_tenant_context_and_foreign_candidate_security_events",
        ],
        "min_tests": 4,
        "mode": "unit+integration+fault",
        "env": {"CMH_TEST_STACK": "1"},
        "boundaries": [
            "真实执行隔离 cmh_local PostgreSQL 临时库与临时检查点库：正常基线、注入缺失上下文/跨店成员写入/跨店线程访问，恢复后双店读取复验并落库安全事件；M4-02 扩展验证主图工具循环缺失租户上下文时在任何模型调用前终止并写 tenant_context_rejected 安全事件，异店商品候选/知识引用触发 foreign_candidate_detected 安全事件并立即终止，不进入模型上下文、缓存或响应。",
            "F17 覆盖事务、成员、Saver 线程与模型候选/引用层；跨店订单与售后由 M6 扩展；未验证真实外部检索进程被攻陷场景。",
        ],
    },
    "F23a": {
        "title": "F23a 关闭长期偏好后重放旧上下文：丢弃旧偏好，当前明确输入仍有效",
        "tests": [
            "tests/unit/test_public_faq.py::test_f23a_unit_disabled_long_term_preferences_dropped_explicit_input_kept",
            "tests/integration/test_m4_05_public_faq_real.py::test_f23a_real_disabled_long_term_preferences_dropped_explicit_input_effective",
        ],
        "min_tests": 2,
        "mode": "unit+integration+fault",
        "env": {
            "CMH_TEST_STACK": "1", "CMH_TEST_REDIS": "1", "CMH_TEST_MILVUS": "1",
        },
        "boundaries": [
            "真实执行：单元 + 真实隔离 PostgreSQL/MinIO/Redis 与主图：ENABLE_LONG_MEMORY=0 时重放长期偏好/已撤销偏好载荷，偏好被丢弃且不进入提示词、购物上下文、排序、Checkpoint、FAQ 缓存键值或共享答案；旧上下文中的显式品类/预算保留且当前消息新增的内存条件立即生效，商品卡片只按显式硬条件筛选；同一租户无偏好状态共享同一公开 FAQ 答案。",
            "长期偏好真实存储、撤销清理与 F23b 属 M8-01（启用 ENABLE_LONG_MEMORY=1 时复验）；本轮未启用 F23b，不计为通过；未验证真实浏览器/跨进程旧 Checkpoint 恢复。",
        ],
    },
    "F14a": {
        "title": "F14a SSE 断流、刷新和重发：原消息号取状态与快照",
        "tests": [
            "tests/integration/test_m4_04_chat_sse.py::test_f14a_stream_disconnect_running_202_and_same_id_replay",
            "tests/e2e/test_m4_04_browser.py::test_browser_half_products_packet_recovers_full_snapshot_once_and_rejects_overflow",
            "tests/e2e/test_m4_04_browser.py::test_browser_lost_response_resends_same_message_id_after_refresh",
        ],
        "min_tests": 3,
        "mode": "integration+browser+fault",
        "env": {"CMH_TEST_STACK": "1"},
        "boundaries": [
            "真实执行隔离 cmh_local PostgreSQL 临时库/检查点库与真实 SSE：客户端在慢图执行中断开 StreamingResponse 后后台任务继续，原消息号重发返回 202（运行中）与完成后 200 JSON 稳定快照，仅一份完成回复与批次；无头 Chromium 中断响应体到半个 products 事件后按 run_id 恢复完整快照并只渲染一次；首个响应完全丢失后刷新按原 client_message_id 重发得到 200 JSON，不重复执行",
            "F14a 仅覆盖消费者聊天 SSE 与本标签页恢复；F14b 售后/动作卡片断流重发与未知执行结果由 M6-02 验收；不替代 HTTPS/Nginx 真实网络设备或长时间压测",
        ],
    },
}


def parse_junit(path: Path) -> dict:
    counts = {
        "report_present": False,
        "tests": 0,
        "failures": 0,
        "errors": 0,
        "skipped": 0,
    }
    if not path.exists():
        return counts
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError):
        return counts
    if root.tag == "testsuite":
        suites = [root]
    else:
        suites = list(root.findall("testsuite"))
        if not suites:
            suites = list(root.iter("testsuite"))
    for suite in suites:
        counts["tests"] += int(suite.get("tests", 0) or 0)
        counts["failures"] += int(suite.get("failures", 0) or 0)
        counts["errors"] += int(suite.get("errors", 0) or 0)
        counts["skipped"] += int(suite.get("skipped", 0) or 0)
    counts["report_present"] = True
    return counts


def _evaluate_test_result(
    exit_code: int | None,
    counts: dict,
    min_tests: int,
    tool_label: str,
) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    if counts.get("report_present", True) is False:
        reasons.append("junit report missing")
    tests = int(counts.get("tests", 0) or 0)
    failures = int(counts.get("failures", 0) or 0)
    errors = int(counts.get("errors", 0) or 0)
    skipped = int(counts.get("skipped", 0) or 0)
    passed = tests - failures - errors - skipped
    if exit_code != 0:
        reasons.append(f"{tool_label} exited {exit_code}")
    if tests == 0:
        reasons.append("zero tests collected")
    elif tests < int(min_tests):
        reasons.append(f"collected {tests} tests, below required {min_tests}")
    if failures > 0:
        reasons.append(f"{failures} test(s) failed")
    if errors > 0:
        reasons.append(f"{errors} test error(s)")
    if skipped > 0:
        reasons.append(f"{skipped} required test(s) skipped")
    if tests > 0 and passed <= 0 and not reasons:
        reasons.append("no passing tests")
    return (len(reasons) == 0, reasons)


def evaluate_pytest_result(
    exit_code: int | None, counts: dict, min_tests: int = 1
) -> tuple[bool, list[str]]:
    return _evaluate_test_result(exit_code, counts, min_tests, "pytest")


def run_pytest(
    test_paths: list[str],
    run_dir: Path | None = None,
    python_executable: str | None = None,
    min_tests: int = 1,
    timeout_seconds: int = 300,
    extra_env: dict[str, str] | None = None,
) -> dict:
    if run_dir is None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        run_dir = RUNS_DIR / f"{stamp}-adhoc"
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)

    junit = run_dir / "junit.xml"
    if junit.exists():
        junit.unlink()

    python_exe = python_executable or sys.executable
    command = [python_exe, "-m", "pytest", *list(test_paths), "-q", f"--junitxml={junit}"]
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    started = time.monotonic()
    timed_out = False
    exit_code: int | None = None
    output = ""

    try:
        completed = subprocess.run(
            command,
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
            env=env,
        )
        exit_code = completed.returncode
        output = (completed.stdout or "") + (completed.stderr or "")
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        stdout = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode("utf-8", "replace")
        stderr = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr or b"").decode("utf-8", "replace")
        output = stdout + stderr
    except OSError as exc:
        output = f"failed to launch pytest: {exc}"

    duration = round(time.monotonic() - started, 3)
    output_file = run_dir / "pytest-output.txt"
    output_file.write_text(output, encoding="utf-8")

    commands_log = run_dir / "commands.log"
    with commands_log.open("a", encoding="utf-8") as handle:
        handle.write(
            f"{datetime.now(timezone.utc).isoformat()} exit_code={exit_code} "
            f"cwd={ROOT} cmd={' '.join(command)}\n"
        )

    counts = parse_junit(junit)
    if timed_out:
        passed = False
        reasons = [f"pytest timed out after {timeout_seconds}s"]
    elif exit_code is None:
        passed = False
        reasons = ["pytest could not start"]
    else:
        passed, reasons = evaluate_pytest_result(exit_code, counts, min_tests=min_tests)

    return {
        "passed": passed,
        "exit_code": exit_code,
        "counts": counts,
        "reasons": reasons,
        "timed_out": timed_out,
        "duration_sec": duration,
        "command": command,
        "junit": str(junit),
        "output_file": str(output_file),
        "run_dir": str(run_dir),
    }


def _pnpm_command(*args: str) -> list[str]:
    base = ["corepack", "pnpm", *args]
    if os.name == "nt":
        return ["cmd", "/d", "/s", "/c", *base]
    return base


def _run_step(
    name: str,
    command: list[str],
    cwd: Path,
    run_dir: Path,
    output_file: str | None = None,
    timeout_seconds: int = 240,
) -> dict:
    started = time.monotonic()
    timed_out = False
    exit_code: int | None = None
    output = ""
    try:
        completed = subprocess.run(
            command,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
        exit_code = completed.returncode
        output = (completed.stdout or "") + (completed.stderr or "")
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        stdout = (
            exc.stdout
            if isinstance(exc.stdout, str)
            else (exc.stdout or b"").decode("utf-8", "replace")
        )
        stderr = (
            exc.stderr
            if isinstance(exc.stderr, str)
            else (exc.stderr or b"").decode("utf-8", "replace")
        )
        output = stdout + stderr
    except OSError as exc:
        output = f"failed to launch command: {exc}"

    duration = round(time.monotonic() - started, 3)
    if output_file:
        (run_dir / output_file).write_text(output, encoding="utf-8")
    with (run_dir / "commands.log").open("a", encoding="utf-8") as handle:
        handle.write(
            f"{datetime.now(timezone.utc).isoformat()} exit_code={exit_code} "
            f"cwd={cwd} cmd={' '.join(command)}\n"
        )
    return {
        "name": name,
        "command": " ".join(command),
        "exit_code": exit_code,
        "timed_out": timed_out,
        "duration_sec": duration,
        "output": output,
    }


def run_frontend_task(task_id: str, spec: dict, run_dir: Path) -> dict:
    run_dir.mkdir(parents=True, exist_ok=True)
    steps: list[dict] = []
    all_passed = True
    reasons: list[str] = []
    totals = {"tests": 0, "passed": 0, "failed": 0, "errors": 0, "skipped": 0}

    for package in spec.get("typecheck_packages", []):
        short = package.rsplit("/", 1)[-1]
        step = _run_step(
            f"typecheck:{package}",
            _pnpm_command("--filter", package, "typecheck"),
            FRONTEND_DIR,
            run_dir,
            output_file=f"typecheck-{short}.txt",
        )
        step["passed"] = step["exit_code"] == 0 and not step["timed_out"]
        if not step["passed"]:
            all_passed = False
            reasons.append(f"typecheck {package} failed (exit={step['exit_code']})")
        steps.append(step)

    for package_spec in spec["test_packages"]:
        package = package_spec["package"]
        junit_path = run_dir / package_spec["junit"]
        if junit_path.exists():
            junit_path.unlink()
        step = _run_step(
            f"tests:{package}",
            _pnpm_command(
                "--filter",
                package,
                "exec",
                "vitest",
                "run",
                "--reporter=junit",
                f"--outputFile={junit_path.resolve().as_posix()}",
            ),
            FRONTEND_DIR,
            run_dir,
            output_file=package_spec["output"],
        )
        counts = parse_junit(junit_path)
        step["counts"] = {
            "tests": counts["tests"],
            "passed": max(
                counts["tests"] - counts["failures"] - counts["errors"] - counts["skipped"],
                0,
            ),
            "failed": counts["failures"],
            "errors": counts["errors"],
            "skipped": counts["skipped"],
        }
        passed, test_reasons = _evaluate_test_result(
            step["exit_code"], counts, package_spec["min_tests"], "vitest"
        )
        if step["timed_out"]:
            passed = False
            test_reasons.append("vitest timed out")
        step["passed"] = passed
        step["reasons"] = test_reasons
        step["junit"] = str(junit_path.relative_to(ROOT)).replace("\\", "/")
        totals["tests"] += counts["tests"]
        totals["passed"] += step["counts"]["passed"]
        totals["failed"] += counts["failures"]
        totals["errors"] += counts["errors"]
        totals["skipped"] += counts["skipped"]
        if not passed:
            all_passed = False
            reasons.extend(f"{package}: {reason}" for reason in test_reasons)
        steps.append(step)

    build_package = spec["build_package"]
    artifact = ROOT / spec["build_artifact"]
    if artifact.exists():
        artifact.unlink()
    step = _run_step(
        f"build+typecheck:{build_package}",
        _pnpm_command("--filter", build_package, "build"),
        FRONTEND_DIR,
        run_dir,
        output_file="build-consumer.txt",
    )
    artifact_size = artifact.stat().st_size if artifact.exists() else 0
    build_reasons: list[str] = []
    if step["timed_out"]:
        build_reasons.append("build timed out")
    if step["exit_code"] != 0:
        build_reasons.append(f"build exited {step['exit_code']}")
    if artifact_size <= 0:
        build_reasons.append(f"build artifact missing or empty: {spec['build_artifact']}")
    step["passed"] = not build_reasons
    step["reasons"] = build_reasons
    step["artifact"] = spec["build_artifact"]
    step["artifact_size"] = artifact_size
    if build_reasons:
        all_passed = False
        reasons.extend(build_reasons)
    steps.append(step)

    frontend_min_tests = int(spec.get("frontend_min_tests", spec["min_tests"]))
    if totals["tests"] < frontend_min_tests:
        all_passed = False
        reasons.append(
            f"collected {totals['tests']} frontend tests, below required {frontend_min_tests}"
        )

    exit_code = 0
    if not all_passed:
        exit_code = next(
            (int(s["exit_code"]) for s in steps if isinstance(s["exit_code"], int) and s["exit_code"] != 0),
            1,
        )
    return {
        "passed": all_passed,
        "exit_code": exit_code,
        "counts": totals,
        "reasons": reasons,
        "duration_sec": round(sum(float(s["duration_sec"]) for s in steps), 3),
        "steps": steps,
        "command": [s["command"] for s in steps],
    }


def run_fullstack_task(task_id: str, spec: dict, run_dir: Path) -> dict:
    """Run backend pytest and frontend checks into one combined evidence set."""
    run_dir.mkdir(parents=True, exist_ok=True)
    backend = run_pytest(
        spec["tests"],
        run_dir=run_dir,
        min_tests=int(spec.get("backend_min_tests", 1)),
        timeout_seconds=int(spec.get("backend_timeout_seconds", 300)),
        extra_env=spec.get("env"),
    )
    frontend = run_frontend_task(task_id, spec, run_dir)

    backend_counts = {
        "tests": int(backend["counts"].get("tests", 0) or 0),
        "passed": max(
            int(backend["counts"].get("tests", 0) or 0)
            - int(backend["counts"].get("failures", 0) or 0)
            - int(backend["counts"].get("errors", 0) or 0)
            - int(backend["counts"].get("skipped", 0) or 0),
            0,
        ),
        "failed": int(backend["counts"].get("failures", 0) or 0),
        "errors": int(backend["counts"].get("errors", 0) or 0),
        "skipped": int(backend["counts"].get("skipped", 0) or 0),
    }
    junit_path = Path(backend["junit"])
    backend_step = {
        "name": "pytest",
        "command": " ".join(backend["command"]),
        "exit_code": backend["exit_code"],
        "timed_out": backend.get("timed_out", False),
        "duration_sec": backend["duration_sec"],
        "passed": backend["passed"],
        "reasons": list(backend["reasons"]),
        "counts": backend_counts,
        "junit": str(junit_path.relative_to(ROOT)).replace("\\", "/")
        if junit_path.exists()
        else None,
    }

    counts = {
        key: backend_counts[key] + int(frontend["counts"].get(key, 0) or 0)
        for key in ("tests", "passed", "failed", "errors", "skipped")
    }
    reasons = list(backend["reasons"]) + list(frontend["reasons"])
    all_passed = bool(backend["passed"] and frontend["passed"])
    if counts["tests"] < int(spec["min_tests"]):
        all_passed = False
        reasons.append(
            f"collected {counts['tests']} combined tests, below required {spec['min_tests']}"
        )
    exit_code = 0
    if not all_passed:
        exit_code = next(
            (
                int(step["exit_code"])
                for step in [backend_step, *frontend["steps"]]
                if isinstance(step.get("exit_code"), int) and step["exit_code"] != 0
            ),
            1,
        )
    extra_evidence = {}
    pytest_output = run_dir / "pytest-output.txt"
    if pytest_output.exists():
        extra_evidence["pytest_output"] = str(pytest_output.relative_to(ROOT)).replace("\\", "/")
    return {
        "passed": all_passed,
        "exit_code": exit_code,
        "counts": counts,
        "reasons": reasons,
        "duration_sec": round(float(backend["duration_sec"]) + float(frontend["duration_sec"]), 3),
        "steps": [backend_step, *frontend["steps"]],
        "command": [" ".join(backend["command"]), *frontend["command"]],
        "extra_evidence": extra_evidence,
    }


def _write_frontend_evidence(
    task_id: str, spec: dict, run_id: str, run_dir: Path, result: dict
) -> dict:
    counts = result["counts"]
    status = "passed" if result["passed"] else "failed"
    now = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    steps = [
        {key: value for key, value in step.items() if key != "output"}
        for step in result["steps"]
    ]
    junit_files = [
        step["junit"]
        for step in result["steps"]
        if step.get("junit") and (ROOT / step["junit"]).exists()
    ]
    report = {
        "schema": 1,
        "design": "2.6.1",
        "task_id": task_id,
        "title": spec["title"],
        "run_id": run_id,
        "status": status,
        "mode": spec["mode"],
        "timestamp": now,
        "command": " && ".join(result["command"]),
        "exit_code": result["exit_code"],
        "counts": counts,
        "reasons": result["reasons"],
        "duration_sec": result["duration_sec"],
        "boundaries": spec["boundaries"],
        "steps": steps,
        "evidence": {
            "report_md": str((run_dir / "report.md").relative_to(ROOT)).replace("\\", "/"),
            "report_json": str((run_dir / "report.json").relative_to(ROOT)).replace("\\", "/"),
            "commands_log": str((run_dir / "commands.log").relative_to(ROOT)).replace("\\", "/"),
            "junit": junit_files[0] if junit_files else None,
            "junit_files": junit_files,
            "build_artifact": spec["build_artifact"],
            **result.get("extra_evidence", {}),
        },
    }
    (run_dir / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    lines = [
        f"# 验收证据：{task_id}",
        "",
        f"- 状态：{status}",
        f"- 任务：{spec['title']}",
        f"- 时间：{now}",
        f"- 模式：{spec['mode']}（{spec.get('mode_desc', '真实执行前端测试、类型检查与生产构建')}）",
        f"- 实测计数：tests={counts['tests']}, passed={counts['passed']}, failed={counts['failed']}, errors={counts['errors']}, skipped={counts['skipped']}, duration={result['duration_sec']}s",
        f"- 总退出码：{result['exit_code']}",
        "",
        "## 步骤结果",
        "",
        "| 步骤 | 退出码 | 通过 | 耗时(s) | 说明 |",
        "|---|---|---|---|---|",
    ]
    for step in result["steps"]:
        if "counts" in step:
            detail = (
                f"tests={step['counts']['tests']}, passed={step['counts']['passed']}, "
                f"failed={step['counts']['failed']}, skipped={step['counts']['skipped']}"
            )
        elif step.get("artifact"):
            detail = f"artifact={step['artifact']} ({step['artifact_size']} bytes)"
        else:
            detail = "typecheck"
        if step.get("reasons"):
            detail = f"{detail}; {'; '.join(step['reasons'])}"
        lines.append(
            f"| {step['name']} | {step['exit_code']} | {'yes' if step['passed'] else 'no'} | "
            f"{step['duration_sec']} | {detail} |"
        )
    lines.extend(["", "## 失败/未通过原因", ""])
    if result["reasons"]:
        lines.extend(f"- {reason}" for reason in result["reasons"])
    else:
        lines.append("- 无")
    lines.extend(["", "## 证据文件", ""])
    for label, rel in report["evidence"].items():
        if isinstance(rel, list):
            for item in rel:
                lines.append(f"- {label}: `{item}`")
        elif rel:
            lines.append(f"- {label}: `{rel}`")
    lines.extend(["", "## 范围边界", ""])
    lines.extend(f"- {item}" for item in spec["boundaries"])
    lines.append("")
    (run_dir / "report.md").write_text("\n".join(lines), encoding="utf-8")
    return report


def _write_evidence(task_id: str, spec: dict, run_id: str, run_dir: Path, result: dict) -> dict:
    counts = result["counts"]
    tests = int(counts.get("tests", 0) or 0)
    failures = int(counts.get("failures", 0) or 0)
    errors = int(counts.get("errors", 0) or 0)
    skipped = int(counts.get("skipped", 0) or 0)
    passed_count = max(tests - failures - errors - skipped, 0)
    status = "passed" if result["passed"] else "failed"
    now = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

    report = {
        "schema": 1,
        "design": "2.6.1",
        "task_id": task_id,
        "title": spec["title"],
        "run_id": run_id,
        "status": status,
        "mode": spec["mode"],
        "timestamp": now,
        "command": " ".join(result["command"]),
        "exit_code": result["exit_code"],
        "counts": {
            "tests": tests,
            "passed": passed_count,
            "failed": failures,
            "errors": errors,
            "skipped": skipped,
        },
        "reasons": result["reasons"],
        "duration_sec": result["duration_sec"],
        "boundaries": spec["boundaries"],
        "evidence": {
            "report_md": str((run_dir / "report.md").relative_to(ROOT)).replace("\\", "/"),
            "report_json": str((run_dir / "report.json").relative_to(ROOT)).replace("\\", "/"),
            "junit": str(Path(result["junit"]).relative_to(ROOT)).replace("\\", "/")
            if Path(result["junit"]).exists()
            else None,
            "pytest_output": str(Path(result["output_file"]).relative_to(ROOT)).replace("\\", "/"),
            "commands_log": str((run_dir / "commands.log").relative_to(ROOT)).replace("\\", "/"),
        },
    }
    (run_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    lines = [
        f"# 验收证据：{task_id}",
        "",
        f"- 状态：{status}",
        f"- 任务：{spec['title']}",
        f"- 时间：{now}",
        f"- 模式：{spec['mode']}（真实执行 pytest 子进程）",
        f"- 命令：`{' '.join(result['command'])}`",
        f"- 退出码：{result['exit_code']}",
        f"- 计数：tests={tests}, passed={passed_count}, failed={failures}, errors={errors}, skipped={skipped}, duration={result['duration_sec']}s",
        "",
        "## 失败/未通过原因",
        "",
    ]
    if result["reasons"]:
        lines.extend(f"- {reason}" for reason in result["reasons"])
    else:
        lines.append("- 无")
    lines.extend(["", "## 证据文件", ""])
    for label, rel in report["evidence"].items():
        lines.append(f"- {label}: `{rel}`")
    lines.extend(["", "## 范围边界", ""])
    lines.extend(f"- {item}" for item in spec["boundaries"])
    lines.append("")
    (run_dir / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--task")
    group.add_argument("--fault")
    group.add_argument("--stage")
    parser.add_argument("--run-id")
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)

    if args.task is None and args.fault is None and args.stage is None:
        parser.error("one of --task, --fault or --stage is required")

    if args.task is not None:
        target_id = args.task
        spec = TASK_SPECS.get(args.task)
        missing_label = f"task {args.task}"
    elif args.fault is not None:
        target_id = args.fault
        spec = FAULT_SPECS.get(args.fault)
        missing_label = f"fault {args.fault}"
    else:
        print(
            f"ERROR: no verification mapping for --stage {args.stage} in current baseline",
            file=sys.stderr,
        )
        return 2

    if spec is None:
        print(
            f"ERROR: no verification mapping for {missing_label}",
            file=sys.stderr,
        )
        return 2

    default_suffix = target_id.lower()
    run_id = args.run_id or (
        datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + default_suffix
    )
    if not re.fullmatch(r"[A-Za-z0-9._-]+", run_id):
        print("ERROR: run-id must contain only letters, digits, dot, underscore or dash", file=sys.stderr)
        return 2
    run_dir = RUNS_DIR / run_id

    if spec.get("runner") == "frontend":
        result = run_frontend_task(target_id, spec, run_dir)
        report = _write_frontend_evidence(target_id, spec, run_id, run_dir, result)
    elif spec.get("runner") == "fullstack":
        result = run_fullstack_task(target_id, spec, run_dir)
        report = _write_frontend_evidence(target_id, spec, run_id, run_dir, result)
    else:
        result = run_pytest(
            spec["tests"],
            run_dir=run_dir,
            min_tests=spec["min_tests"],
            timeout_seconds=int(spec.get("timeout_seconds", 300)),
            extra_env=spec.get("env"),
        )
        report = _write_evidence(target_id, spec, run_id, run_dir, result)

    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        mark = "PASS" if result["passed"] else "FAIL"
        counts = report["counts"]
        print(
            f"[{mark}] {target_id} {spec['title']} - "
            f"tests={counts['tests']} passed={counts['passed']} failed={counts['failed']} "
            f"errors={counts['errors']} skipped={counts['skipped']}"
        )
        if result["reasons"]:
            print("reasons: " + "; ".join(result["reasons"]))
        print(f"report: {report['evidence']['report_md']}")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
