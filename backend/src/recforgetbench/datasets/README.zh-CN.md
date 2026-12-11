# A 模块：数据集服务

实现基准是用户提供的《AfterRec-A模块设计-中文精简版》中的数据集设计及
`DATA_RECOMMENDATION.zh-CN.md` 第 2、3 节。这里提供 Python 服务接口，不绑定 HTTP。
未修改 core、api、recsys、前端、仓库依赖和外部 tests；代码不捆绑原始数据；当前唯一初始数据集为显式登记的 All Beauty，运行产物放在忽略的 `.local/` 下。

## 使用入口

从仓库根目录设置 `PYTHONPATH=backend/src`，再调用：

```python
# 数据接入与管理
from recforgetbench.datasets import DatasetService

service = DatasetService("/自行选择的可写目录/afterrec-data")

preview = service.preview_dataset({"uri": "/实际路径/interactions.csv"})

result = service.import_dataset(
    file_ref={"uri": "/实际路径/interactions.csv", "format": "csv"},
    mapping={"uid": "user_id", "iid": "item_id", "time": "timestamp"},
    options={
        "name": "用户提供的数据集名称",
        "source": {"name": "数据源名称", "version": "原始来源版本"},
        "timestamp_unit": "s",
        "source_timezone": "UTC",
        "invalid_row_policy": "error",
    },
    request_key="由调用方指定的本次导入请求编号",
)
```

使用标准库 `csv`、`sqlite3`、`zoneinfo` 等，不需要安装 PyTorch、RecBole、Pandas 或新依赖。
`DatasetRef` 既接受现有 core 类型的实例，也接受同字段字典；输出均为可序列化字典。
时间标准化为 UTC Unix 秒，公开 ID 保留为字符串，版本必须显式指定。
本地导入不会上传文件、下载数据或推断不存在的用户/商品属性。

## 接口覆盖表

接口参数与最新设计一致；源码按数据接入与管理、数据清洗、数据划分三类保留简洁注释。

| 公开方法 | 实现功能 |
| --- | --- |
| `get_dataset_template(format, fields=None)` | 生成 CSV/TSV/inter 空表头样板、字段类型与中文说明 |
| `preview_dataset(file_ref, options=None)` | 表头、前十条、类型、格式问题与文件校验值 |
| `import_dataset(file_ref, mapping, options, request_key=None)` | 导入、原件保存、源行回查、稳定事件 ID、内部映射、初始质量报告 |
| `list_datasets(query=None, cursor=None, limit=100)` | 搜索数据集和版本摘要 |
| `list_dataset_versions(dataset_id, cursor=None, limit=100)` | 历史版本、来源版本、处理规则和统计 |
| `get_dataset(dataset_ref)` | 精确版本详情、字段、原件、来源、报告和十条样例 |
| `get_dataset_statistics(dataset_ref)` | 用户、商品、交互、属性表行数、缺失和适用历史长度统计 |
| `get_interactions(dataset_ref, selection=None, cursor=None, limit=100)` | 按交集条件读取稳定 ID 的交互分页 |
| `get_items(dataset_ref, item_ids, fields=None)` | 按请求顺序读取商品属性，报告缺失标识及字段 |
| `get_users(dataset_ref, user_ids, fields=None)` | 按请求顺序读取用户属性，不生成虚构画像 |
| `get_history(dataset_ref, selector, boundary, cursor=None, limit=100)` | 可靠排序、会话保护、排他截止点、固定划分限定、完整历史引用 |
| `export_dataset(dataset_ref, selection=None, format="csv")` | CSV/TSV/inter/JSON 导出及单独的来源元数据文件 |
| `delete_dataset(dataset_ref)` | 引用保护、删除登记和独有受管文件，保留共享文件与输入原件 |
| `validate_dataset(dataset_ref, checks=None)` | 独立质量检查，保存问题、数量、定位与频次报告 |
| `get_quality_report(report_id)` | 读取已保存的检查、导入或清洗报告 |
| `prepare_dataset(dataset_ref, rules, request_key=None)` | 有序执行清洗，新建派生版本，保持记录 ID 和原映射 |
| `create_split(dataset_ref, split_spec, request_key=None)` | 固定成员清单、数量、哈希、排除记录和短组报告 |
| `get_split(split_id)` | 查询已保存划分，不重新划分 |
| `export_split(split_id, format="json")` | JSON/CSV 导出固定成员及规则、版本、校验值 |

