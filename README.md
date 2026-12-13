# 蓝奏云 S3 / OBS 网关

自部署的 Python 服务：在中文管理后台连接蓝奏云账号，客户端通过 S3 或华为 OBS 接口上传、列出文件，后台把文件写入该账号的蓝奏云网盘。也提供 Python SDK 直传：网关协调元数据，客户端直接向蓝奏云上传文件。下载优先返回蓝奏云直链；大文件自动分卷，由客户端下载各卷并合并，下载文件流不经过网关。

**每个桶管理独立的一组蓝奏云目录。** 创建桶时建立主目录，物理文件数量达到配置阈值后自动建立同级数据目录。例如 photos、backups 各自使用独立目录组。两种协议访问同一桶时共享对象，不同桶可以保存同名文件。

## 本地启动

需要 Python 3.11+。Windows PowerShell：

~~~powershell
cd lanzouS3
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
# 可编辑 .env 中 ADMIN_PASSWORD，至少 12 个字符。
.\start.ps1
~~~

第一次运行脚本会安装依赖。已有 .venv 时，更新依赖使用：

~~~powershell
.venv/Scripts/python.exe -m pip install -r requirements.lock
.venv/Scripts/python.exe -m pip install --no-deps -e .
~~~

Linux / macOS：

~~~bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.lock
.venv/bin/python -m pip install --no-deps -e .
export ADMIN_PASSWORD='replace-with-your-own-password'
.venv/bin/python -m app --host 127.0.0.1 --port 8000
~~~

打开 http://localhost:8000/admin。未配置管理密码时，首次启动会在终端输出随机管理密码；后续启动继续使用该密码。使用 ADMIN_PASSWORD 可以重设密码，密码改变后旧管理会话失效。Python 入口本身读取环境变量，只有 start.ps1 和 Docker Compose 自动读取 .env。

1. 登录管理后台，在「连接设置」填写蓝奏云账号、密码，点击「保存并登录」。登录成功才保存配置，凭证与 Cookie 均加密保存。
2. 遇到网页额外验证时，在浏览器手动登录蓝奏云，从开发者工具 Network 中复制 mydisk.php / doupload.php 请求的 Cookie，并可同时复制 User-Agent，使用后台 Cookie 登录。
3. 设置新桶的父目录 ID，-1 表示网盘根目录。在「文件管理」创建桶，或让 SDK 调用 CreateBucket。修改父目录仅作用于新桶。
4. 在「连接设置」查看 Access Key 和 Secret Key，配置客户端。后台也可直接上传、筛选、删除文件和复制链接。

已有桶时，更新登录会话会检查原目录是否仍可访问。若检查失败，原 Cookie 保持不变。蓝奏云网页中的文件删除、重命名、移动可通过下述网盘核对检测；请保留桶目录及其父目录结构，整个目录被移动或删除可能导致会话校验或核对失败。

## 账号保活

默认 `ACCOUNT_KEEPALIVE_INTERVAL=1800`，账号空闲约 30 分钟后，维护任务用一次根目录请求检查会话，不扫描文件清单。近期成功的网盘操作会推迟空闲检测；检查按每 5 分钟的维护周期执行。Cookie 会加密持久化，重启后继续使用。设为 `0` 可关闭自动保活。

网盘明确返回登录失效时，若已保存账号和密码，自动尝试一次重登并重试当前操作；失败后按 5、10、20、30 分钟退避。网络故障不触发密码重登。仅导入 Cookie 且没有保存密码时，登录失效需重新导入。后台显示最近成功时间和失败原因；「检测连接」也会使用此恢复流程。已有桶的凭证替换与自动重登仍会验证目录归属。

保活无法保证账号永不掉线。服务端撤销 Cookie、修改密码或要求验证码时仍需人工处理。建议长期使用稳定的服务器出口和同一 User-Agent，避免多个程序频繁重登；遇到额外验证，在蓝奏云网页完成后重新导入 Cookie。账号密码及 Cookie 只保存在加密字段中，备份时需保留 `master.key`。

