# Flocks 的 PostgreSQL 与 Docker Compose 部署

适用于单机、单应用实例。宿主机准备 Docker Engine 或 Docker Desktop（Linux 容器模式）、Docker Compose v2.20+ 和 Python 3.10+。以下命令都在仓库根目录执行。启动脚本只依赖 Python 标准库。Windows 上也可以把 `python` 换成 `.\.venv\Scripts\python.exe`。

```sh
docker version
docker compose version
python docker/stack.py test
python docker/stack.py dev up
python docker/stack.py dev admin
```

首次构建需要联网下载 Python、Node 依赖和浏览器。开发入口为 http://127.0.0.1:5173 ，API 健康检查为 http://127.0.0.1:8000/health 。通过交互命令创建第一个管理员，密码不会出现在命令行参数里。已有用户时该命令会拒绝覆盖。

| 环境 | Compose 项目 | 服务和端口 | 数据 |
| --- | --- | --- | --- |
| 测试 | flocks-test | db、app、check，无宿主机端口 | 每次测试结束清理该项目的容器和卷 |
| 开发 | flocks-dev | Vite 5173、API 8000、PG 5433，仅本机 | 独立的 pgdata 和 state 卷 |
| 生产 | flocks-prod | 应用 5173，仅本机，PG 仅容器网络 | 独立的 pgdata 和 state 卷 |

脚本合并 `docker/compose.yaml` 和对应的 `compose.<环境>.yaml`。数据库采用 PostgreSQL 17。首次运行时在 `docker/.local/<环境>/` 生成独立的数据库管理密码、普通用户密码和 DSN。文件通过 Compose secrets 挂载，应用只接收 DSN。这个目录已排除在 Git 和镜像构建上下文之外。限制该目录的宿主机访问权限，妥善保管并单独备份这些文件。已有数据库卷仅在首次初始化时读取建库脚本，删除密钥再生成会导致密码不匹配。

## 开发和测试

```sh
python docker/stack.py dev config
python docker/stack.py dev ps
python docker/stack.py dev logs
python docker/stack.py dev down
python docker/stack.py test
```

要复用刚通过测试的本地镜像，可执行 `docker tag flocks:test flocks:dev`，再执行 `python3 docker/stack.py dev up --no-build`。仅在本地镜像与当前代码和依赖一致时使用该选项。

### Ubuntu WSL

在仓库根目录执行下列命令。若当前用户可直接访问 Docker，可省略 sudo。WSL 空闲退出会停止 Docker 服务，最后一条命令保持终端会话，直到开发数据库停止。

```sh
sudo python3 docker/stack.py dev up
sudo docker wait flocks-dev-db-1
```

首次使用时，另开 WSL 终端在仓库根目录执行 `sudo python3 docker/stack.py dev admin`，按提示创建管理员。通过容器代理访问时，网页可能不允许初始化管理员。

执行 `sudo python3 docker/stack.py dev down` 可停止服务并保留数据卷。已有镜像且无需重建时，启动命令可追加 `--no-build`。

开发模式挂载 `flocks/` 和 `webui/src/`，后端启用 reload，前端用 Vite 代理到 app。依赖、构建配置和其他文件变动后重新执行 dev up。普通 down 保留卷。端口可用 WEB_PORT、API_PORT 和 PG_PORT 环境变量覆盖。在同机启动生产和开发时，先给其中一个环境指定不同的 WEB_PORT。桌面数据库客户端使用 127.0.0.1、5433、库名和用户名 flocks，密码见 `docker/.local/dev/password`。

在 Ubuntu WSL 中使用 `python3 docker/stack.py test`。测试命令构建本地镜像，等待数据库登录检查和应用 /health 成功，再执行以下检查。

1. `docker/pg_smoke.py` 禁止 SQLite 连接，运行应用写入、回滚、搜索和场景用例，并从独立 PostgreSQL 连接核对提交的记录。
2. `docker/migration_smoke.py` 在临时目录生成五个旧版 SQLite 样本，导入独立的 `flocks_import_test` 数据库，核对内容并确认重复导入被拒绝。
3. pytest 使用独立的 SQLite 测试夹具运行存储、场景、SOC 和工作流回归用例。

测试脚本会写入数据并创建测试管理员，只能对隔离测试库使用。退出码由检查容器返回。强制中断后可先执行 `python3 docker/stack.py test down`，再重新运行测试。

## 在本机运行后端

PostgreSQL 是默认后端。需要用 Compose 单独启动开发数据库时，在仓库根目录执行以下命令。请先停止同一开发库上的其他应用实例。

```powershell
.\.venv\Scripts\python.exe docker/stack.py dev db
$env:FLOCKS_DB_DSN_FILE = (Resolve-Path .\docker\.local\dev\host-dsn).Path
.\.venv\Scripts\flocks.exe serve --host 127.0.0.1 --port 8000
```

## 连接已有 PostgreSQL

给应用独立的空数据库和普通账号，需要 CONNECT 及目标 schema 的 USAGE、CREATE 权限。建议使用 UTF8、C 排序规则。以下为 PowerShell 示例，DSN 文件只包含一行连接串，密码中的特殊字符应做 URL 编码。远程连接按部署环境配置证书，例如在 URL 中使用 sslmode=verify-full。