以下辅助接口补足数据与下游模块对接，均在本目录内实现：

| 方法 | 用途 |
| --- | --- |
| `get_id_mapping(dataset_ref)` | 获取固定公开 ID 映射及文件引用 |
| `get_record_source(dataset_ref, interaction_id)` | 回查原文件、物理源行、原字段值 |
| `get_history_snapshot(history_ref)` | 核验登记与文件哈希，读取完整冻结历史 |
| `register_reference(dataset_ref, kind, owner_id)` | 外部训练任务、模型、榜单登记版本引用 |
| `release_reference(dataset_ref, kind, owner_id)` | 消费者解除自己登记的外部引用 |

推荐模块的训练、模型加载和打分接口不属于本次数据集实现范围。

## 接入配置

`options` 必填 `name` 和非空的 `source` 对象；其余支持：

- `dataset_id`：可选，为同一数据集接入后续来源版本；缺省按内容和配置生成编号。
- `encoding`：默认 `utf-8-sig`，可读取 UTF-8 BOM。
- `delimiter`：CSV 默认逗号，TSV/inter 默认制表符；需为单个字符。
- `has_header`：默认 `true`。为 `false` 时需显式提供 `fieldnames`。
- `timestamp_unit`：`s/ms/us/ns/iso/datetime`，默认 `s`。
- `source_timezone`：默认 `UTC`；无偏移的日期时间按它解释，不猜测夏令时歧义。
- `timestamp_format`：可选 `datetime.strptime` 格式。
- `invalid_row_policy`：`error`（默认，整次回滚）或 `skip`（保存问题行定位）。
- `seq_separator`：atomic 序列属性的内部间隔，默认空格。
- `sequence_required`：默认 `false`；为 `true` 时每行须有时间或可靠事件顺序。
- `group_by`：默认 `user_id`，也可为 `['user_id', 'sequence_id']` 等字段列表。
- `items`、`users`：已有属性记录数组，或 `{"file_ref": ..., "mapping": ..., "options": ...}`。
  标准属性数组中分别需 `item_id`、`user_id`；没有提供的属性不会补造。

标准交互至少包含 `user_id`、`item_id`，可包含 `interaction_id`、`timestamp`、
`event_order`、`rating`、原数据已有的 `sequence_id` 及自定义映射字段。
已有 `interaction_id` 不重编；缺省用原文件 SHA-256 与源物理行位置生成。
清洗后保留原事件身份和 raw 来源。`rating` 按来源原义保留，不解释为真实点击。

## 搜索、选择和分页

- `list_datasets.query` 允许字符串 `keyword/dataset_id/status`，未知字段报错。
  关键词可匹配历史名称及来源，列表中的名称取最新版本。
- 交互 `selection` 允许 `interaction_ids/user_ids/item_ids/sequence_ids` 列表，及
  `split_id + subset`；所有条件取交集，空列表表示选择空集。
- `subset` 仅为 `train/validation/test`，且划分必须属于同一精确版本。
- 默认按 `interaction_id` 排序；分页大小为 1～1000，末页游标为 `null`。
- 游标绑定查询、页大小和结果快照；条件改变后需从第一页重新查询。
- 重复导入同内容和规范化配置返回已登记版本；同接口内的 `request_key`
  相同且输入相同返回原结果，不同输入返回 `CONFLICT`。

## 数据质量与清洗配置

`validate_dataset` 的 `checks` 可独立指定以下检查；`None` 表示执行默认全部检查，
空对象表示不启用检查：

```python
# 数据清洗
checks = {
    "missing": True,
    "format": True,
    "duplicates": {"fields": ["user_id", "item_id", "timestamp"]},
    "outliers": {"rating": {"min": 1, "max": 5}},
    "frequency": True,
}
```

