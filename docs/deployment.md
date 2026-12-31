# 销售五组 MCP 服务器部署

此部署包用于在自有服务器上运行只读 MCP。远程端点为 `/mcp`，协议为 **MCP Streamable HTTP**，每次请求均需 Bearer 令牌。支持该协议且能设置 `Authorization` 请求头的客户端才可接入；仅支持 stdio 的客户端继续使用现有本机 stdio 配置。

## 1. 数据与权限范围

快照包含完整 SQLite 索引、已提取正文、登记来源元数据、已发布产品卡和发布核验记录。**正文可能包含客户、报价等资料。共享令牌的每位持有者都可查询同一完整索引。** 目前没有个人账号、按目录授权、逐用户撤销或访问者身份审计。只读限制的是服务写入能力，不会缩小可检索内容范围。

包内不含 SynologyDrive 原始文档、OCR/Office 转换缓存或运行日志。提取正文仍属于资料内容，需要按完整知识库管理服务器、备份和传输权限。SQLite 内部保留原登记路径；HTTP 响应的来源元数据改用相对路径及页码、单元格、幻灯片或行号，原机绝对路径不会作为公开来源元数据返回。相对路径和正文仍可能含客户名称等信息。远程客户端无法凭相对路径直接打开源电脑上的原件。

证据引用仍需先查看覆盖，再搜索并读取来源。目录分组不等于已确认品牌、型号或用途；OCR 型号、数字及单位需对照原页，转换文档的定位指向转换副本。快照不会自动同步源库，覆盖范围与未解析状态以该快照的工具结果为准。

## 2. 复制、解压并核验快照

以下命令面向 Linux 服务器。准备 Docker Engine、Compose 插件；核验脚本还需要 Python 3.11 或更新版本。将交付 ZIP 通过受保护的通道复制到服务器，在独立目录解压。不要把资料目录作为 Docker 构建目录。

先将 ZIP 的 SHA256 与交付时另行提供的可信摘要比较：

```sh
sha256sum sales5-server-YYYYMMDD-HHMMSS.zip
unzip sales5-server-YYYYMMDD-HHMMSS.zip -d /srv/sales5
```

进入解压后**直接包含 `sales5/`、`config/`、`deploy/`、`data/`、`scripts/` 与 `manifest.json` 的包根目录**。下面路径仅作示例，以实际解压结果为准：

```sh
cd /srv/sales5/sales5-server-YYYYMMDD-HHMMSS
python3 scripts/package_deployment.py --verify .
```

核验会检查清单中的文件 SHA256、数据库完整性及产品卡与数据库的一致性。文件摘要用于发现损坏或与交付快照的差异，可信来源仍由交付渠道和另行提供的 ZIP 摘要确认。核验失败时重新取得完整快照，不要混用不同版本的数据库和产品卡。

目录中 `data/sales5.sqlite` 是服务数据库，`data/product-cards/` 是配套发布文件，`config/products.json` 是种子卡。整个 `data/` 在容器内只读挂载到 `/app/data`；UID/GID `10001:10001` 必须能遍历数据目录并读取文件。若服务器使用更严格的文件权限，请通过所属组或 ACL 授予该 UID 必需的读取权限。

## 3. 配置令牌并启动

始终在包根目录执行下列命令。示例中的 `.env` 位于包根目录，Compose 文件位于 `deploy/`；`--env-file .env` 明确指定操作员配置文件。模板中的相对构建和挂载路径以 Compose 文件位置为基准，分别指向包根目录和包根的 `data/`。

```sh
cp deploy/.env.example .env
chmod 600 .env
python3 -c 'import secrets; print(secrets.token_urlsafe(48))'
nano .env
```

将生成的随机值填写为 `SALES5_API_TOKEN`，至少 32 个字符。模板没有真实令牌；服务会拒绝缺失或过短的值。实际 `.env`、数据库和备份均不得提交到代码仓库，也不要将令牌写入聊天记录、客户端截图或公开日志。

