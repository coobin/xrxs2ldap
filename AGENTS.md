# AGENTS.md — xrxs2ldap

把 HR 系统（薪人薪事，或本地 JSON 样例）的组织架构与员工同步到 OpenLDAP，供 Authelia/OIDC 输出 `groups` claim。是 `group-nextcloud-sync` 等下游服务的上游数据源。

## 结构

- `src/xrxs2ldap/cli.py`：入口（`--dry-run` 预览、`--once` 单次运行，否则按 `SYNC_INTERVAL_SECONDS` 常驻）
- `src/xrxs2ldap/adapters/`：HR 数据源适配器（`xinrenxinshi`、`json_file`）
- `src/xrxs2ldap/ldap_sync.py`：LDAP 比对与写入；`models.py`、`config.py`
- `samples/hr_data.json`：本地开发样例数据
- `deploy/run_sync.sh`、`run_sync_dry.sh`、`crontab.example`：服务器上以 cron + `docker compose run` 执行

## 常用命令

```bash
python3 -m venv .venv && .venv/bin/pip install -e .
cp .env.example .env
HR_SOURCE=json_file .venv/bin/xrxs2ldap --dry-run --once
.venv/bin/xrxs2ldap --dry-run --once
./deploy/run_sync_dry.sh
```

## 同步规则（改动前务必理解）

- DN 稳定：用户 `uid=<username>,ou=people,<base_dn>`；部门组 `posixGroup` 按 HR 父子关系嵌套在 `ou=groups` 下，成员用 `memberUid`。
- 同一父部门下重名部门追加部门 ID 前缀片段（如 `交付组-37092ea7`）；部门组持久化稳定的部门标识。
- 用户名冲突时在职员工优先占用基础 uid，离职员工加后缀；员工离职改名不得被误判为删除。
- **永远不写入或覆盖用户密码。**
- 删除/归档类操作受 `ARCHIVE_MISSING_USERS` 控制，修改相关逻辑必须先用 `--dry-run` 核对变更清单。

## 校验

当前无自动化测试。改动同步逻辑后：用 `HR_SOURCE=json_file` 跑 `--dry-run --once` 检查输出，再对测试 LDAP 或生产 dry-run 验证；新增逻辑优先补 `pytest` 单元测试（新建 `tests/`）。

## 安全

- `.env`（LDAP 管理员密码、薪人薪事凭据）不得提交；`samples/` 只能放虚构数据。
- 日志中不要输出员工手机号等敏感字段全文。