默认重复检查比较除稳定事件 ID 外的全部标准字段。相同用户商品但不同时间的行为
不是重复事件。检查报告 `valid=false` 代表发现数据问题，和服务调用的 `error` 分开。
导入行级格式错误按导入策略处理，缺失的可选属性及重复事件保留并报告。

`rules` 接受有序规则数组或 `{"steps": [...]}`。支持四类：

```python
# 数据清洗
rules = [
    {"type": "missing", "fields": ["rating"], "action": "drop"},
    {"type": "duplicates", "fields": ["user_id", "item_id", "timestamp"], "keep": "first"},
    {"type": "outliers", "field": "rating", "min": 1, "max": 5, "action": "clip"},
    {"type": "low_frequency", "group_by": "user_id", "min_count": 5, "mode": "iterative"},
    {"type": "low_frequency", "group_by": "item_id", "min_count": 5, "mode": "iterative"},
]
```

- 缺失处理 `action=drop/fill/error`，填充值用 `value` 指定；不可填造用户/商品/会话 ID。
- 去重明确指定事件字段及 `keep=first/last/none`，不允许仅按用户商品组合去重。
  first/last 依据标准记录的稳定 ID 顺序，跨进程及重复执行结果一致。
- 异常规则 `action=drop/clip/error`，阈值为包含边界的 `min/max`。
- 低频按 `group_by` 字段或复合字段统计，`min_count/max_count` 为包含边界的次数。
  `mode=once` 只处理一次，`iterative` 对已出现的迭代约束循环至稳定，类似 RecBole k-core。
- 每个步骤记录处理前后数量；报告同时保存删除事件 ID。已有文件、原版本和原映射不覆盖。
- 创建清洗版本前补齐默认动作并规范化字段及阈值；列表与 `steps` 包装的等价配置
  使用同一幂等指纹。版本及报告中的 `rules` 返回实际采用的完整规则。

## 固定划分

```python
# 数据划分
split_spec = {
    "method": "ratio",
    "group_by": "user_id",
    "order": "chronological",
    "sort_by": ["timestamp", "event_order"],
    "ratios": {"train": 0.8, "validation": 0.1, "test": 0.1},
    "seed": 42,
    "short_group_policy": "error",
}
```

也支持 `method=leave_last`，使用 `holdout={"validation": 1, "test": 1}`，须按时间排序。
`group_by` 可为字段、字段组合或 `None`；随机排序使用稳定记录 ID、种子与稳定组标识。
时间排序要求时间/事件顺序字段，无法可靠消歧时返回 `ORDER_UNDEFINED`。
`sort_by` 只允许 `timestamp/event_order`，不能用商品 ID 或事件 ID 的字典序消除时间歧义。
验证和测试条数按比例向下取整，余数归 Train，不使用 RecBole 默认的短组补位行为。
短组只能显式选 `error/train_only/exclude`，排除成员独立保存；报告列出空集合告警。
报告还保存空集合原因、分区覆盖检查和事件排序检查。`rules` 仅保存实际采用的划分配置，
例如随机比例划分不保存未采用的 `sort_by` 和 `holdout`。

## 历史查询与防泄漏

```python
# 数据接入与管理
selector = {"user_id": "已有用户标识"}
boundary = {"before_timestamp": 1700000000}
```

`before_timestamp / before_interaction_id / before_event_order` 必须三选一，截止点不纳入。
可同时提供 `split_id + subset`，例如只读取固定 Train 成员。
有多场会话时必须指定真实会话条件；时间相同且无可靠次序时拒绝猜测。
使用固定集合时先限定可见成员再排序；验证/测试目标可作为截止锚点，目标本身不进入历史。
每次返回的 `history_ref` 始终指向完整冻结历史；`limit` 只控制当前页。
下游可用 `get_history_snapshot` 读取完整历史，文件被篡改或引用不符时拒绝使用。

## 存储、删除与实现边界

- SQLite 事务保存版本、事件、请求幂等和引用；文件按内容 SHA-256 寻址，不覆盖已有产物。
- 原件、标准记录、映射、来源行、元数据、质量报告、划分和历史清单保存在显式运行目录。
- 导入失败会回滚登记和本次新建文件；并发导入由 SQLite 写事务串行化。
- 清洗版继承原始公开 ID 映射，编号 0 保留为 padding；映射 JSON 中用 `null` 表示 padding，
  不将它混入公开标识。后续模型适配器据此构建自己的张量。
