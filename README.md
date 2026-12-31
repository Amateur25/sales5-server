# sales5-knowledge MCP

## 公开产品库

随仓库提供 2,404 张脱敏卡片（2,156 个型号、248 个系列），含 1,438 条技术参数和 642 条应用记录。型号索引见 [models.csv](models.csv)，结构化卡片见 [products.json](config/products.json)。来源回读只提供公开摘要。引用校验针对摘要，选型请另核厂商规格和适用条件。下文原始部署规模及查询案例仅供参考。

安装依赖后执行以下命令即可使用打包数据。自建索引时请使用独立的数据库路径。

~~~sh
python -m pip install -r requirements.txt
python -m sales5 serve --db data/sales5.sqlite --transport stdio
~~~

## 自建数据与检索说明

本地 MCP 客户端可通过 stdio 查询产品卡和 SQLite 全文索引。远程接入可选 Streamable HTTP。部署示例位于 deploy/，本地使用只需要 Python 环境和自备数据。

## 本地接入

在项目根目录创建并激活 Python 3.11+ 虚拟环境，再安装依赖。已有数据库时可直接执行最后一行。首次建库时，把需要处理的文档放入 documents/，按顺序执行以下命令。

~~~sh
python -m pip install -r requirements.txt
python -m sales5 scan --source ./documents --db ./data/sales5.sqlite
python -m sales5 ingest --source ./documents --db ./data/sales5.sqlite
python -m sales5 serve --db ./data/sales5.sqlite --transport stdio
~~~

在 MCP 客户端中将工作目录设为仓库根目录，命令设为虚拟环境的 Python 解释器，参数使用最后一行中 python 后面的各项。客户端负责启动进程。调用 get_sales5_coverage 检查数据覆盖情况。

扫描和解析建立原文索引，结构化对比还需自行准备产品卡。下文统计和示例来自已有知识库。


`sales5-knowledge` 让支持 MCP 的 AI 客户端查询产品资料、对比型号，并把每项参数追溯到规格书页码、工作表单元格或幻灯片。销售人员可以从客户的实验需求开始选型，技术支持人员可以直接按型号查原文。

例如，问「Moku:Pro 同时使用四个模拟输入通道时，采样率是多少？请附规格书版本和页码。」客户端先找产品卡，沿着参数引用读回规格书，再根据通道数选择对应的数值。服务负责检索和返回证据，客户端的大语言模型据此生成回答，这就是一次检索增强生成（RAG）。

## 数据如何进入知识库

```mermaid
flowchart TD
    A["PDF、Word、Excel、PowerPoint 等资料"] --> B["扫描文件并增量提取正文"]
    B --> C["SQLite 文件登记与原文片段"]
    C --> D["FTS5 全文索引"]
    C --> E["核验型号、参数条件和出处"]
    E --> F["发布 JSON 产品卡"]
    Q["用户提问"] --> G["AI 客户端调用 MCP"]
    G --> H["分词、术语扩展和条件筛选"]
    H --> I["产品卡关键词匹配"]
    H --> J["原文 BM25 排序"]
    F --> I
    D --> J
    I --> K["读取产品详情或对比参数"]
    J --> L["按来源 ID 和位置读回正文"]
    K --> L
    L --> M["客户端生成带出处的回答"]
```

上游维护程序按文件记录提取进度，按需对扫描件做 OCR、转换旧版 Office 文档。产品卡另行核验和发布，因此新资料可能已经能搜到正文，仍在等待产品卡审核。六个 MCP 工具只读已登记的数据。

| 数据 | 存放位置 | 用途 |
| --- | --- | --- |
| 文件登记 | `sales5.sqlite` 的 `sources` 表 | 记录来源、类型、内容指纹和解析状态 |
| 原文片段 | `chunks` 表 | 保存提取出的正文及其页码、段落、单元格或幻灯片位置 |
| 全文索引 | `chunk_fts` 表 | 按关键词查找相关片段，用 BM25 排序 |
| 产品卡 | `product-cards/products.json` | 保存型号、应用、规格、配置条件和逐项引用 |

### 参考数据规模

以下数字来自 2026-12-31 查询的本地知识库，最近一次正文提取记录为 2026-11-05。各部署的实际覆盖范围以 `get_sales5_coverage` 返回值为准。

| 项目 | 数量 |
| --- | ---: |
| 已登记文件 | 15,578 |
| 正文提取候选 | 10,253 |
| 已解析 / 部分解析 / 待 OCR / 失败 | 8,668 / 1,576 / 7 / 2 |
| 附件等其他登记文件 | 5,325 |
| 已索引原文片段 | 2,330,553 |
| 已核验产品卡 | 2,404（2,156 个型号，248 个系列） |
| 按目录生成的候选分组 | 122 |