`SALES5_ALLOWED_HOSTS` 为逗号分隔的 HTTP Host 白名单。本包 nginx 示例把上游 Host 固定为 `127.0.0.1:8000`，默认白名单已经匹配。若采用其他代理方式，应让代理转发值与白名单完全匹配，避免使用通配符。

`SALES5_ALLOWED_ORIGINS` 为逗号分隔的实际客户端 Origin，使用完整 `https://域名[:端口]`。Origin 是发起请求的网页来源，未必等于 MCP 服务域名。例如网页客户端在 `https://ai.example.com`，则填写该来源。默认留空会拒绝带 Origin 的请求；不发送 Origin 的客户端不受此项限制。nginx 示例保留原始 Origin，不会改写为获准值。

```sh
docker compose --env-file .env -f deploy/compose.yaml build
docker compose --env-file .env -f deploy/compose.yaml up -d
docker compose --env-file .env -f deploy/compose.yaml ps
docker compose --env-file .env -f deploy/compose.yaml logs --tail 100 sales5
```

容器使用 Python 3.12 slim、非 root UID 10001，根文件系统和数据挂载均只读，移除全部 Linux capabilities，并禁止提权。镜像只安装固定版本 `mcp==1.30.0` 及其运行依赖；不安装 OCR、Office 或文档解析工具。Docker 构建上下文使用 `deploy/Dockerfile.dockerignore` 白名单，仅发送代码、种子卡和运行依赖，不发送 `.env` 或数据库。启动命令是：

```text
python -m sales5 serve --transport streamable-http --host 0.0.0.0 --port 8000 --db /app/data/sales5.sqlite
```

容器监听 `0.0.0.0:8000`，宿主机仅发布 `127.0.0.1:8000`。跨机器访问需经下节 HTTPS 代理，或由私有 VPN 提供相应安全入口。无需开放宿主机 8000 公网端口。此部署只运行冻结快照，不执行 scan、ingest、OCR 或产品卡发布。

## 4. 配置 HTTPS 入口

将域名（例如 `mcp.example.com`）解析到服务器，使用服务器现有证书工具申请并续期 TLS 证书。将 `deploy/nginx.conf.example` 中的域名和证书路径替换为实际值，再加入**与 Docker 同一宿主机**的 nginx 配置。若 nginx 也在容器中，`127.0.0.1` 指向其自身，需要另行配置容器网络及上游地址。

```sh
sudo nginx -t
sudo systemctl reload nginx
```

示例将 `https://mcp.example.com/mcp` 转发至 `http://127.0.0.1:8000/mcp`，明确传递 Authorization 和实际 Origin，并固定上游 Host 以匹配白名单。流式 MCP 需要关闭代理响应缓冲、请求缓冲与缓存，并保留足够的读写超时；示例已包含这些设置。令牌由应用校验，代理无需保存令牌。

从远端请求 HTTPS `/mcp` 时，不带令牌应返回 `401`。之后用支持 Streamable HTTP 的 MCP 客户端配置正确令牌，执行初始化和工具列举，确认以下六个工具可见：

- `get_sales5_coverage`
- `search_sales5_products`
- `get_sales5_product`
- `search_sales5_applications`
- `compare_sales5_products`
- `read_sales5_source`

先调用覆盖工具，再进行搜索和来源读取。普通浏览器打开端点、`curl` 的一次 GET，或仅收到 HTTP 200，均不能代替 MCP 初始化和工具调用验收。

## 5. 配置 AI 客户端

在客户端的远程 MCP 设置中，按该客户端实际支持的字段配置：

| 项目 | 值 |
| --- | --- |
| 传输 | MCP Streamable HTTP |
| 服务器 URL | `https://mcp.example.com/mcp`（替换域名） |
| 请求头名称 | `Authorization` |
| 请求头值 | `Bearer <操作员分配的令牌>` |

