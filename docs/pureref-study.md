# PureRef 参考画布调查与排列修复

调查日期：2026-11-02。范围是官方功能行为、Windows 便携包静态线索，以及 LumiPin 排列问题的独立实现。未安装或执行 PureRef，未恢复完整源码；不是所有功能的运行时验证。

## 获取与证据

- 从 [官网下载页](https://www.pureref.com/download.php) 的免费试用流程获取 `PureRef-2.1.3_x64.zip`，24,576,323 字节。
- ZIP SHA-256：`8ed37528fb4a62eed9bd4731c86b98bfff2c268ea8fd264657ce547cdcee843d`。
- EXE SHA-256：`2ef7b6ea28857694d54125ae5813a75d38d5170bb8565cc38168fb80819aaa76`。
- REA 包清单证据：`ev_a02030b347cc5bc0dc90b79fa5b0550ff9e33ff7fd29e9db610426b55bb25431`。
- REA 安全解包证据：`ev_f94984c77d6c38268f37a0cee7f110335e7a52285114e33e2999fb4a69ec97e9`。
- 便携包含 Qt6Core/Gui/Widgets/Network/Sql/Svg、SQLite 插件及图像格式插件；第三方声明包含 ImageMagick。
- 原生反编译受限：REA 返回 `provider_unavailable`，当前 Ghidra/IDA 未配置、Hopper 不支持此 Windows 主机。因此没有把排列函数反编译成伪代码。
- 补充使用普通 Python 读取 EXE 的 ASCII 字节串，属于独立静态检查，不冒充 REA 反编译证据；只证明相关文本存在，不能据此断言实际调用链。

## 功能拆解与可借鉴实现

| 功能 | 已获得的证据 | LumiPin 的实现选择 / 尚未确认部分 |
|---|---|---|
| 无限画布、缩放、平移、图元选择 | EXE 含 `QGraphicsScene/View` 构造、变换、中心定位和拖放事件符号，例如文件偏移 `0x137a58e`、`0x137a7e2` | 现有 QGraphicsScene/View 方向一致；无需为了排列问题重写渲染框架。PureRef 的实际刷新策略仍未知。 |
| 智能排列 | [官方排列说明](https://www.pureref.com/handbook/images/organize/) 明确 Optimal 尝试适配当前窗口尺寸，且区分排列与尺寸归一化 | 保留图像比例和相对大小，独立比较行、列及空隙回填方案，最大化完整显示时的统一缩放。不声称复刻了它的私有算法。 |
| 视角与画布边界 | [官方 Canvas 说明](https://www.pureref.com/handbook/canvas/) 将 Optimize canvas、Focus canvas、Reset zoom 分开 | LumiPin 的「智能排列」同时整理并聚焦目标；「适应」只改变视角。多选目标不受远处其他图片干扰。 |
| 图像读取、缓存、后台任务 | `QImageReader::setAllocationLimit` 字符串在 `0x13823d2`；`QPixmapCache::setCacheLimit` 在 `0x138494a`；`QThreadPool` 构造符号在 `0x138936e` | 支持其使用 Qt 图像/缓存/线程池的判断，但具体缓存预算、淘汰算法及线程任务绑定未知。LumiPin 当前保留预览上限和关闭释放，后续大图异步读取可沿此方向完善。 |
| 工程保存 | EXE `0xc82c10` 含 `SceneSerializerSqlite::DBType` 与 `migrateDb(QSqlDatabase...)` 字符串，包内有 SQLite 插件 | 提供 SQLite 场景序列化的强线索；实际表结构、版本迁移和事务边界尚未读取。LumiPin 继续使用已验证的嵌图 ZIP + 原子替换，不因此宣称兼容 `.pur`。 |
| 分组、层级、笔记、绘图 | [官方功能说明](https://www.pureref.com/handbook/features/) 描述分组/层级及附属绘图、笔记 | 可用父子图元和文档树实现；这是我们的设计建议，未恢复其内部类模型。本轮不新增这些功能。 |
| 置顶、鼠标穿透、独立浮图 | 同一官方功能页描述应用定向置顶、穿透与 Overlay mode | LumiPin 已有置顶与独立贴图基础；穿透/绑定特定应用需要单独做焦点与退出方式验证，不能仅凭菜单描述照搬。 |
| GIF 播放与逐帧查看 | 同一官方功能页描述播放控制和取帧 | 建议按需解码、有限帧缓存、隐藏暂停；PureRef 的具体解码和缓存方案未确认。本轮不增加 GIF 播放。 |
| 撤销与恢复 | 未找到足以确认其撤销架构的证据 | LumiPin 保留自己的 QUndoStack、最近 50 步和关闭恢复机制；不把静态搜索未命中解释为 PureRef 没有该能力。 |

## 本轮修复

旧算法固定 `ceil(sqrt(n))` 列，6 张横图始终 3 列 2 行。它完全忽略视口比例，所以在竖窗口中图片偏小。

新算法在有限候选中选取最大完整可见缩放：行列互换、不同分行数量、尺寸排序、空隙回填。不裁切、不拉伸、不修改相对大小；保持间隙。小批量枚举列数，大批量限制候选数。矩形装箱存在组合复杂度，本实现是有界启发式，并不保证任意输入的数学全局最优。

同类 6 张 400×225 图片、800×1070 视口的几何复现：旧 3×2 布局缩放约 0.641，新 2×3 约 0.980，图片显示面积约为旧版 2.34 倍。这是固定测试场景的几何结果，不代表所有图片组合。

验证涵盖横/竖窗口、混合大小、互不重叠、完整可见、重复排列无漂移、撤销重做、多选不移动其他图片、1000 图。计算采样约：6 图 0.85 ms、100 图 22 ms、1000 图 220 ms，属于本机单次算法测量，不是实际鼠标响应延迟。