## SQLite、MySQL 与 PostgreSQL

`DATABASE_URL` 留空时使用 `DATA_DIR/gateway.sqlite3`。也可以配置外部数据库，先创建专用空库并给应用用户授予建表、修改表及读写权限：

~~~dotenv
# MySQL 8.0+，建议使用 8.4；采用 utf8mb4_0900_bin，区分大小写和末尾空格。
DATABASE_URL=mysql+pymysql://lanzou:password@127.0.0.1:3306/lanzou?charset=utf8mb4
# PostgreSQL 14+
DATABASE_URL=postgresql+psycopg://lanzou:password@127.0.0.1:5432/lanzou
~~~

两种驱动随项目和 Docker 镜像依赖安装。数据库密码包含 `@`、`:`、`/` 等特殊字符时须做 URL 编码。Docker 中的 `127.0.0.1` 指网关容器自身，请替换为数据库服务名或实际地址。数据库连接启用连接检测及失效连接回收。

桶、逻辑路径、分卷映射、文件缓存、账号加密数据和管理会话都保存在选定数据库。`DATA_DIR` 仍保存加密主密钥和上传暂存文件，切换数据库后也必须持久化。已有 SQLite 表结构自动升级；修改连接地址不会自动将 SQLite 数据复制到外部库，已有数据迁移需停服后执行并同时保留原 `master.key`。使用外部库仍要求单进程、单实例，未实现跨实例写入锁。

## 按项目使用多个存储桶

在「文件管理」点击「创建存储桶」，可依次建立 project-web、project-backups 等多个桶。创建后会选中新桶；切换「当前存储桶」即可查看和管理该项目的文件。每个项目的 S3 / OBS 客户端填写自己的桶名，使用同一个 Endpoint。SDK 也可以调用 CreateBucket 创建桶、ListBuckets 列出所有桶。

「文件管理」按对象路径前缀搜索，支持按网盘状态筛选、按名称、大小或上传时间排序。筛选和排序覆盖整个桶，每页显示 50 条。切换桶时清除筛选，保留排序。点击「刷新」只更新索引列表和网关概览，点击「核对网盘」才会扫描当前桶的受管目录。

后台批量上传会按选择顺序逐个处理。某个文件超限或上传失败时，其他文件继续上传，结束后可查看失败文件名和原因。切换存储桶不会改变本批文件的上传目标。同一桶内上传同名文件会覆盖原对象。

管理接口 `GET /api/objects` 在原有 `bucket`、`prefix`、`offset`、`limit` 基础上增加两个可选参数。`status` 可选 `all`（默认）、`unchecked`（待核对）、`normal`（正常）、`suspect`（待复核）、`missing`（缺失或已移出）。`sort` 可选 `key`（默认）、`size`、`modified`，前置 `-` 表示降序，如 `sort=-size`。`total` 返回筛选后的文件数。S3 / OBS 的列表接口不变。

每个桶映射到独立的蓝奏云目录组。同一个对象路径（例如 images/logo.png）可以同时存在于不同桶中，上传、列表、链接和删除均按桶处理。只有空桶、没有未完成的分段上传且远端垃圾已清理时，才可删除桶及其全部目录。

「连接设置」中的默认桶用于后台初始选择，以及未指定桶的管理接口；可创建的桶数量不受该字段限制。保存默认桶名称不会自动创建或重命名桶。当前所有桶共用一套 Access Key / Secret Key，这套密钥可以访问所有桶，尚未提供按桶授权。

## 客户端参数

| 参数 | 值 |
| --- | --- |
| Endpoint | http://localhost:8000，部署后改为实际根地址 |
| Region | us-east-1 |
| Addressing style | Path Style，即 /桶名/对象路径 |
| S3 signature | AWS SigV4；也支持旧版 SigV2 |
| OBS signature | OBS HMAC-SHA1 |
| Access Key / Secret Key | 后台生成或自行设置，与蓝奏云密码独立 |

S3 示例（需安装 boto3、httpx）：

