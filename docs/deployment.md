# 校内服务器部署（Linux + Docker，局域网 HTTP）

本文面向校内服务器管理员：一台放在机房或实验室的 Linux 机器，通过实验室 Wi-Fi / 校园内网用浏览器访问。
部署形态是 **Docker Compose 两个服务**（`app` + `db`），**只做局域网 HTTP，不做公网**。

> 本文只描述服务器部署。个人电脑上的 Windows / macOS 安装包见 [desktop-packaging.md](desktop-packaging.md)；
> 本机开发与答辩演示见 [README 第五节](../README.md#五快速开始)。

---

## 1. 边界与架构

```
校内局域网（10.x / 192.168.x）
        │  HTTP 8000（只对可信网段开放）
        ▼
┌───────────────────────────────┐
│ app 容器  uvicorn :8000        │  FastAPI + Jinja 模板
│   DATABASE_URL → db:5432       │
└───────────────┬───────────────┘
                │ compose 内部网络
┌───────────────▼───────────────┐
│ db 容器   PostgreSQL 16        │  pgvector / pg_trgm / pgcrypto
│   + pg_stat_statements         │  数据卷 pgdata
│   5433 只发布到 127.0.0.1      │  ← 局域网连不上
└───────────────────────────────┘
```

要点：

- **只有一个入口**：宿主机的 8000。数据库端口只绑定 `127.0.0.1:5433`，供本机运维脚本使用。
- 所有业务状态都在 PostgreSQL 里（`app` schema 的业务表 + `t2s` 只读视图 + `meta.schema_migrations`）。
  `app` 容器不挂数据卷，重建镜像不丢数据；**备份 = 数据库逻辑备份**（见第 8 节）。
- 明文 HTTP 意味着同网段可以嗅探会话 Cookie 和登录密码。**只放在可信网络**；
  有条件就按第 9.3 节加一层自签 HTTPS，再把 `SESSION_COOKIE_SECURE` 打开。
- 单实例假设：登录限流计数、会话签名都在进程内，不要起多个 `app` 副本。

---

## 2. 目录规划

| 路径 | 用途 | 是否进备份 |
| --- | --- | --- |
| `/opt/learning-space` | 代码、`docker-compose.yml`、`.env` | `.env` 单独保管 |
| Docker 卷 `learning-space_pgdata` | PostgreSQL 数据文件（唯一业务状态） | 通过逻辑备份 |
| `/var/backups/learning-space` | `pg_dump` 生成的 `.dump` 与 `backup.log` | 备份本身 |
| `/etc/systemd/system/learning-space.service` | 开机自启（可选，见 5.3） | — |

`.env` 权限设为 `600`，属主是运行 compose 的账号；不要提交到 Git（仓库已忽略）。

---

## 3. 前置条件

- Linux x86_64 / arm64，**2 vCPU、4 GB 内存、20 GB 磁盘**起步（数据量按 1 万条消息估算 < 1 GB）。
- Docker Engine 24+ 与 Docker Compose v2（`docker compose version`）。
- 固定内网 IP 或内网 DNS 名，例如 `learning.example.internal` / `10.20.1.15`。
- 出网：首次 `docker compose up --build` 需要拉取 `python:3.13-slim`、`pgvector/pgvector:pg16` 和 Python 依赖。
  完全离线时在能出网的机器上 `docker save` / `docker load` 镜像，或搭私有 registry。
- 可选但推荐：宿主机装 PostgreSQL 16 客户端（`pg_dump` / `pg_restore`），这样备份脚本能直接调用
  `scripts/backup.py`；没装也能用容器内 `pg_dump` 兜底。
- 时间同步：`timedatectl set-ntp true`。会话过期、复习到期日都依赖系统时间。
- 防火墙只放行 8000（或 443），**不放行 5433**。

---

## 4. 配置：`.env` 必填项

```bash
cd /opt/learning-space
cp deploy/lan.env.example .env
chmod 600 .env
```

### 4.1 必填

| 变量 | 值 | 说明 |
| --- | --- | --- |
| `APP_ENV` | `lan` | 局域网明文 HTTP 模式，见 4.2 |
| `SESSION_SECRET` | ≥ 32 字符随机串 | 缺失或仍是仓库默认值时**拒绝启动** |
| `BIND_HOST` | `0.0.0.0` | 容器内监听地址；对外范围由 `ports` + 防火墙决定 |
| `INIT_DB` | 首次 `1`，之后 `0` | `1` 时容器启动会建库/建视图/建角色/应用迁移，见第 5 节 |
| `SEED_DEMO` | `0` | **正式库必须为 0**，否则会写入 README 里公开密码的演示账号 |
| `SESSION_COOKIE_SECURE` | `false` | HTTP 下必须为 false，否则浏览器丢弃会话，表现为登录后又回登录页 |
| `ADMIN_DATABASE_URL` | `postgresql://postgres:<密码>@127.0.0.1:5433/postgres` | 只给宿主机上的 `scripts/backup.py` 用 |

生成密钥（不要把输出贴进聊天记录或提交）：

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"
# 或
openssl rand -base64 48
```

`SESSION_SECRET` 变更的后果：所有现有会话立即失效；如果 `AI_SETTINGS_KEY` 留空，
设置页里保存的 AI Key 密文也无法再解密（需要用同一个 `SESSION_SECRET`，或显式设置并保管 `AI_SETTINGS_KEY`）。
**把 `.env` 和备份分开存放、一起恢复。**

### 4.2 `APP_ENV=lan` 的判定规则

| 行为 | `dev` | `lan` | `production` |
| --- | --- | --- | --- |
| 会话 Cookie `Secure` | 否 | **默认否**（`SESSION_COOKIE_SECURE=true` 可开） | 是（桌面模式例外除外） |
| `Strict-Transport-Security`（HSTS） | 否 | 否 | 是 |
| 其余安全响应头（`nosniff` / `DENY` / Referrer / Permissions） | 是 | 是 | 是 |
| `SESSION_SECRET` ≥ 32 且非默认 | 不检查 | **强制** | 强制 |
| 登录页演示账号一键入口 | 显示 | 隐藏 | 隐藏 |
| 本地 CLI 会话导入默认开关 | 开 | 关 | 关 |
| 启动日志 | — | 打印“局域网 HTTP 模式，仅限可信网络” | — |

实现位置：`app/config.py` 的 `is_lan` / `cookie_secure` / `hsts_enabled`，以及
`app/security.py` 的 `ensure_production_settings()`（在 `app/main.py` 的 lifespan 启动时调用）。

`COOKIE_SECURE` 作为 `SESSION_COOKIE_SECURE` 的别名也可识别，但文档以 `SESSION_COOKIE_SECURE` 为准。

### 4.3 数据库密码（可选加固）

默认连接串沿用仓库里的开发密码（`ls_app_dev_pw` / `t2s_dev_pw` / `postgres`）。
共用同一台机器的同学如果拿到 `.env` 或能 `docker exec`，等于拿到数据库；按下面轮换一次：

```bash
# 1) 改角色密码（在 db 容器里用 postgres 身份执行）
docker compose -f docker-compose.yml -f deploy/docker-compose.lan.yml exec -T db \
  psql -U postgres -c "ALTER ROLE ls_app WITH PASSWORD '＜新密码＞';"
docker compose -f docker-compose.yml -f deploy/docker-compose.lan.yml exec -T db \
  psql -U postgres -c "ALTER ROLE t2s_reader WITH PASSWORD '＜新密码＞';"
docker compose -f docker-compose.yml -f deploy/docker-compose.lan.yml exec -T db \
  psql -U postgres -c "ALTER ROLE postgres WITH PASSWORD '＜新密码＞';"
```

2) 在 `.env` 里取消注释并填写 `LAN_DATABASE_URL` / `LAN_T2S_DATABASE_URL` / `LAN_ADMIN_DATABASE_URL`
（以及 `LAN_POSTGRES_PASSWORD`，它只在首次 initdb 生效），同步更新宿主机的 `ADMIN_DATABASE_URL`。
3) **把 `INIT_DB` 改成 `0`**，然后 `docker compose ... up -d` 重建 `app` 容器。

> 原因：`sql/roles.sql` 每次被 `scripts/init_db.py` 执行时都会把 `ls_app` / `t2s_reader`
> 的密码重置为开发默认值，而 `INIT_DB=1` 会在每次容器启动时执行它。
> 轮换密码后必须 `INIT_DB=0`，升级时改用 `scripts/migrate.py`（它只应用迁移，不碰角色密码）。

验证连接串（不打印密码）：

```bash
docker compose -f docker-compose.yml -f deploy/docker-compose.lan.yml exec -T app \
  python -c "from app.db import check_main_db, check_t2s_db; check_main_db(); check_t2s_db(); print('db ok')"
```

`TEST_DATABASE_URL` 保持默认即可：服务器上不跑 `pytest` / `scripts/verify.py`，
轮换密码后它指向的测试库本来也不存在。

---

## 5. 首次部署

```bash
cd /opt/learning-space
sh deploy/bootstrap-lan.sh      # 生成 .env（随机 SESSION_SECRET；已存在则不覆盖）
export COMPOSE_FILE="docker-compose.yml:deploy/docker-compose.lan.yml"   # 本 shell 内有效
docker compose up -d --build
```

首次启动的顺序（`scripts/docker_entrypoint.sh` → `scripts/init_db.py --skip-test`）：

1. 等 `db` 通过 `pg_isready` 健康检查；
2. 以 `postgres` 身份创建 `learning_space` 库（不存在时）；
3. 执行 `sql/schema.sql`（业务表、约束、索引、触发器）、全部 `sql/migrations/*.sql`、`sql/views.sql`、`sql/roles.sql`；
4. `SEED_DEMO=0` 时跳过演示数据；
5. 启动 `uvicorn app.main:app`。

检查：

```bash
docker compose ps
docker compose logs --tail=50 app
curl -s http://127.0.0.1:8000/healthz
```

`/healthz` 返回 200 且 `db`/`t2s_db` 均为 `up` 即正常。此时 `initialized` 还是 `false`，因为库里还没有账号。

### 5.1 创建第一个管理员

服务器模式没有 `/setup`（它只在桌面模式且空库时开放），用仓库里的脚本建号：

```bash
docker compose exec app python deploy/create_admin.py --username teacher --role admin
# 交互式输入密码（≥ 8 位，不回显）
```

建完后再建学生账号：

```bash
docker compose exec app python deploy/create_admin.py --username student01 --role student
```

> 服务器模式下 `/groups`、`/tutor`、`/text2sql` 等学习页面只对学生开放，管理员账号只用于用户管理、审计与观测。部署后至少建一个学生账号才能验证学习功能。

建号完成后把 `.env` 里的 `INIT_DB=1` 改成 `INIT_DB=0`：初始化只需一次，之后升级统一用
`scripts/migrate.py`（容器内执行 `python scripts/migrate.py`）。`roles.sql` 每次初始化都会把
`ls_app`/`t2s_reader` 的密码重置为开发默认值，这是避免重复初始化的另一个原因。

账号写入 `app.users`，密码以 PBKDF2-HMAC-SHA256 哈希保存，审计触发器会记录这一次插入（不记密码列）。

### 5.2 收尾

```bash
# 1) .env 里把 INIT_DB 改成 0，避免每次启动重复执行 schema/roles.sql
# 2) 让 app 容器带上新环境变量
docker compose up -d

# 3) 浏览器访问
#    http://10.20.1.15:8000/
```

登录后建议先到“管理 → AI 设置”确认模式（没有 Key 时全部走离线规则，页面会标注）。

### 5.3 开机自启（可选）

`deploy/docker-compose.lan.yml` 已经给两个服务加了 `restart: unless-stopped`，Docker 守护进程重启会把容器拉起。
如果希望“先 `compose up` 再交给 Docker 守护”，可以装仓库里的 systemd 单元：

```bash
sudo cp deploy/learning-space.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now learning-space.service
systemctl status learning-space.service
```

单元里写死了 `WorkingDirectory=/opt/learning-space` 和 `/usr/bin/docker`，按实际路径改；运行用户需要能访问 Docker 守护进程（root 或 `docker` 组）。

---

## 6. 账号与注册策略

- **没有自助注册入口。** 本版本没有 `/register` 路由；`/setup` 仅在 `LS_DESKTOP_MODE=1` 且库中无账号时可用，
  服务器部署访问 `/setup` 直接 404。默认状态就是“关闭注册”。
- **“开关”在哪**：代码里没有 `ALLOW_REGISTRATION` 这类配置，“关闭”是结构性的（无路由 + `/setup` 仅桌面模式）。
  要“打开”只能改代码新增注册路由（并配套审核、限流、邀请码），不建议在校内服务器上临时改；
  当前可用的“开”就是维护者用下面这条命令批量建号。
- **建号**：只能用 `deploy/create_admin.py`（管理员或学生），由维护者在服务器上执行。脚本支持
  `--password-stdin` 做批量初始化，避免密码出现在 `ps` / shell history：

  ```bash
  printf '%s' "$INITIAL_PASSWORD" | docker compose exec -T app \
    python deploy/create_admin.py --username student02 --role student --password-stdin
  ```

- **一个班的账号**：用 `deploy/create_accounts.py` 读 CSV 批量建号，随机密码写到指定文件（600），
  已存在的用户名自动跳过：

  ```bash
  # accounts.csv: username,display_name,role
  docker compose exec -T app python deploy/create_accounts.py accounts.csv \
    --output accounts-created.csv
  ```

  把 `accounts-created.csv` 分发给本人后删除；改密码仍用 `create_admin.py --reset-password`。

- **停用/启用**：管理员登录后进入“管理”页，点用户行的“停用/启用”（`POST /admin/users/{id}/toggle`）。
  停用后 `authenticate()` 直接返回空，登录提示“用户名或密码错误，或账号已被停用”。
- **修改密码**：当前版本没有网页改密入口，用同一个脚本重置：

  ```bash
  docker compose exec app python deploy/create_admin.py --username student01 --reset-password
  ```

  重置不会让已登录的浏览器立即掉线（会话里只存 `user_id`，按 `SESSION_MAX_AGE` 过期）；
  需要立刻失效时先停用账号，或整体更换 `SESSION_SECRET`（会让所有人重新登录）。

  查看账号清单：

  ```bash
  docker compose exec -T db psql -U postgres -d learning_space -c \
    "SELECT id, username, system_role, is_active FROM app.users ORDER BY id;"
  ```

- **管理员≠学习者**：非桌面模式下管理员账号只看到用户、聚合统计、审计与数据库观测，
  不能进入课程学习页面（`can_learn` 判定）。给老师建 `student` 账号来用学习功能。

- **把测试账号交给学生**：开启登录页的「查看课程测试账号」入口，学生打开 `/demo-accounts` 自助查看，
  不需要管理员逐个转发密码。

  ```bash
  cd /path/to/learning-space
  mkdir -p deploy/accounts
  # 生成 CSV：username,password,role,display_name（可用批量建号脚本的 --output 结果）
  cp ~/.team_accounts.csv deploy/accounts/demo-accounts.csv
  chmod 644 deploy/accounts/demo-accounts.csv   # 容器内 app 用户需要读权限
  grep -q '^SHOW_DEMO_ACCOUNTS=' .env || echo 'SHOW_DEMO_ACCOUNTS=1' >> .env
  docker compose -f docker-compose.yml -f deploy/docker-compose.lan.yml up -d
  ```

  说明：

  - `deploy/docker-compose.lan.yml` 已把 `./deploy/accounts` 只读挂到容器的 `/accounts`；
    `SHOW_DEMO_ACCOUNTS=0` 时页面返回 404。
  - **文件必须是 0644**：容器以非 root 的 `app` 用户运行，`600` 会读不到（日志里是 `PermissionError`）。
    这个文件已在 `.gitignore` 中，不要提交。
  - 页面只展示 `username` / `password` / `role` / `display_name` 四列；管理员账号不要放进去。
  - 关闭：删除该文件或把 `SHOW_DEMO_ACCOUNTS` 改回 `0`。

---

## 7. 升级流程

```bash
cd /opt/learning-space

# 所有命令都带覆盖文件，否则会丢失 /accounts 挂载与 SHOW_DEMO_ACCOUNTS
COMPOSE="docker compose -f docker-compose.yml -f deploy/docker-compose.lan.yml"

# 1) 先备份（失败就停在这里）
sh deploy/backup.sh

# 2) 拉新代码 / 换部署包
git fetch origin && git merge --ff-only origin/main

# 3) 先重建镜像：新迁移文件必须进入镜像，后面的 migrate 才能看到
$COMPOSE build app

# 4) 用新镜像检查并应用迁移；服务器没有 _test 库，必须指定主库
$COMPOSE run --rm -T app python scripts/migrate.py --database learning_space --check
$COMPOSE run --rm -T app python scripts/migrate.py --database learning_space

# 5) 启动新容器并验收
$COMPOSE up -d
curl -s http://127.0.0.1:8000/healthz
$COMPOSE logs --tail=50 app
```

说明：

- **迁移必须在重建镜像之后执行**。`migrate.py` 读取的是容器内的 `sql/migrations/`；
  旧镜像看不到新迁移，先跑迁移会显示“已是最新”。
- `scripts/migrate.py` 默认目标库是 `learning_space` **和** `learning_space_test`；服务器上只初始化了主库，
  所以务必带 `--database learning_space`，否则会因测试库不存在而报错。
- 迁移记录在 `meta.schema_migrations`（`000_baseline` + `NNN_xxx`）。`--check` 有输出时退出码为 1，可直接用于脚本判断。
- 若保持 `INIT_DB=1`，容器启动时 `scripts/init_db.py` 也会应用待执行迁移（bootstrap 路径）；
  但它同时会重跑 `sql/roles.sql`（重置角色密码），所以生产环境推荐 `INIT_DB=0` + 手动 `migrate.py`。
- 迁移只做增量（加表/加列/加索引）。回滚代码时如果新代码已经写过新列，旧版本一般仍可读；
  真正不兼容时按第 8.2 节从备份恢复，并接受“回滚点之后的数据丢失”。
- 升级窗口建议在无课间。迁移期间 `app` 仍可写旧表结构，但长时间 DDL 会持锁。

---

## 8. 备份与恢复

### 8.1 备份

`scripts/backup.py` 的做法：

- 用 `pg_dump --format=custom` 导出 `learning_space`，文件名 `learning-space-YYYYMMDD-HHMMSS.dump`；
- 连接串取 `ADMIN_DATABASE_URL`（宿主机走 `127.0.0.1:5433`），密码通过 `PGPASSWORD` 传给子进程，不写进命令行；
- 默认保留最近 10 份（`--keep`），按修改时间从新到旧删除；
- 恢复默认只允许写回 `*_test` 库，覆盖正式库必须显式 `--force`。

`deploy/backup.sh` 是在它外面的运维包装（POSIX sh）：

- 有 `pg_dump` 时调用 `scripts/backup.py`；
- 没有 `pg_dump`（最小化服务器）时回退到 `docker compose exec -T db pg_dump`，
  自定义格式写到宿主机 `$BACKUP_DIR`，并按份数自行保留；
- 日志追加到 `$BACKUP_DIR/backup.log`，超过 1 MiB 自动轮转为 `.log.1`；
- 中断只留下 `.part`，不会把残缺文件当有效备份（`prune` 只匹配 `*.dump`）。

手工跑一次（`sh` 调用不依赖文件的执行位；也可以 `chmod +x deploy/backup.sh` 后直接执行）：

```bash
BACKUP_DIR=/var/backups/learning-space KEEP=30 sh deploy/backup.sh
tail -n 5 /var/backups/learning-space/backup.log
```

cron（每天 03:17，保留 30 天量级）：

```cron
# /etc/cron.d/learning-space-backup
SHELL=/bin/sh
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
17 3 * * * root cd /opt/learning-space && BACKUP_DIR=/var/backups/learning-space KEEP=30 sh deploy/backup.sh >/dev/null 2>&1
```

没有 root 权限时，直接加到当前用户的 crontab（本机部署就是用这种方式）：

```cron
0 3 * * * cd /home/database/learning-space && COMPOSE_FILE=docker-compose.yml:deploy/docker-compose.lan.yml sh deploy/backup.sh >/dev/null 2>&1
```

> `COMPOSE_FILE` 要带上局域网覆盖文件，否则 cron 里的 `docker compose` 找不到 `deploy/docker-compose.lan.yml` 里声明的服务配置（不影响备份本身，但保持与手工执行一致）。

保留策略建议：

- 每日 1 份，保留 30 份（约 1 个月）；
- 每月 1 号把当天的 `.dump` 复制到另一块磁盘 / NAS，命名加 `-monthly`；
- 磁盘告警阈值放在 80%；`.dump` 通常只有几十 MB，但导入大量对话后会增长。

**备份内容与边界**：

| 在备份里 | 不在备份里 |
| --- | --- |
| `app` schema 全部表与数据（账号、课程、会话、消息、批注、复习、审计…） | `pgdata` 原始数据文件（不拷卷） |
| `t2s` 视图与函数、触发器、索引、迁移记录 | 数据库角色与其密码（`pg_dump` 不含 cluster 级角色） |
| `meta.schema_migrations` 版本 | `.env`（含 `SESSION_SECRET`、`AI_SETTINGS_KEY`） |

所以恢复演练要同时准备：`.dump` + 同一份 `.env`。角色由首次 `init_db` 创建；新机器恢复前先完成第 5 节初始化。

### 8.2 恢复

正式恢复（会覆盖当前库，先停应用避免后台写入）：

```bash
cd /opt/learning-space
docker compose stop app

# 建议先把当前库再导一份，万一恢复的是错文件
sh deploy/backup.sh

docker compose exec -T db pg_restore \
  -U postgres -d learning_space --clean --if-exists \
  < /var/backups/learning-space/learning-space-20261201-031700.dump

docker compose start app
curl -s http://127.0.0.1:8000/healthz
```

也可以在宿主机上用 `scripts/backup.py --restore`（要求宿主机有 Python 依赖、`pg_restore` 和宿主机版
`ADMIN_DATABASE_URL`；默认只允许恢复到 `*_test`，覆盖正式库必须 `--force`）：

```bash
python3 scripts/backup.py --restore /var/backups/learning-space/xxx.dump --force
```

恢复后检查：

```bash
docker compose exec -T db psql -U postgres -d learning_space -c \
  "SELECT count(*) AS users FROM app.users; SELECT * FROM meta.schema_migrations ORDER BY version;"
```

### 8.3 恢复演练（不碰正式库）

```bash
docker compose exec -T db createdb -U postgres learning_space_test   # 已存在会报错，可忽略
docker compose exec -T db pg_restore -U postgres -d learning_space_test \
  --clean --if-exists < /var/backups/learning-space/xxx.dump
docker compose exec -T db psql -U postgres -d learning_space_test -c "SELECT count(*) FROM app.messages;"
```

演练完 `docker compose exec -T db dropdb -U postgres learning_space_test`，
避免下次 `scripts/verify.py` 用到陈旧数据。恢复演练要确认两件事：迁移版本号一致、`app.users` 行数非零。

### 8.4 RPO / RTO

没有开 WAL 归档，只有每日逻辑备份 → **RPO ≤ 24 小时**。要更小的 RPO 需要：
`archive_mode=on` + 持续归档 + `pg_basebackup`，这已经超出课程项目范围，本文不展开。

---

## 9. 局域网访问与防火墙

### 9.1 只开放 8000

```bash
# 看监听：8000 应是 0.0.0.0/*，5433 必须只有 127.0.0.1
ss -lntp | grep -E ':8000|:5433'
```

**docker 发布的端口会绕过 ufw 的 INPUT 规则**（它走 `DOCKER-USER` 链），所以不要只依赖 `ufw allow`。
两种可靠做法，任选其一：

1. 把 8000 绑到服务器的内网地址（只在该网卡可达）：

   ```yaml
   # deploy/docker-compose.lan.yml 里临时加：
   services:
     app:
       ports:
         - "10.20.1.15:8000:8000"
   ```

2. 在 `DOCKER-USER` 链限制来源网段：

   ```bash
   sudo iptables -I DOCKER-USER -i eth0 -p tcp --dport 8000 \
     ! -s 10.20.0.0/16 -j DROP
   sudo iptables -I DOCKER-USER -i eth0 -p tcp --dport 8000 -s 10.20.0.0/16 -j RETURN
   sudo netfilter-persistent save       # 或 iptables-persistent / 发行版等价命令
   ```

   firewalld 用户：

   ```bash
   sudo firewall-cmd --permanent --add-rich-rule='rule family=ipv4 source address=10.20.0.0/16 port port=8000 protocol=tcp accept'
   sudo firewall-cmd --reload
   ```

**不要把 8000 映射到公网，也不要做 SSH 之外的端口转发。** 需要外部访问就上学校 VPN。

### 9.2 HTTP 明文的风险

- 同网段可被动嗅探 `ls_session` Cookie 和登录表单，直接冒用会话；
- 校园 Wi-Fi 的客户端隔离不等于加密，抓到 Cookie 就能重放；
- 明文下不能开 `Secure` / HSTS（开了反而登录不上），所以只能在“可信网络”假设下运行；
- 如果服务器放在实验室共用网段，建议直接上 9.3 的自签 HTTPS。

### 9.3 可选：自签证书 + 反向代理（不要求实现）

思路：应用只监听回环，Caddy/Nginx 终止 TLS，`SESSION_COOKIE_SECURE=true`、HSTS 自动恢复。

Caddy（自动生成内网 CA，适合内网）：

```caddyfile
# /etc/caddy/Caddyfile
{
    auto_https disable_redirects
}
https://learning.example.internal {
    tls internal
    reverse_proxy 127.0.0.1:8000
}
```

`tls internal` 的根证书在 `/var/lib/caddy/.local/share/caddy/pki/authorities/local/root.crt`，
需要分发到客户端信任库，否则浏览器仍报警告。

Nginx + openssl 自签：

```bash
sudo mkdir -p /etc/nginx/tls
sudo openssl req -x509 -newkey rsa:2048 -nodes -days 825 \
  -keyout /etc/nginx/tls/server.key -out /etc/nginx/tls/server.crt \
  -subj "/CN=learning.example.internal" \
  -addext "subjectAltName=DNS:learning.example.internal,IP:10.20.1.15"
```

```nginx
server {
    listen 443 ssl;
    server_name learning.example.internal;
    ssl_certificate     /etc/nginx/tls/server.crt;
    ssl_certificate_key /etc/nginx/tls/server.key;
    client_max_body_size 8m;          # 导入文件上限 5 MiB + 表单余量

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

同时改部署配置：

```yaml
services:
  app:
    ports:
      - "127.0.0.1:8000:8000"   # 只给本机代理
```

`.env` 设 `SESSION_COOKIE_SECURE=true`。uvicorn 默认信任来自 `127.0.0.1` 的 `X-Forwarded-For`，
所以登录限流仍按真实客户端 IP 计数；如果代理不在本机，需要额外配置可信代理地址。

---

## 10. 排障

| 现象 | 检查 | 处理 |
| --- | --- | --- |
| 容器反复重启，日志出现 `SESSION_SECRET ... 至少 32 字符` | `docker compose logs app` | 按 4.1 生成密钥写入 `.env`，`docker compose up -d` |
| 登录成功又跳回 `/login`，或 Cookie 列表里没有 `ls_session` | 是否 `http://` 访问 + `SESSION_COOKIE_SECURE=true` | `.env` 改 `SESSION_COOKIE_SECURE=false`；反向代理 HTTPS 时才开 |
| `/healthz` 返回 503，`db: error` | `docker compose ps`、`docker compose logs db` | 等 `db` healthy；看 `pgdata` 卷权限/磁盘 |
| `/healthz` 正常但 `initialized: false` | `SELECT count(*) FROM app.users` | 还没建号，执行第 5.1 节脚本 |
| `migrate.py` 报 `database "learning_space_test" does not exist` | 默认目标是两个库 | 加 `--database learning_space` |
| 启动报 `数据库尚未初始化` / 表不存在 | 是否把 `INIT_DB` 改成了 0 又换了空卷 | 临时 `INIT_DB=1` 启动一次，随后改回 0 |
| 8000 端口被占用 | `ss -lntp \| grep :8000` | 停掉占用进程，或把 `ports` 改成 `8080:8000` |
| 页面日期/到期日差一天 | 容器时区 | 确认 `TZ=Asia/Shanghai`（compose 已设置），`docker compose exec app date` |
| 中文显示乱码/`psql` 报编码 | 客户端编码 | `PGCLIENTENCODING=UTF8`，或用 `docker compose exec -T db psql` |
| 备份脚本说找不到 `pg_dump` | 宿主机没装客户端 | 装 `postgresql-client-16`，或让它回退到容器（脚本会自动做） |
| 磁盘满 | `df -h`、`docker system df` | 调小 `KEEP`、清理旧镜像 `docker image prune` |

常用命令：

```bash
docker compose -f docker-compose.yml -f deploy/docker-compose.lan.yml logs -f app
docker compose -f docker-compose.yml -f deploy/docker-compose.lan.yml logs -f db
docker compose exec -T app python scripts/migrate.py --database learning_space --check
docker compose exec -T db psql -U postgres -d learning_space
```

日志位置：服务器部署**不写文件日志**，统一走容器 stdout/stderr（`docker compose logs`，
建议交给 journald 或 Docker 的 `log-opts` 限制大小）。桌面版才写 `data/logs/ls-server.log`。
备份日志在 `/var/backups/learning-space/backup.log`。

---

## 11. 验收清单

首次部署完成后逐条打勾：

1. `docker compose ps` 两个服务都是 `running` / `healthy`；
2. `curl -s http://127.0.0.1:8000/healthz` 返回 200，`db`、`t2s_db` 为 `up`，`initialized` 为 `true`；
3. `docker compose logs app | grep 局域网` 能看到“局域网 HTTP 模式，仅限可信网络”；
4. 从另一台同网段电脑访问 `http://<内网IP>:8000/` 能登录，刷新后会话保持；
5. 从另一台电脑 `nc -vz <内网IP> 5433` **不通**；
6. `sh deploy/backup.sh` 生成 `.dump`，`backup.log` 有记录；
7. 恢复演练：把最新 `.dump` 恢复到 `learning_space_test` 并数消息条数；
8. 停用再启用一个测试账号，行为符合第 6 节；
9. 升级演练：`migrate.py --check` 输出“无待执行迁移”；
10. 断电/重启后（可选 systemd 单元）服务自动恢复。

---

## 12. 已知限制与风险（未在本次改动中解决）

1. **默认数据库密码**：compose 里 `ls_app` / `t2s_reader` / `postgres` 仍是开发密码。第 4.3 节给了轮换步骤，
   但没有自动强制；`sql/roles.sql` 会在 `INIT_DB=1` 时重置角色密码，这是当前设计上的坑。
2. **没有自助注册、没有网页改密**：账号与改密只能由维护者用 `deploy/create_admin.py` 处理。
   如果需要“学生自己注册”，要在 `app/routers/auth.py` 增加路由并配套审核开关，本次未实现。
3. **HTTP 明文**：无 TLS 时 Cookie 与密码可被同网段嗅探；自签 HTTPS 需要管理员额外维护证书信任。
4. **单实例**：登录限流与数据统计在进程内；扩容到多副本前需要换成共享计数器。
5. **逻辑备份的 RPO**：每日一次 `pg_dump`，最坏丢一天数据；没有 WAL 归档 / PITR。
6. **备份文件本身没有加密**：`.dump` 含全部学习数据与密码哈希，放在 `/var/backups` 时注意目录权限（建议 `700`）。
7. **AI Key 密文依赖 `SESSION_SECRET` / `AI_SETTINGS_KEY`**：恢复备份但换了密钥，设置页需要重新保存 Key。
8. **容器内无持久化 `data/` 卷**：当前运行时不需要写 `data/`；如果以后新增“上传原文件留存”功能，要补卷。
9. **Docker 端口绕过 ufw**：必须用 9.1 的两种做法之一限制来源，否则 `ufw enable` 并不能保护 8000。

---

## 附：相关脚本与文件

| 文件 | 用途 |
| --- | --- |
| [`deploy/lan.env.example`](../deploy/lan.env.example) | 局域网 `.env` 模板（全占位符） |
| [`deploy/docker-compose.lan.yml`](../deploy/docker-compose.lan.yml) | LAN 覆盖：`APP_ENV=lan`、`SEED_DEMO=0`、`restart` |
| [`deploy/backup.sh`](../deploy/backup.sh) | 备份包装：调用 `scripts/backup.py`，失败回退容器 `pg_dump` |
| [`deploy/create_admin.py`](../deploy/create_admin.py) | 服务器建号 / 重置密码（管理员 / 学生） |
| [`deploy/learning-space.service`](../deploy/learning-space.service) | 可选 systemd 单元（开机 `compose up`） |
| [`scripts/init_db.py`](../scripts/init_db.py) | 建库 + schema + 迁移 + 视图 + 角色（容器入口调用） |
| [`scripts/migrate.py`](../scripts/migrate.py) | 只应用迁移，`--check` 只检查 |
| [`scripts/backup.py`](../scripts/backup.py) | `pg_dump` / `pg_restore`，默认保留 10 份、恢复默认只允许 `*_test` |
| [`scripts/seed_demo.py`](../scripts/seed_demo.py) | 演示数据；正式环境不要执行 |
| [`scripts/verify.py`](../scripts/verify.py) | 数据库验收脚本（需要测试库，服务器上不要跑） |