- 删除前检查派生版本、固定划分、历史、导出及已登记的外部任务/模型/榜单。
  拒绝时返回引用类型和编号。消费者需调用引用登记接口才能进入保护范围。
- 无引用版本删除时清理目录内独有文件，保留仍被其他版本使用的原件和映射；
  不修改用户输入文件。版本编号即使删除也不复用。
- 交互分页、按用户历史和商品属性查询由 SQLite 按需读取；整批清洗、质量检查和
  常规整批导出仍会读取选中的记录。预览逐块计算文件哈希，仅解析前十条，避免整份文件
  同时占用内存。All Beauty 的首次导入采用流式 gzip JSONL。服务不在导入模块或创建服务时
  自动添加数据，也不承担推荐训练、HTTP 或页面操作。
- 参考的是本地 RecBole 1.2.1 的 atomic 类型、padding ID 和分组处理思路，代码在本模块
  使用标准库重新实现，没有直接复制第三方源码。

## 验证

无需额外测试依赖，从仓库根目录执行：

```bash
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=backend/src python3 -B -m unittest discover \
  -s backend/src/recforgetbench/datasets/tests -t backend/src -v
```

全部测试样例在 `datasets/` 下临时生成并销毁，不下载、不保留具体数据集。
测试包含公开接口、事务回滚、重启读取、并发去重、游标绑定、短组策略、时间消歧、
验证测试集隔离、会话边界、完整历史快照、文件篡改检查和删除保护。


## 唯一初始数据集：All Beauty

初始数据集的来源、实际规模、字段映射、初始化和状态查询命令见
[ALL_BEAUTY.zh-CN.md](ALL_BEAUTY.zh-CN.md)。新增两个公开方法：

- `initialize_all_beauty(reviews_file_ref, metadata_file_ref, request_key=None)`：在同一事务中
  导入指定两份压缩 JSONL 并登记唯一初始版本；同文件重复调用返回原版本，其他文件冲突。
- `get_initial_dataset()`：查询当前存储目录已经登记的唯一初始版本；未初始化返回 `NOT_FOUND`。

初始化不更改现有通用导入、清洗及划分方法，也不替用户自动过滤或切分数据。

## 全面检查记录（2026-12-11）

设计中的 19 个数据集服务接口均保留；源码注释按功能大类组织，公共支撑代码单独标明用途。
本轮修复包内测试导入、可空类型、数值阈值比较、可靠事件排序、复合分组统计、
历史集合隔离、搜索版本名称及等价清洗请求重试，并合并游标和文件校验的重复实现。
共享类型文件使用 `_types.py`，避免与 Python 标准库 `types` 同名；旧文件不再保留。

| 验收范围 | 验证结果 |
| --- | --- |
| 模块验收测试 | 79 个用例通过，覆盖导入、版本、清洗、划分、属性、历史、导出、删除和回滚 |
| 仓库原有测试与本模块测试合并执行 | 97 个用例通过；第三方 Starlette/httpx 有 1 条弃用提示 |
| Pyright 基本类型检查 | 本模块与模块测试均为 0 错误、0 警告；目标语法 Python 3.10 |
| Ruff | `backend/tests/scripts` 检查通过，代码格式检查通过 |
| Python 3.13 项目解释器 | 模块测试通过 |
| 仓库结构及前端脚本语法检查 | 通过 |
| 现有共享对象 | 实际 `core.DatasetRef`、`core.SplitRef` 兼容核验通过 |
| 唯一初始版本 | All Beauty v1；701,528 条评论、112,590 条商品元数据 |
| 持久化完整性 | SQLite 检查通过，受管原件、标准记录和映射文件 SHA-256 校验通过 |

测试工具及其依赖仅放在 `datasets` 内临时运行，检查结束后清理；不改变项目依赖及 IDE 配置。
`.local/all-beauty` 中的受管原件、数据库和版本产物是服务持久化所需内容，保留使用。