~~~python
import boto3
from botocore.config import Config

s3 = boto3.client(
    "s3", endpoint_url="http://localhost:8000",
    aws_access_key_id="后台的 Access Key",
    aws_secret_access_key="后台的 Secret Key",
    config=Config(region_name="us-east-1", signature_version="s3v4",
                  s3={"addressing_style": "path"},
                  request_checksum_calculation="when_required",
                  response_checksum_validation="when_required"),
)
s3.create_bucket(Bucket="photos")
s3.put_object(Bucket="photos", Key="目录/hello.txt", Body="你好".encode())
print(s3.list_objects_v2(Bucket="photos"))
print(s3.generate_presigned_url("get_object",
      Params={"Bucket": "photos", "Key": "目录/hello.txt"}, ExpiresIn=3600))
~~~

可运行示例见 examples/s3_client.py、examples/obs_client.py，使用环境变量传入访问密钥。OBS 需安装 esdk-obs-python，客户端设置 path_style=True、signature="obs"。S3 客户端应关闭可选的流式 checksum 签名；支持普通 SHA256、SHA1、CRC32 与 Content-MD5 校验，未实现 AWS aws-chunked 编码和 CRC32C / CRC64NVME。

## Python SDK 直传上传

适合上传客户端或业务服务器能安装本项目 Python SDK 的场景。文件字节从客户端直接到蓝奏云，网关带宽只用于认证、目录计划、文件列表核验和索引提交。普通 S3 / OBS PUT 和后台网页上传仍走网关；它们不会自动变成直传。浏览器直传和通用 S3 客户端的透明重定向不在此功能范围内。

~~~mermaid
sequenceDiagram
    participant C as Python SDK
    participant G as 网关
    participant L as 蓝奏云
    C->>G: 独立直传凭证认证，申请分卷计划
    G->>G: 分配桶目录、随机文件名、容量预留
    G-->>C: 计划与账号 Cookie / User-Agent
    C->>L: multipart POST 直传文件字节
    L-->>C: 文件 ID
    C->>G: 回报分卷结果
    G->>L: 分页查询本任务目录并核验
    C->>G: 提交完整对象
    G->>G: 事务更新对象、分卷映射及列表缓存
    G-->>C: 上传成功
~~~

1. 服务端配置 `DIRECT_UPLOAD_ENABLED=true` 并重启，默认关闭。
2. 在「连接设置 → 可信客户端直传」选择项目桶，为自有设备配发专用凭证。凭证默认 30 天有效，只显示一次；服务端仅保存摘要。普通 S3 Access Key / Secret Key 无法换取账号 Cookie。
3. 客户端安装项目后，将凭证放入环境变量，使用 SDK 或命令行。网关公网地址使用 HTTPS；本机 loopback HTTP 可用于调试，可信专网 HTTP 需显式允许。

~~~python
import os
from app.uploader import LanzouSDK, DirectUploadError

with LanzouSDK("https://files.example.com", os.environ["LANZOU_DIRECT_TOKEN"]) as sdk:
    result = sdk.upload_file(
        "backup.bin", "project-backups", "daily/backup.bin",
        metadata={"project": "demo"},
        state_file="backup-upload.lanzou-upload.json",
        progress=lambda done, total: print(done, total),
    )
    print(result)  # bucket、key、size、etag、part_count、modified
~~~

~~~powershell
# LANZOU_DIRECT_TOKEN 通过环境变量或密钥管理器提供，勿写入源码。
.venv/Scripts/python.exe -m app.uploader backup.bin --endpoint https://files.example.com --bucket project-backups --key daily/backup.bin
# 安装项目后也可使用 lanzou-upload，参数相同。
~~~

SDK 在本地预读计算完整文件和每卷 MD5，再通过有长度限制的文件视图上传，不落地额外分卷，不经过网关暂存。每卷上传前重新检查 MD5，发送后再检查实际读取的长度和 MD5；发现源文件变化会将任务标记为不可恢复提交，须取消原任务后重建计划。上传期间不要修改源文件。当前按卷串行发送；进度回调按已确认分卷更新。空文件能否上传仍取决于蓝奏云接口。