下面仅展示 HTTP 请求头格式，**不是可粘贴到所有客户端的通用配置文件**：

```http
Authorization: Bearer <操作员分配的令牌>
Accept: application/json, text/event-stream
```

具体配置键名、令牌存储位置和远程连接界面以客户端文档为准。有些客户端只支持 stdio、旧版 HTTP/SSE，或不能设置自定义 Authorization 头，无法直接连接本端点。协议级验证与某个商业客户端的界面验收是不同范围；部署后应在实际使用的客户端上完成初始化、工具列举及一次带定位的来源读取。

管理员只应向有权读取**完整索引**的人员分配共享令牌。令牌撤换会影响全部客户端；当前服务无法只撤销某一个人的访问。

## 6. 更新、备份与令牌轮换

知识库维护在原维护环境完成，顺序为 scan 后 ingest，再按原发布流程核验并发布产品卡。不要在服务容器中更新索引，也不要直接替换正在使用的 SQLite 文件。

维护环境停止入库和发布后，在项目根目录生成新版本：

```sh
python scripts/package_deployment.py --output data/deployment/sales5-server-YYYYMMDD-HHMMSS
```

该命令生成独立目录、ZIP 与摘要清单，拒绝覆盖已有输出。通过受保护的通道传输新包，在新目录解压并先运行 `--verify .`，再安全复制操作员 `.env`、检查新增配置项。保持旧版本目录作为回退和备份。Compose 固定项目名 `sales5`，切换目录时先停止旧版本，再从新版本目录构建并启动：

```sh
# 在旧版本包根目录
docker compose --env-file .env -f deploy/compose.yaml down
# cd 到已核验的新版本包根目录后
docker compose --env-file .env -f deploy/compose.yaml build
docker compose --env-file .env -f deploy/compose.yaml up -d
```

重新完成 HTTPS MCP 工具调用验收。需要回退时，停止新版本，在旧版本目录重新构建并启动；每次数据库和配套产品卡必须来自同一快照。备份保存核验过的完整快照，真实 `.env` 单独受保护保存；没有必要复制原始资料到服务器。

轮换令牌时生成新的随机值，在 `.env` 更新 `SALES5_API_TOKEN`，然后执行：

```sh
docker compose --env-file .env -f deploy/compose.yaml up -d --force-recreate
```

随后更新所有获准客户端，并确认旧令牌被拒绝。若怀疑令牌泄露，先撤换再分发新值。停止服务使用 `docker compose --env-file .env -f deploy/compose.yaml down`；该命令不会删除宿主机的绑定数据目录。

## 7. 验证边界与排查

仓库中的 HTTP 和 stdio 验证用于检查协议、认证和只读工具行为；模板静态解析不能证明镜像已构建，或域名、证书与服务器网络已可用。实际部署机需完成 Docker 构建、nginx 配置检查及真实客户端调用；交付时应分别记录这些结果。

常见问题可按以下对应项检查：

| 现象 | 检查项 |
| --- | --- |
| Compose 缺令牌或服务拒绝启动 | 包根 `.env` 已填写，令牌至少 32 字符，命令包含 `--env-file .env` |
| 请求返回 401 | 客户端发送 `Authorization: Bearer ...`，代理未丢失该请求头，令牌与当前容器一致 |
| Host 或 Origin 被拒绝 | 上游 Host 与 `SALES5_ALLOWED_HOSTS` 匹配，实际网页 Origin 已明确列入 `SALES5_ALLOWED_ORIGINS` |
| 数据库不存在或权限不足 | 当前目录为包根，`data/` 完整，UID 10001 可读取文件并遍历目录 |
| HTTPS 502 或连接中断 | 容器运行、同机回环端口可达、代理上游正确、缓冲关闭、TLS 证书及超时配置有效 |
| 没有原件下载入口 | 部署只包含提取正文和引用定位，原始文件留在原资料库 |
