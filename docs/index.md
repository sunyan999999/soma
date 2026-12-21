# SOMA Documentation

Welcome to the SOMA documentation. SOMA (Somatic Wisdom Architecture) is a lightweight, pluggable cognitive framework that gives AI agents the ability to think with wisdom — not just retrieve with memory.

## Getting Started

- **[Product Overview (zh)](product-overview_zh.md)** — Plain-language guide for non-technical users
- **[Quick Start](quickstart.md)** — 5 minutes to your first wisdom-powered answer
- **[Philosophy](philosophy.md)** — Understand the "Framework First" design
- **[Architecture](architecture.md)** — Module map, data flow, database schema

## Reference

- **[API Reference](api/)** — Complete method signatures and examples (updated for v2.0.62)
- **[Customization Guide](guides/customization.md)** — Custom frameworks, storage backends, LLM config
- **[Best Practices](guides/best-practices.md)** — Production patterns, tuning, security, observability
- **[Integrations](guides/integrations.md)** — LangChain, LlamaIndex, CrewAI, AutoGen, MCP
- **[Enterprise Guide](guides/enterprise.md)** — RBAC, audit logging, SSO, private deployment, SOC2
- **[Memory Recency](guides/memory-recency.md)** — Recency decay vs `max_age_days` vs `is_stale`: which one to rely on
- **[Operations & Diagnostics (zh)](guides/operations_zh.md)** — `soma doctor`, `layered_compression`, `consolidate_profiles`
- **[Layered Memory (zh)](guides/layered-memory_zh.md)** — L1 / L2 / L3 运维
- **[Namespace Convention (zh)](guides/namespace-convention_zh.md)** — 语义命名空间约定
- **[Activation Determinism (zh)](guides/activation-determinism_zh.md)** — 激活确定性

## Contributing

- **[Contributing Guide](contributing.md)** — How to contribute
- **[Changelog](changelog.md)** — Version history

## v1.1.4 — Zhongdao Closed Loop

- **[v1.1.2 介绍 (中文)](SOMA_v1.1.2_介绍_CN.html)** — 中道引擎（v1.1.2 原版）
- **[v1.1.2 Introduction (EN)](SOMA_v1.1.2_Introduction_EN.html)** — The Zhongdao Engine (v1.1.2 original)
- **[v1.1.4 升级说明 (中文)](../deploy/v1.1.4/UPGRADE_v1.1.4_零熵智库.md)** — 中道引擎闭环：效果追踪+自动调参+趋势图+归档
- **[中道引擎测试报告](zhongdao_report.md)** — Qoder 零熵智库部署测试报告

## Papers

- **[SOMA: Intelligence Transcends Memory (EN)](Sun%20Yan%EF%BC%9ASOMA%20-%20Intelligence%20Transcends%20Memory,%20a%20Framework-Prioritized%20Cognitive%20Architecture%20for%20AI%20Agents.pdf)** — English paper
- **[SOMA：智慧超越记忆 (中文)](%E5%AD%99%E5%B2%A9%EF%BC%9ASOMA%E2%80%94%E2%80%94%E6%99%BA%E6%85%A7%E8%B6%85%E8%B6%8A%E8%AE%B0%E5%BF%86%EF%BC%8C%E4%B8%BAAI%20Agent%E6%9E%84%E5%BB%BA%E7%9A%84%E6%A1%86%E6%9E%B6%E4%BC%98%E5%85%88%E5%BC%8F%E8%AE%A4%E7%9F%A5%E6%9E%B6%E6%9E%84.pdf)** — 中文论文

---

# SOMA 文档

欢迎来到 SOMA 文档。SOMA（体悟式智慧架构）是一个轻量、可拔插的认知框架，赋予 AI Agent 智者般的思维能力——不只是检索记忆，而是真正地思考。

## 入门

- **[产品说明（给普通用户）](product-overview_zh.md)** — 不用技术术语，讲清 SOMA 解决什么问题、三种场景对比
- **[快速开始](quickstart.md)** — 5 分钟获得你的第一个智慧驱动答案
- **[核心理念](philosophy.md)** — 理解「框架优先」的设计哲学
- **[架构手册](architecture.md)** — 模块地图、数据流、数据库 Schema

## 参考

- **[API 参考](api/)** — 完整方法签名与示例（已更新至 v2.0.62）
- **[自定义指南](guides/customization.md)** — 自定义框架、存储后端、LLM 配置
- **[最佳实践](guides/best-practices.md)** — 生产模式、调优、安全、可观测性
- **[集成指南](guides/integrations.md)** — LangChain、LlamaIndex、CrewAI、AutoGen、MCP
- **[企业部署指南](guides/enterprise.md)** — RBAC、审计日志、SSO、私有部署、SOC2
- **[记忆时效](guides/memory-recency_zh.md)** — 近因衰减 / max_age_days / is_stale 三层分工，该依赖哪一层
- **[运维与自检](guides/operations_zh.md)** — `soma doctor`、`layered_compression`、`consolidate_profiles`
- **[分层记忆运维](guides/layered-memory_zh.md)** — L1 / L2 / L3
- **[语义命名空间约定](guides/namespace-convention_zh.md)**
- **[激活确定性](guides/activation-determinism_zh.md)**

## 贡献

- **[贡献指南](contributing.md)** — 如何贡献
- **[变更日志](changelog.md)** — 版本历史

## v1.1.4 — 中道引擎闭环

- **[v1.1.2 介绍 (中文)](SOMA_v1.1.2_介绍_CN.html)** — 中道引擎（v1.1.2 原版）
- **[v1.1.2 Introduction (EN)](SOMA_v1.1.2_Introduction_EN.html)** — The Zhongdao Engine (v1.1.2 original)
- **[v1.1.4 升级说明 (中文)](../deploy/v1.1.4/UPGRADE_v1.1.4_零熵智库.md)** — 中道引擎闭环：效果追踪+自动调参+趋势图+归档
- **[中道引擎测试报告](zhongdao_report.md)** — Qoder 零熵智库部署测试报告

## 论文

- **[SOMA：智慧超越记忆 (中文)](%E5%AD%99%E5%B2%A9%EF%BC%9ASOMA%E2%80%94%E2%80%94%E6%99%BA%E6%85%A7%E8%B6%85%E8%B6%8A%E8%AE%B0%E5%BF%86%EF%BC%8C%E4%B8%BAAI%20Agent%E6%9E%84%E5%BB%BA%E7%9A%84%E6%A1%86%E6%9E%B6%E4%BC%98%E5%85%88%E5%BC%8F%E8%AE%A4%E7%9F%A5%E6%9E%B6%E6%9E%84.pdf)** — 孙岩，SOMA 体悟式智慧架构学术论文
- **[SOMA: Intelligence Transcends Memory (EN)](Sun%20Yan%EF%BC%9ASOMA%20-%20Intelligence%20Transcends%20Memory,%20a%20Framework-Prioritized%20Cognitive%20Architecture%20for%20AI%20Agents.pdf)** — Sun Yan, English paper