失败后保留状态文件，用**相同文件、桶、key、metadata、Content-Type、状态文件和客户端凭证**重新运行。SDK 先按原计划在远端目录中寻找已上传文件，再继续未完成分卷；完成回报可重复提交。状态文件保存任务 ID、原始参数和校验值，不包含 Cookie 或认证凭证。默认在源文件旁自动生成 `.lanzou-upload.json` 文件；只在网关确认完整提交后删除。完整卷可以复用，中断的单卷不能按字节续传。

上传连接中断存在「远端成功但响应丢失」的可能。SDK 会记录已尝试发送的卷；若恢复时仍找不到该卷，会停止并提示稍后再试，不自动重复发送。确认蓝奏云确实未存入该卷后，可传 `retry_missing=True` 或命令行 `--retry-missing` 允许重发。远端列表延迟或不稳定时仍应等待，避免同名重复文件；重复计划名称会拒绝提交，需人工检查。

`sdk.status(upload_id)` 查询任务，`sdk.abort(upload_id)` 取消任务。异常 `DirectUploadError` 提供 `code`、`upload_id`、`state_file`。任务默认 24 小时有效；过期或取消后拒绝取得新的会话参数及提交。网关保留目录容量预留，待原到期时间后再留 24 小时给在途上传结束，维护时仅扫描这些任务目录，将匹配计划名称的孤立文件加入清理队列。远端扫描失败保留预留并重试。超出清理宽限后才继续写入的失控客户端可能留下孤立文件，需手动核对处理。

网关核验指定目录中的唯一随机名称、文件 ID，以及接口确实提供时的精确字节数；分页读取直到空页，不信任客户端任意上报的 ID。核验仅针对当前上传目录，不替换整桶缓存，不开启自动核对，不累计已有对象的缺失次数。网页接口常只返回四舍五入后的大小，此时无法独立核验准确大小；网关也不下载内容重新计算 MD5，MD5 和 ETag 属于可信 SDK 的本地声明，下载器再校验。所有新卷确认后才原子替换索引，失败保留旧对象，旧远端卷按现有垃圾队列清理。

**Cookie 是整个账号的权限，不能约束到桶、目录或一次上传。** 本项目未确认蓝奏云提供受限临时上传令牌，当前直接共享会话只能用于你控制的可信原生客户端。配发凭证时选定的桶只限制网关协调 API，无法阻止持有 Cookie 的设备直接在蓝奏云操作其他文件。撤销专用凭证或关闭直传只会阻止后续网关调用，不会立即撤销已导出的蓝奏云 Cookie；需在蓝奏云侧退出相关会话、撤销登录等方式处理。服务端不下发账号密码，SDK 不把 Cookie 写入状态文件；请勿开启包含认证头的 HTTP 调试日志。

客户端与网关出口不同、蓝奏云会话 IP 绑定、风控或验证码仍可能导致直传失败。SDK 使用相同 User-Agent，兼容已知的网页挑战；不会保证任意网络下都能复用会话。会话失效时先在后台检查连接/重新登录，再恢复原任务取得新参数。当前自动化验证使用受控远端响应，尚未使用真实账号进行跨 IP 上传联调。

协调接口（可供其他语言实现 SDK）：

| 接口 | 用途 |
| --- | --- |
| `POST /api/direct-clients` | 管理会话 + CSRF 配发凭证，参数 name、bucket、days |
| `GET /api/direct-clients` / `DELETE /api/direct-clients/{id}` | 管理会话列出或撤销凭证 |
| `GET /api/direct/config` | 获取每卷大小、完整文件上限、允许协调的桶 |
| `POST /api/direct/uploads` | 创建计划；request_id 幂等，bucket、key、size、etag、content_type、metadata、parts[{size,md5}] |
| `GET /api/direct/uploads/{id}` | 查询任务、分卷、原始提交结果 |
| `POST /api/direct/uploads/{id}/credentials` | 为活动任务取当前 Cookie / User-Agent 等参数，响应禁止缓存 |
| `POST /api/direct/uploads/{id}/parts/{n}` | 回报 file_id；传 `{}` 可恢复已上传但未回报的分卷 |
| `POST /api/direct/uploads/{id}/complete` | 核验全部分卷后事务提交，重复请求返回原结果 |
| `DELETE /api/direct/uploads/{id}` | 取消任务 |

