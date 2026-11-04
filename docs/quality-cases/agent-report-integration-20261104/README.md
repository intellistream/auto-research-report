# Agent → 十章日报集成归档

结论与执行边界见[集成实测](../../agent-report-integration-20261104.md)。

- `artifacts.json.gz`：gzip JSON，格式 `file-bytes-base64-v1`；`files` 将相对路径映射为原始字节的 base64，保留原始换行和 Word 等二进制文件。
- `sha256.json`：归档、每个文件及验证时生产实现文件的 SHA-256。
- `audit.json`：一条命令完整运行的程序审计结果；不作模型语义正确率声明。

归档包含 `snapshot.json`、`upstream/`、`live-report/`、`full-chain/`、`audit.py` 与 `audit.json`。独立交接首份输出与最终单命令输出都保留；不是重抽答案后的最佳结果集合。运行状态、未确认项和预算失败保留。没有个人密钥，环境配置不入库。

`audit.py` 使用仓库公开契约、分类凭据检查和导出检查验证 `full-chain/*/*/daily-report`，解包后可在安装本项目的环境中运行。它不重写 Card，也不重新调用模型。
