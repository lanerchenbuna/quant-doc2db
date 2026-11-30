# 贡献指南

欢迎提交可复现的问题和改进。请先阅读 [README](README.md)、[使用指南](docs/guides/financial.md) 和 [Benchmark](docs/evaluation/README.md)，确认支持范围与当前限制。

目录与依赖方向见 [仓库结构](docs/development/layout.md)，维护工具入口见 [脚本导航](scripts/README.md)。产品代码放在 `src/quant_doc2db/`；仓库脚本按职责使用完整包名导入，并从根目录以 `python -m scripts.<group>.<tool>` 运行。

## 提交问题或修改

1. 在 Issue 中附上版本、命令、核验原因及公开财报链接。敏感材料和凭据请留在本地。
2. 说明具体的触发条件、预期行为和实际行为。修复应覆盖相同口径的正反例，避免针对公司名称写特例。
3. PR 描述应包含改动原因与实际运行的验证命令。没有原件或依赖服务时，应明确哪些检查尚未运行。

本公开快照聚焦可运行代码和可复现实验。可先完成以下验证：

```sh
uv sync --locked --no-dev
uv run --locked --no-dev quant-doc2db quickstart
./scripts/reproduce_cn_research.sh --improved
```

修改抽取、证据或修复逻辑时，再运行相应原件回放，并比较实际字段、证据、门禁与正确字段丢失情况。新结果另存，避免覆盖冻结标签或历史输出。原件下载条件见 [Benchmark](docs/evaluation/README.md)。

## 必须保留的约束

- 金额采用十进制字符串与 `Decimal`，不得通过 `float` 中转。
- 每个金额或语义声明都需要可回读的原文证据；不得倒推数字配平。
- 修复创建新候选版本，重跑完整核验；模型不能直接授权发布。
- 市场公开时间与系统可见时间分开，历史快照不能随新结果变化。
- 已发布 SQL 迁移与冻结规则只追加新版本。
- 不提交密钥、`.env`、私有报告、完整原始财报、数据库、缓存或模型权重。公开夹具须有可再利用的来源，合成样例应标明。

提交贡献即表示同意该贡献按项目的 [Apache-2.0](LICENSE) 许可证分发。安全问题请参阅 [SECURITY.md](SECURITY.md)。