直传 API 使用 `Authorization: Bearer <专用凭证>`。协调请求只接受最多 2 MiB 元数据；一个客户端最多保留 32 个 pending 任务，每任务最多 10000 卷。任务、预留和凭证摘要使用与对象索引相同的 SQLite / MySQL / PostgreSQL 数据库。仍要求单进程、单实例运行。

## 直链下载与大文件合并

单卷对象的标准 GET Object / 预签名 GET 返回 HTTP 307，跳转到蓝奏云原始直链，响应不包含文件内容。不同 SDK 对跨域重定向的处理不同，不能保证其 GetObject/download_file 自动完成下载；建议通过下述扩展接口获取直链，再由独立 HTTP 客户端下载。HEAD 返回逻辑文件的完整大小、ETag、原始 Content-Type 和自定义元数据。网关检查 Range 参数，实际范围下载能力取决于蓝奏云 CDN。

扩展接口 `GET /bucket/key?direct` 返回 JSON，同样需要对含 direct 参数的完整请求进行 S3 / OBS 签名。单卷对象返回 `url`、`share_url`、`password` 和所需的 Referer / User-Agent；分卷对象返回 `split=true`、`part_count`、`manifest_url` 和各卷元数据。参见 examples/s3_client.py、examples/obs_client.py。

后台 `GET /api/objects/link?bucket=桶名&key=对象路径&expires=3600` 使用管理会话认证。`download_url` 对单卷对象只解析并跳转，对分卷对象返回清单；兼容字段 `gateway_url` 与其相同，均不代理文件。`manifest_url` 对两者都返回下载清单，默认有效期 1 小时，可设置 60 秒至 7 天。链接无需登录，持有者可在有效期内获取直链；对象覆盖后原链接失效。

分卷对象无法生成一条代表完整文件的蓝奏云原生直链，普通 GET Object 返回 HTTP 409 `SplitObjectRequiresMerge`。使用后台复制的清单地址运行：

~~~powershell
.venv/Scripts/python.exe -m app.downloader "下载清单地址" -o "完整文件.bin"
# 安装项目后也可以使用 lanzou-download 命令。
~~~

下载器逐卷解析新直链，文件直接从蓝奏云 CDN 下载到客户端，校验大小和 MD5 后在本地合并。失败后重新运行相同命令，可复用已校验的完整分卷；未完成的单卷重新下载。清单刷新后只要文件版本一致也可继续。分卷暂存于 `<输出文件>.lanzou-parts/`；成功后清理。默认拒绝覆盖文件，需要覆盖时传入 `--overwrite`。支持将清单保存为本地 JSON 后传入路径，但其中的解析地址仍受有效期限制。

原始直链可能短期失效、需要浏览器特征、触发验证或受服务器 IP 限制。网关和客户端 IP 不同时仍可能下载失败；遇到这种情况应重新解析或检查蓝奏云限制，本网关不会回退为文件流代理。直连 CDN 返回的文件名、Content-Type、ETag 等头部由 CDN 决定，客户端下载器会保留指定输出名称。

## 目录容量与列表分页

蓝奏云单目录允许的总文件数可能受账号与服务策略影响，目前没有可靠确认的官方固定限额。后台默认的 **500 是本项目的分流阈值，不是官方限额**，可在「连接设置 → 每目录文件阈值」调整。计数包括已提交且最近可见的分卷、等待删除的远端文件和缓存发现的手动添加文件，按文件 ID 去重；同一逻辑文件的每个分卷分别计数。达到阈值后，在桶原父目录下创建新的同级目录，对象路径和桶名保持不变，旧目录有空位时也可继续使用。降低阈值不会迁移已有文件。

