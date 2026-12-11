# 唯一初始数据集：All Beauty

本项目的数据集服务目前使用用户指定的两份本地原件作为唯一初始数据来源。
不下载其他数据、不混入演示商品、不把评论改造成模拟点击，不自动做低频过滤或训练划分。

## 本地输入与核对结果

| 原件 | 内容 | 记录数 | 压缩文件 SHA-256 |
| --- | --- | --- | --- |
| `All_Beauty.jsonl.gz` | 用户评论、评分及时间 | 701,528 | `ee00e66835567c3f12fde6a482f8d7055c22cac2d0924f677263affdd8a0e349` |
| `meta_All_Beauty.jsonl.gz` | 商品标题、图片、类别、价格等元数据 | 112,590 | `51f8255c2794afd60e274c10d3e2d09dc1f671eba4ba35f74f748d8631216d05` |

以上来自本地逐行核对，未引用外部网页统计：

- 评论交互：701,528 条，631,986 个用户，112,565 个有交互的父商品。
- 商品目录：112,590 个父商品；其中 25 个没有评论交互，保留在商品属性与 ID 映射中。
- 评论中的商品均可关联元数据，没有缺失匹配。
- 用户至少有 3 条交互的数量为 9,159；其他用户也保留在初始版本。
- 来源缺少用户属性表、会话边界和可靠的同时间事件顺序，不补造这些信息。

## 字段约定

| 原字段 | 标准字段/用途 | 说明 |
| --- | --- | --- |
| 评论 `user_id` | `user_id` | 原字符串保持不变 |
| 评论 `parent_asin` | `item_id` | 与商品元数据的 `parent_asin` 关联，作为统一父商品目录 |
| 评论 `asin` | `asin` | 保留具体变体标识，与父商品标识分开 |
| 评论 `timestamp` | `timestamp` | 源值为毫秒，标准值为 UTC Unix 秒，保留小数精度 |
| 评论 `rating` | `rating` | 保留 1～5 原始评分，不自动二值化 |
| 评论 `helpful_vote` | `helpful_vote` | 保留原有帮助票数量 |
| 评论 `verified_purchase` | `verified_purchase` | 保留原布尔值，不把它解释为点击或会话 |
| 评论 `title/text/images` 等 | 原始记录溯源 | 原样保留，`get_record_source()` 可查询，不把评论标题当商品标题 |
| 商品 `title/images/categories/price` 等 | 商品属性表 | 保留原有嵌套结构、缺失值和其余来源属性，不补假价格或图片 |
| 原文件哈希与 JSONL 行号 | `interaction_id` | 稳定事件 ID；行号只用于溯源，不当作真实事件次序 |
| 显式来源标签 | `interaction_type="review"` | 说明数据是评论交互 |

元数据中的平均评分、评论数量等属于原文件的聚合快照。当前模块只保留其来源属性；
后续按时间训练或评测时，不能直接将这些聚合值当成截止时间之前可见的行为特征。

相同时间且没有源顺序的事件，历史查询会按通用规则返回 `ORDER_UNDEFINED`，不会用文件行号
猜测先后。多数用户的交互很短，后续固定划分时应明确使用短组策略，不能静默补造样本。

## 初始化与查询

从 `AfterRec-dev` 仓库根目录运行；需要 Python 3.10+，不需额外依赖：

```bash
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=backend/src python3 -B \
  -m recforgetbench.datasets.initialize \
  --reviews /Users/tide/Desktop/All_Beauty.jsonl.gz \
  --metadata /Users/tide/Desktop/meta_All_Beauty.jsonl.gz
```

默认运行位置为 `backend/src/recforgetbench/datasets/.local/all-beauty/`。
仅在初始化时登记数据，普通 Python 导入、实例创建及测试不会自动导入桌面文件。
同样两份原件重复执行返回已登记结果，不重复追加。不同原件不能悄悄覆盖初始版本。

查询当前登记状态：

```bash
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=backend/src python3 -B \
  -m recforgetbench.datasets.initialize --status
```

通过 Python 使用已经登记的数据：

```python
# 数据接入与管理
from recforgetbench.datasets import DatasetService
from recforgetbench.datasets.initialize import DEFAULT_STORAGE

service = DatasetService(DEFAULT_STORAGE)
initial = service.get_initial_dataset()
ref = initial["dataset_ref"]
first_page = service.get_interactions(ref, limit=10)
```

初始化结果、检查报告、目录映射和原件校验值都持久化在运行目录中。
唯一初始版本有引用保护，普通 `delete_dataset` 不会误删。

## 存储与 Git 边界

- 原始压缩文件只读；受管副本和派生记录全部在 `datasets/.local/` 中。
- `.local/` 已由本目录的 `.gitignore` 排除，数据不会出现在待提交源码清单里。
- 本次只修改 `datasets/`，没有改动仓库根 `.gitignore`、依赖、API、前端或推荐模块。
- gzip 解析和标准 CSV 保存采用流式处理；原始评论、商品属性使用 SQLite 分表保存。
- 分页查询、版本详情、按用户历史和商品属性查询按需读取；整批清洗或通用整批导出仍需
  为所选记录分配内存。全量初始化不代表已经完成模型训练或正式评测。
- 原文件的使用许可不由 RecBole 的代码许可替代；模块不上传或分发这些数据文件。
