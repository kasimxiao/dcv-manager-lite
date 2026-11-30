"""企业功能数据层：权限模板、实例绑定、批量任务、巡检结果、全局审计查询。

与 db.py 共用同一 SQLite 文件与连接工具。
"""
import json
import time

from db import _conn, _lock
from templates_builtin import BUILTIN_TEMPLATES


def init():
    with _conn() as con:
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS perm_templates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                key TEXT UNIQUE,              -- 内置模板的稳定键；自定义模板为空
                name TEXT NOT NULL,
                description TEXT,
                level TEXT,
                spec_json TEXT NOT NULL,
                builtin INTEGER NOT NULL DEFAULT 0,
                version INTEGER NOT NULL DEFAULT 1,
                updated_at REAL NOT NULL,
                updated_by TEXT
            );
            -- 实例当前绑定的模板与版本；spec 仍保存在 permissions 表（实际下发内容）
            CREATE TABLE IF NOT EXISTS instance_template (
                instance_id TEXT PRIMARY KEY,
                template_id INTEGER,          -- NULL 表示自定义（非模板）
                template_version INTEGER,
                applied_at REAL,
                applied_by TEXT
            );
            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                type TEXT NOT NULL,           -- power / apply_template / inspect / launch
                title TEXT NOT NULL,
                params_json TEXT,
                status TEXT NOT NULL,         -- running / success / partial / failed
                total INTEGER NOT NULL,
                done INTEGER NOT NULL DEFAULT 0,
                failed INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                finished_at REAL,
                operator TEXT
            );
            CREATE TABLE IF NOT EXISTS job_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id INTEGER NOT NULL,
                instance_id TEXT NOT NULL,
                name TEXT,
                status TEXT NOT NULL,         -- pending / running / success / failed / skipped
                message TEXT,
                started_at REAL,
                finished_at REAL
            );
            CREATE INDEX IF NOT EXISTS idx_job_items ON job_items(job_id);
            CREATE TABLE IF NOT EXISTS inspections (
                instance_id TEXT PRIMARY KEY,
                checked_at REAL NOT NULL,
                data_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit(ts);
            -- 项目负责人可管理的项目（项目 = 服务器标签 dcv:project 的值）
            CREATE TABLE IF NOT EXISTS lead_projects (
                username TEXT NOT NULL,
                project TEXT NOT NULL,
                assigned_at REAL NOT NULL,
                assigned_by TEXT,
                PRIMARY KEY (username, project)
            );
            """
        )
    seed_builtin_templates()


# ---------------- 项目负责人 ----------------

def lead_projects(username):
    with _conn() as con:
        return [r[0] for r in con.execute("SELECT project FROM lead_projects WHERE username=? ORDER BY project", (username,)).fetchall()]


def all_lead_projects():
    """{用户名: [项目]}"""
    out = {}
    with _conn() as con:
        for u, p in con.execute("SELECT username, project FROM lead_projects ORDER BY username, project").fetchall():
            out.setdefault(u, []).append(p)
    return out


def set_lead_projects(username, projects, operator):
    projects = sorted({p.strip()[:255] for p in projects if p and p.strip()})
    now = time.time()
    with _lock, _conn() as con:
        con.execute("DELETE FROM lead_projects WHERE username=?", (username,))
        con.executemany("INSERT INTO lead_projects(username,project,assigned_at,assigned_by) VALUES(?,?,?,?)",
                        [(username, p, now, operator) for p in projects])
    return projects


def delete_lead(username):
    with _lock, _conn() as con:
        con.execute("DELETE FROM lead_projects WHERE username=?", (username,))


# ---------------- 权限模板 ----------------

def _tpl_row(r):
    d = dict(r)
    d["spec"] = json.loads(d.pop("spec_json"))
    d["builtin"] = bool(d["builtin"])
    return d


def seed_builtin_templates():
    """首次启动写入内置模板；已存在则不覆盖（管理员可能已调整）。"""
    with _lock, _conn() as con:
        for t in BUILTIN_TEMPLATES:
            exists = con.execute("SELECT 1 FROM perm_templates WHERE key=?", (t["key"],)).fetchone()
            if exists:
                continue
            con.execute(
                "INSERT INTO perm_templates(key,name,description,level,spec_json,builtin,version,updated_at,updated_by)"
                " VALUES(?,?,?,?,?,1,1,?,?)",
                (t["key"], t["name"], t["description"], t["level"], json.dumps(t["spec"]), time.time(), "system"),
            )


def list_templates():
    with _conn() as con:
        rows = con.execute("SELECT * FROM perm_templates ORDER BY builtin DESC, id").fetchall()
        tpls = [_tpl_row(r) for r in rows]
        counts = dict(con.execute(
            "SELECT template_id, count(*) FROM instance_template WHERE template_id IS NOT NULL GROUP BY template_id"
        ).fetchall())
    for t in tpls:
        t["instance_count"] = counts.get(t["id"], 0)
    return tpls


def get_template(tid):
    with _conn() as con:
        r = con.execute("SELECT * FROM perm_templates WHERE id=?", (tid,)).fetchone()
        return _tpl_row(r) if r else None


def create_template(name, description, level, spec, operator):
    with _lock, _conn() as con:
        cur = con.execute(
            "INSERT INTO perm_templates(name,description,level,spec_json,builtin,version,updated_at,updated_by)"
            " VALUES(?,?,?,?,0,1,?,?)",
            (name, description, level, json.dumps(spec), time.time(), operator),
        )
        return cur.lastrowid


def update_template(tid, name, description, level, spec, operator):
    """修改模板会使版本号 +1，已应用旧版本的服务器将显示"模板已更新，待重新应用"。"""
    with _lock, _conn() as con:
        con.execute(
            "UPDATE perm_templates SET name=?,description=?,level=?,spec_json=?,version=version+1,updated_at=?,updated_by=?"
            " WHERE id=?",
            (name, description, level, json.dumps(spec), time.time(), operator, tid),
        )


def delete_template(tid):
    with _lock, _conn() as con:
        con.execute("DELETE FROM perm_templates WHERE id=? AND builtin=0", (tid,))
        con.execute("UPDATE instance_template SET template_id=NULL, template_version=NULL WHERE template_id=?", (tid,))


def bind_template(instance_id, template_id, version, operator):
    with _lock, _conn() as con:
        con.execute(
            "INSERT INTO instance_template(instance_id,template_id,template_version,applied_at,applied_by) VALUES(?,?,?,?,?)"
            " ON CONFLICT(instance_id) DO UPDATE SET template_id=excluded.template_id,"
            " template_version=excluded.template_version, applied_at=excluded.applied_at, applied_by=excluded.applied_by",
            (instance_id, template_id, version, time.time(), operator),
        )


def all_bindings():
    """返回 {instance_id: {template_id, template_name, template_version, current_version, applied_at, applied_by}}"""
    with _conn() as con:
        rows = con.execute(
            "SELECT b.*, t.name AS template_name, t.version AS current_version, t.level AS template_level,"
            " t.spec_json AS template_spec_json"
            " FROM instance_template b LEFT JOIN perm_templates t ON t.id=b.template_id"
        ).fetchall()
        out = {}
        for r in rows:
            d = dict(r)
            sj = d.pop("template_spec_json")
            d["template_spec"] = json.loads(sj) if sj else None
            out[r["instance_id"]] = d
        return out


# ---------------- 批量任务 ----------------

def create_job(jtype, title, params, items, operator):
    """items: [(instance_id, name)]"""
    now = time.time()
    with _lock, _conn() as con:
        cur = con.execute(
            "INSERT INTO jobs(type,title,params_json,status,total,created_at,operator) VALUES(?,?,?,?,?,?,?)",
            (jtype, title, json.dumps(params, ensure_ascii=False), "running", len(items), now, operator),
        )
        jid = cur.lastrowid
        con.executemany(
            "INSERT INTO job_items(job_id,instance_id,name,status) VALUES(?,?,?,'pending')",
            [(jid, iid, name) for iid, name in items],
        )
        return jid


def update_item(job_id, instance_id, status, message=""):
    now = time.time()
    with _lock, _conn() as con:
        if status == "running":
            con.execute("UPDATE job_items SET status=?, started_at=? WHERE job_id=? AND instance_id=?",
                        (status, now, job_id, instance_id))
            return
        con.execute("UPDATE job_items SET status=?, message=?, finished_at=? WHERE job_id=? AND instance_id=?",
                    (status, message[:1000], now, job_id, instance_id))


def finish_job(job_id):
    with _lock, _conn() as con:
        stats = dict(con.execute(
            "SELECT status, count(*) FROM job_items WHERE job_id=? GROUP BY status", (job_id,)
        ).fetchall())
        ok = stats.get("success", 0)
        skipped = stats.get("skipped", 0)
        failed = stats.get("failed", 0)
        total = sum(stats.values())
        if failed == 0:
            status = "success"
        elif ok == 0 and skipped == 0:
            status = "failed"
        else:
            status = "partial"
        con.execute("UPDATE jobs SET status=?, done=?, failed=?, finished_at=? WHERE id=?",
                    (status, ok + skipped + failed, failed, time.time(), job_id))
        return status, total, failed


def refresh_progress(job_id):
    with _lock, _conn() as con:
        r = con.execute(
            "SELECT sum(status IN ('success','failed','skipped')), sum(status='failed') FROM job_items WHERE job_id=?",
            (job_id,),
        ).fetchone()
        con.execute("UPDATE jobs SET done=?, failed=? WHERE id=?", (r[0] or 0, r[1] or 0, job_id))


def list_jobs(limit=50):
    with _conn() as con:
        rows = con.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["params"] = json.loads(d.pop("params_json") or "{}")
            out.append(d)
        return out


def get_job(job_id):
    with _conn() as con:
        r = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not r:
            return None
        d = dict(r)
        d["params"] = json.loads(d.pop("params_json") or "{}")
        d["items"] = [dict(x) for x in con.execute(
            "SELECT * FROM job_items WHERE job_id=? ORDER BY status='failed' DESC, name", (job_id,)
        ).fetchall()]
        return d


def job_instance_ids(job_ids):
    """{任务号: {实例 ID}}"""
    if not job_ids:
        return {}
    q = ",".join("?" * len(job_ids))
    out = {j: set() for j in job_ids}
    with _conn() as con:
        for jid, iid in con.execute(f"SELECT job_id, instance_id FROM job_items WHERE job_id IN ({q})", list(job_ids)).fetchall():
            out[jid].add(iid)
    return out


def running_jobs_for(instance_ids):
    """返回正在被未完成任务占用的实例集合（防止同一台机器并发执行两个任务）。"""
    if not instance_ids:
        return set()
    q = ",".join("?" * len(instance_ids))
    with _conn() as con:
        rows = con.execute(
            f"SELECT DISTINCT instance_id FROM job_items WHERE status IN ('pending','running') AND instance_id IN ({q})",
            list(instance_ids),
        ).fetchall()
        return {r[0] for r in rows}


def mark_stale_jobs():
    """服务重启时，把上次未完成的任务标记为失败（执行线程已不存在）。"""
    with _lock, _conn() as con:
        con.execute("UPDATE job_items SET status='failed', message='平台重启，任务中断' WHERE status IN ('pending','running')")
        con.execute("UPDATE jobs SET status='failed', finished_at=? WHERE status='running'", (time.time(),))


# ---------------- 巡检 ----------------

def all_specs():
    """{instance_id: (spec 或 None, owner 或 None)}：平台记录的期望配置。"""
    out = {}
    with _conn() as con:
        for r in con.execute("SELECT instance_id, spec_json FROM permissions").fetchall():
            out[r["instance_id"]] = [json.loads(r["spec_json"]), None]
        for r in con.execute("SELECT instance_id, owner FROM instance_meta").fetchall():
            out.setdefault(r["instance_id"], [None, None])[1] = r["owner"]
    return {k: tuple(v) for k, v in out.items()}


def unbind_template(instance_id, operator):
    """单台自定义权限后解除模板绑定（配置已不再等于模板）。"""
    bind_template(instance_id, None, None, operator)

def save_inspection(instance_id, data):
    with _lock, _conn() as con:
        con.execute(
            "INSERT INTO inspections(instance_id,checked_at,data_json) VALUES(?,?,?)"
            " ON CONFLICT(instance_id) DO UPDATE SET checked_at=excluded.checked_at, data_json=excluded.data_json",
            (instance_id, time.time(), json.dumps(data, ensure_ascii=False)),
        )


def all_inspections():
    with _conn() as con:
        rows = con.execute("SELECT * FROM inspections").fetchall()
        return {r["instance_id"]: dict(json.loads(r["data_json"]), checked_at=r["checked_at"]) for r in rows}


# ---------------- 全局审计 ----------------

def query_audit(q="", action="", operator="", since=0, limit=200, offset=0, scope=None):
    """scope=None 不限范围；否则 {"instance_ids": [...], "operator": 用户名}：只返回这些服务器的记录或该用户本人的操作。"""
    where, args = ["ts>=?"], [since]
    if scope is not None:
        ids = list(scope.get("instance_ids") or [])
        cond = ["operator=?"]
        args.append(scope.get("operator") or "")
        if ids:
            cond.append(f"instance_id IN ({','.join('?' * len(ids))})")
            args += ids
        where.append("(" + " OR ".join(cond) + ")")
    base_where, base_args = " AND ".join(where), list(args)
    if action:
        where.append("action=?"); args.append(action)
    if operator:
        where.append("operator=?"); args.append(operator)
    if q:
        where.append("(instance_id LIKE ? OR detail LIKE ?)"); args += [f"%{q}%", f"%{q}%"]
    w = " AND ".join(where)
    with _conn() as con:
        total = con.execute(f"SELECT count(*) FROM audit WHERE {w}", args).fetchone()[0]
        rows = con.execute(f"SELECT * FROM audit WHERE {w} ORDER BY ts DESC LIMIT ? OFFSET ?",
                           args + [limit, offset]).fetchall()
        operators = [r[0] for r in con.execute(f"SELECT DISTINCT operator FROM audit WHERE {base_where} ORDER BY operator",
                                               base_args).fetchall()]
        return {"total": total, "items": [dict(r) for r in rows], "operators": operators}