后台和 S3 / OBS 对象列表来自索引数据库，按逻辑对象返回，跨所有物理目录统一排序与分页，不受蓝奏云单次列表页大小影响。后台接口每页最多 500 项，页面每页 50 项；S3 ListObjects V1/V2 每页最多 1000 项，使用 marker / continuation token 继续获取。蓝奏云原始列表适配器逐页请求至空页，不以短页推断结束；重复页、异常格式或超过安全页数会明确报错，避免静默返回截断列表。

## 本地映射、网盘缓存与状态核对

客户端的 `桶名 + key` 是稳定的逻辑路径，例如 `photos/images/logo.png`。数据库的 `objects` 保存该路径、完整大小、ETag 和元数据，`bucket_folders` 保存一个桶对应的全部蓝奏云目录，`object_segments` 保存每个分卷的文件 ID、目录 ID、实际文件名、序号和校验值。自动分流只改变物理落点，客户端路径保持不变，重启后映射继续有效。

后台和 S3 / OBS 列文件始终查询本地索引，筛选、翻页和普通「刷新」都不会请求蓝奏云。上传成功立即写索引及远端缓存；删除立即移除逻辑对象，远端删除失败则进入清理队列。`remote_files` 持久化最近可见的物理文件库存，`remote_syncs` 记录每个桶最近完整核对时间、扫描数量、失败时间和错误。

后台点击「核对网盘」，或调用已登录且携带 CSRF 的 `POST /api/remote/sync?bucket=桶名`，会分页扫描该桶所有受管目录，直到各目录空页。**整个桶扫描完整且数据有效后**，才在一个事务内替换缓存、更新物理映射与对象状态；任何一页失败、缺字段、重复文件 ID 或分页重叠，都保留上次缓存与对象状态，后台显示错误。没有固定假设每页是 20、50 或其他数量。

| 后台状态 | 含义及访问行为 |
| --- | --- |
| 待核对 | 上传成功但尚未完整扫描，仍可列出和获取直链 |
| 正常 | 最近扫描找到全部分卷，可列出和获取直链 |
| 待复核 | 一次完整扫描未找到全部分卷，保留列表；获取链接及 HEAD / GET 暂时返回 503 |
| 缺失 / 已移出 | 连续两次成功的完整扫描未找到全部分卷，S3 / OBS 列表隐藏且 HEAD / GET 返回 404；后台保留记录和映射 |

失败扫描不累计缺失次数。文件重新出现且所有分卷齐全时，自动恢复正常，并清零缺失次数。检测到文件在**同一桶其他受管目录**中移动时，按文件 ID 更新实际目录；远端重命名同步物理名称，客户端 key 保持不变。分卷有任意一卷缺失，整个逻辑对象进入待复核或缺失状态。只核对目录可见性，不通过下载文件流校验远端内容。

默认 `REMOTE_SYNC_INTERVAL=0`，关闭自动文件核对。上传后更新索引及缓存，普通刷新只查询数据库；外部删除或移动需点击「核对网盘」后才更新状态。若需要自动核对，可将此变量设为正数（秒，最小 60）：每 5 分钟维护时选择一个到期桶，多个桶按上次尝试时间轮转。需要立即检查或再次确认缺失时点击「核对网盘」。扫描期间远端写入串行等待，普通本地列表可继续读取。账号保活独立运行，不触发文件核对。

扫描仅覆盖本系统记录的桶目录。未找到文件可能是被删除，也可能被移到未扫描目录或其他桶，因此不会宣称已从全盘删除，也不会自动删除本地映射。移回原桶任意受管目录后再次核对即可恢复。手动添加的无映射文件只进入物理缓存、计入容量，不会猜测原始 key、自动导入或显示为新的逻辑对象。删除空桶前会重新扫描，发现未索引文件时拒绝删除。

## Docker 部署