```powershell
uv sync --locked
$env:FLOCKS_DB_BACKEND = "postgresql"
$env:FLOCKS_DB_DSN_FILE = (Resolve-Path .\docker\.local\external\dsn).Path
.\.venv\Scripts\flocks.exe serve --host 127.0.0.1 --port 8000
```

提前创建上面的私有文件，格式为 `postgresql://flocks:PASSWORD@HOST:5432/flocks`。也可以单独使用 FLOCKS_DB_DSN。两个 DSN 变量互斥。未设置后端且没有旧后端配置时默认使用 PostgreSQL。旧环境如显式指定了 SQLite，请将 FLOCKS_DB_BACKEND 改为 postgresql。缺少连接串或连接失败会报错，不回退到 SQLite。

首次启动创建表和索引。会话、用户、任务、工作流、渠道绑定、用量、记忆索引、设备、场景记录以及 SOC 告警、去重、活动和统计均使用 PostgreSQL。全文检索使用 simple 分词与 GIN 索引，匹配和排序可能与 SQLite FTS5 不同。原有工作区文件、附件、插件、笔记和配置仍保存在文件系统，需保留 state 卷。请保持单应用实例。

## 从旧 SQLite 迁移

仅新安装可以直接启动。已有数据时先停掉所有写入进程，备份原数据目录和配置，保留 WAL 等旁路文件。将 DSN 指向专用空库，先执行导入，再启动应用。以下路径替换为旧库所在目录。

在 WSL 中可使用开发环境的空库。以下命令需要在首次启动应用之前运行，将 `SOURCE` 设为包含旧库的目录。

```sh
python3 docker/stack.py dev db
export FLOCKS_STAGE=dev FLOCKS_IMAGE=flocks:dev
docker compose -p flocks-dev -f docker/compose.yaml -f docker/compose.dev.yaml \
  run --build --rm --no-deps -v "${SOURCE:?Set SOURCE}:/legacy:ro" \
  app python -m flocks.storage.import_sqlite /legacy
unset FLOCKS_STAGE FLOCKS_IMAGE
python3 docker/stack.py dev up
```

```powershell
.\.venv\Scripts\python.exe -m flocks.storage.import_sqlite "D:\backup\flocks-data"
```

脚本以只读方式打开目录内的 flocks.db、tasks.db、workflow.db、scene_data.db 和 soc.db，按依赖顺序导入并核对行数。全文检索索引与 SOC 看板事实表由 PostgreSQL 重建。遇到未知表、重复来源或目标已有业务数据时会拒绝导入。导入失败时数据事务回滚，初始化的空表可能保留。脚本不会自动改动旧数据库或连接配置。上线前请核对账号、会话、任务、工作流和告警，并保留旧库备份。

## 发布生产版本

1. 提交变更，在目标仓库启用 GitHub Actions 和 GHCR 写权限。发布 GitHub Release 后，`docker-publish.yml` 先在 Linux amd64 运行 Compose 测试，通过后构建并推送 amd64、arm64 镜像。发布标签使用 Docker 支持的版本号。测试与多架构发布为两次构建。
2. 生产机检出对应版本的部署文件，私有包先用 docker login ghcr.io 登录。使用实际发布的版本替换下例标签，优先使用镜像 digest。生产配置拒绝 latest，不挂载源码。
3. 执行部署并创建管理员。默认只监听服务器回环地址。对外服务时在前面配置 HTTPS 反向代理，代理到 127.0.0.1:5173，并支持 WebSocket 与流式响应。保持数据库端口关闭。

```sh
python docker/stack.py prod config --image ghcr.io/pwddd/flocks:v1.0.0
python docker/stack.py prod deploy --image ghcr.io/pwddd/flocks:v1.0.0
python docker/stack.py prod admin
python docker/stack.py prod ps
curl -fsS http://127.0.0.1:5173/health
```

部署会拉取镜像、启动服务并等待健康检查。成功版本保存在 `docker/.local/prod/image`。实际发布到其他仓库时修改镜像所有者。首次上线后验证登录、创建会话、执行任务和工作流，并演练恢复。

## 备份、升级与回滚

```sh
python docker/stack.py prod backup
python docker/stack.py prod deploy --image ghcr.io/pwddd/flocks:v1.1.0
python docker/stack.py prod logs
```

备份期间应用短暂停机，脚本在 finally 中重新启动应用。输出目录含 pg_dump 自定义格式的 flocks.dump、运行目录 state.tar.gz 和原镜像引用 image。请将完整备份加密复制到异机，并定期演练恢复。备份中可能包含账号、令牌和工作区内容。

若新版本启动失败且数据库结构兼容，显式部署备份记录的旧镜像即可回滚。若数据或结构已变更，先隔离失败实例，保留原卷，在无同名项目卷的新主机恢复可信备份。恢复时会创建新数据库凭据，并用 flocks 角色还原表。镜像必须与备份的 image 文件一致。

```sh
python docker/stack.py prod restore --from-dir /backup/20261231T120000Z --image ghcr.io/pwddd/flocks:v1.0.0
python docker/stack.py prod up
python docker/stack.py prod ps
```

恢复确认后再切换流量，避免两个实例同时消费任务。数据库主版本升级需单独规划导出、导入与校验。