## 一次查询如何排序

服务按中文相邻双字、英文词和型号分词，并扩展部分专业术语。例如，查询「非接触方阻测量」也会匹配 `contactless`、`sheet resistance` 等英文表达。已知品牌或资料类型时，可用筛选条件缩小范围。

产品搜索分别返回三组数据。**产品卡与原文独立排序，不能按列表下标配对。**

| 返回字段 | 生成方式 | 如何使用 |
| --- | --- | --- |
| `products` | 在名称、品牌、型号、别名、类别和中文摘要中按命中词计分 | 选定产品 ID，读取完整规格和限制 |
| `evidence` | 在 SQLite 全文索引中检索并按 BM25 排序 | 查看文档类型和摘要，按来源 ID 与定位信息核实上下文 |
| `directory_candidates` | 从本页原文命中的类别和品牌目录中提取分组 | 发现待核实的资料，不能据此确认型号或用途 |

应用搜索还会匹配产品卡的 `applications` 字段，并跳过目录候选。两个搜索入口默认每组返回 8 条，最多 20 条，可用 `next_offset` 继续查询。规格表不参与产品卡的关键词评分，按数值选型时应查阅完整规格和原文。

## 六个只读工具

| 工具 | 适用场景 | 关键参数 |
| --- | --- | --- |
| `get_sales5_coverage` | 查看文件覆盖、解析状态和失败记录 | 无 |
| `search_sales5_products` | 按型号、品牌或关键词找产品和资料 | `query`，可选 `category`、`brand`、`document_type` |
| `search_sales5_applications` | 按客户任务或应用方向找产品 | `query`，可选 `category`、`brand` |
| `get_sales5_product` | 读取产品详情、完整规格与引用 | `product_id` |
| `compare_sales5_products` | 对比 2–5 个产品，最多 15 个字段 | `product_ids`，可选 `fields` |
| `read_sales5_source` | 回读已登记来源的正文 | `source_id`，可选 `locator`、`offset`、`limit` |

## 查询示例：对比两个型号的模拟输入采样率

下面展示客户端依次调用的工具与 JSON 参数。产品 ID 和来源 ID 来自示例数据，实际使用时从上一步返回值取用。

1. 调用 `get_sales5_coverage` 检查数据覆盖，再分别用 `search_sales5_products` 查询两个型号。

   ```json
   {"query": "Moku:Pro 模拟输入采样率", "document_type": "datasheet", "limit": 5}
   ```

   ```json
   {"query": "Moku:Lab 模拟输入采样率", "document_type": "datasheet", "limit": 5}
   ```

2. 用 `get_sales5_product` 读取每张卡的 `specifications`，确认参数全名和引用位置。

   ```json
   {"product_id": "liquid-moku-pro"}
   ```

3. 调用 `compare_sales5_products`，按卡片上的参数全名进行对比。

   ```json
   {"product_ids": ["liquid-moku-pro", "liquid-moku-lab"], "fields": ["模拟输入采样率"]}
   ```

4. 从各参数的 `evidence` 取出 `source_id` 和 `locator`，分别调用 `read_sales5_source`。以下是读取 Pro 规格书的示例。

   ```json
   {"source_id": "cd1f5e7bb61c1373666c793f", "locator": "page 5"}
   ```

| 型号 | 模拟输入采样率 | 核对的规格书 |
| --- | --- | --- |
| Moku:Pro | 单通道 5 GSa/s，四通道 1.25 GSa/s | MokuPro-Specifications.pdf，v22-0729，第 5 页 |
| Moku:Lab | 每通道 500 MSa/s | MokuLab-Specifications.pdf，v21-0316，第 5 页 |

**遇到 `unknown` 时先检查字段名称。** 这两张卡使用「模拟输入采样率」，仅传「采样率」会因字段名不匹配而返回 `unknown`。省略 `fields` 可以查看工具自动选取的字段。引用结果时保留单位、通道数、型号变体及文档版本。OCR 识别的数字和单位还需对照原页核实。

## 与 sales5-hybrid 的关系

`sales5-knowledge` 使用关键词规则和全文检索，提供目录候选及结构化参数对比。`sales5-hybrid` 从上游复制原文数据库并导入已发布产品卡，用多语言 E5 模型为每张产品卡生成 384 维向量，再用 RRF 合并关键词和向量排名。两个服务的原文搜索都使用全文索引。上游资料或产品卡更新后，混合检索服务需要重新构建和切换快照。