~~~bash
cp .env.example .env
# 修改 ADMIN_PASSWORD、PUBLIC_URL
docker compose up -d --build
docker compose logs -f gateway
~~~

Compose 默认将端口绑定在本机 127.0.0.1:8000。对外部署时通过反向代理提供 HTTPS，PUBLIC_URL 设置为公网根地址，例如 https://files.example.com，SECURE_COOKIE=true。代理须保留 Host 和原始路径，传递 X-Forwarded-Proto，并允许实际上传大小、足够长的上传超时。若代理不在 loopback，按 Uvicorn 文档将其 IP 加入可信代理配置，勿向不可信来源开放代理头。

使用单进程、单实例运行；桶映射和远端写入通过进程内锁串行协调，不能启动多个 worker 或让多个实例同时写同一数据目录。镜像以 UID 10001 运行，默认 named volume 自动准备权限；改用 bind mount 时须确保该用户可写。

| 环境变量 | 默认值 | 用途 |
| --- | --- | --- |
| ADMIN_PASSWORD | 首次随机生成 | 管理密码，至少 12 字符 |
| DATA_DIR | data | master.key、临时上传目录及默认 SQLite 数据库 |
| DATABASE_URL | 留空 | 留空使用 SQLite，或配置 MySQL / PostgreSQL 连接地址 |
| PUBLIC_URL | 根据请求推断 | 用户和客户端可访问的根地址 |
| SECURE_COOKIE | false | HTTPS 部署设为 true |
| REMOTE_SYNC_INTERVAL | 0 | 默认关闭自动文件核对；正数启用，最小 60 秒 |
| ACCOUNT_KEEPALIVE_INTERVAL | 1800 | 空闲会话检测间隔（秒），0 关闭，正数最小 60，按维护周期执行 |
| DIRECT_UPLOAD_ENABLED | false | 允许后台为可信 SDK 配发专用直传凭证，客户端会接收账号 Cookie |

## 存储与支持范围

- 原始对象路径、文件名、类型、元数据、目录、分卷映射、远端库存缓存及核对状态保存在选定数据库。远端物理文件名使用随机名称，受限扩展名改为 .zip，文件字节保持原样，不是真正压缩包。已有数据库启动时自动增加新表和状态字段。
- PUT 只有在所有分卷上传成功且本地索引原子提交后才返回成功。覆盖先上传新版本，再更新映射并清理旧分卷；中途失败保留旧版本。删除先移除逻辑对象，再清理远端分卷；远端清理失败进入队列，在后台提示并可重试。
- 新安装默认完整对象上限 4096 MiB、每卷 100 MiB，超过每卷上限自动按字节切分；每卷上限需按账号实际允许大小设置。旧配置的完整对象上限保留，例如原来是 100 MiB，升级后需先调大才能上传更大文件。S3 Multipart 先在本机暂存并合并，随后仍按每卷上限上传到蓝奏云；客户端上传分段与远端分卷相互独立。空文件是否能存储仍取决于蓝奏云服务器，拒绝时上传返回错误。
- 普通上传需容纳完整文件及额外一个远端分卷；S3 分段合并期间约需完整文件两倍加一个远端分卷的空间。客户端下载合并约需完整文件两倍空间。未完成分段默认保留 24 小时，启动、新建分段、删除桶、后台清理和每 5 分钟维护时回收；维护同时检查账号保活、重试远端垃圾清理；仅显式启用自动核对后才刷新到期桶库存。
- 支持 List/Create/Head/Delete Bucket；ListObjects V1/V2、prefix、delimiter、分页；Put/Get/Head/Delete Object、批量删除；分段初始化、上传、列出、完成、终止；AWS V4/V2、OBS 签名及预签名 URL。空桶可删除，其蓝奏云目录也会删除。
- 不支持虚拟主机寻址、桶 ACL/Policy、版本管理、对象 Copy、Tagging、跨域浏览器 SDK、事件通知、对象锁等完整云存储功能；相关已识别操作返回 501。Multipart 上传任务列表为基础列表，不支持任务列表的 marker/delimiter 分页。

