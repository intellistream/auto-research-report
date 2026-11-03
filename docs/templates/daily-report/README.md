# 固定十章日报初版模板

当前要求已实现为[Card聚类与日报组装](../../daily-report-assembly.md)，入口 `sage-daily assemble-report`。接收字段是依据上游承诺推测的目标扩展，见[目标接口](../../contracts/daily-report.md)，不是声称上游已经接通。

- [report-template.md](report-template.md)：固定十章和每项三段正文；模板中的占位不是真实日报。
- [fields-and-assembly.md](fields-and-assembly.md)：上游原文保留、动态分组、程序排序与填图规则。
- [flow/README.md](flow/README.md)：第二章固定母版与编号工具，日常只更新编号区。
- [可运行离线样例](../../../examples/daily-report/README.md)：批次、模型替身、Schema与命令。

运行全程自动；模型只做同章动态导语、分组/二级标题和整报归纳，程序完成其余确定性步骤。程序通过不代表分组或归纳语义已验证。原模板早于当前职责的四字段、固定组目录、二次审核与人工返修约定均以本版本替代。
