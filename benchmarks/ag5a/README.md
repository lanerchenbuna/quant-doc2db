# AG5a 跨页首页表头锚点、PDF 单元格几何证据块与兼容补丁档案

2026-12-02。本目录保存 `AG5a` 针对 `AG4b` 定位的两类确定性证据绑定瓶颈（长研报附录缺失首页表头 27 字段 + PDF 窄列折行表格交错 8 字段）交付后的源码逆向恢复补丁与兼容性登记。

- `reconstruct-ag4b.patch`：将当前 `AG5a` 运行时精确逆向还原至 `AG4a/AG4b` 冻结源码树（`4701b2a86fe8f101a5879748df69bce1808fffec953e06c8845d57dff29de60e`），确保 `./scripts/reproduce_ag4b.sh`、`AG3`、`AG2`、`AG1` 及全部财务归档零 API 可复现。
- `financial-compatibility.json`：登记 `AG5a`（`f88becd8b13817d25bab6398fc5c073ec91ecd5d0ed650721f46016702f922e3`）至 `AG4b` 的过渡哈希与补丁 SHA-256。