**备份数据库及整个 DATA_DIR。** SQLite 停服后复制最可靠；在线备份需使用 SQLite backup API。MySQL / PostgreSQL 使用对应数据库备份工具，并保留同一份 master.key。丢失索引会失去原路径与远端文件的映射；丢失 master.key 无法解密账号、访问密钥及 Cookie。Docker 使用 gateway-data 卷保存这些数据。

## 验证

~~~powershell
.venv/Scripts/python.exe -m pip install -e '.[test]'
New-Item -ItemType Directory .test-tmp -Force
.venv/Scripts/python.exe -m pytest -q --basetemp=.test-tmp/manual
~~~

已安装 Chrome 时，可以单独运行控制台浏览器回归测试。测试使用临时网关和模拟网盘，覆盖首次配置、混合上传、筛选、长文件名、移动端布局和失败重试。Playwright 只用于该项测试。

~~~powershell
.venv/Scripts/python.exe -m pip install playwright
.venv/Scripts/python.exe -m pytest -q tests/console_browser.py --basetemp=.test-tmp/browser
~~~

集成测试启动真实 HTTP 服务，使用 boto3 和华为 OBS SDK 检查签名、上传、列表、下载、桶隔离、分段和失败恢复；远端网盘在测试中使用替身。蓝奏云适配层另用受控 HTTP 响应验证新旧登录、Cookie 归属检查、multipart 表单和直链解析。测试不消耗真实网盘账号。

测试涵盖自动分卷、目录分流、跨目录分页、直链重定向、本地合并、校验与重试、旧索引迁移、覆盖失败回滚及维护清理。Compose 配置校验通过；Docker 镜像构建因 Docker Hub 基础镜像拉取网络超时未完成。

2026-12-11：76 项测试用例均已验证通过：完整回归 75 项通过，随后补充的发送期间源文件变化保护用例 1 项通过，并重跑了 3 项直传与恢复用例。使用真实 SQLite、MySQL 8.4 和 PostgreSQL 16 验证读写、事务回滚、最长对象路径、大小写及末尾空格区分、分段覆盖、SDK 任务提交和重启持久化。SDK 测试覆盖文件字节直传、分卷分流与容量预留、结果回报核验、响应丢失恢复、禁止不明确结果自动重发、取消及孤立文件回收、凭证撤销、Cookie 域和请求大小限制；蓝奏云远端仍使用测试替身。账号测试验证空闲保活、Cookie 加密更新、登录失效恢复、重登退避及网络故障不触发密码重登。远端核对测试覆盖缓存分页、整桶扫描失败保留状态、外部删除两次确认、目录间移动、分卷缺失及恢复和桶删除前复核。Python 编译、JavaScript 语法、97 处页面元素引用、依赖一致性和 CLI 帮助检查通过，浏览器验证后台直传设置面板显示正常且无脚本错误；此前 Compose 配置检查通过。

默认测试使用 SQLite，外部库用例跳过。验证外部库时，设置 `TEST_MYSQL_URL` 和 `TEST_POSTGRESQL_URL` 为一次性测试数据库地址。每次运行使用新的空库；测试会写入加密配置，不要指向生产库或复用其他数据目录的数据库。

本项目使用蓝奏云网页接口；网页、验证策略及下载域名变化可能影响可用性。当前未使用用户真实凭证完成账号登录和上传联调，首次连接请用小文件验证完整流程。

## 参考项目

- https://github.com/chenhb23/lanzouyun-disk — 网盘任务 API 与上传表单参考，MIT。
- https://github.com/hanximeng/LanzouAPI — 分享页、CDN 挑战和直链流程参考，MIT。
- https://github.com/5ime/Lanzou_API — 解析流程对照参考，未复制其源码。
- https://github.com/Yu2002s/SplitLanzou — 分卷方案参考；本项目实现独立的下载清单与客户端，未集成其代码或分卷格式。

参考版本和 MIT 声明见 THIRD_PARTY_NOTICES.md。
