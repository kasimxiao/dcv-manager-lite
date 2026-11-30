"""项目负责人：只能看到和操作自己项目的服务器；创建/改项目只能用自己的项目；只能给桌面用户分配本项目服务器。"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))
os.environ.setdefault("AWS_REGION", "eu-central-1")
os.environ.setdefault("AWS_DEFAULT_REGION", "eu-central-1")

INSTS = [
    {"instance_id": "i-a1", "name": "a1", "state": "stopped", "project": "A", "portal_user": "", "instance_type": "g6f.xlarge", "region": "eu-central-1"},
    {"instance_id": "i-a2", "name": "a2", "state": "running", "project": "A", "portal_user": "alice", "instance_type": "g6f.xlarge", "region": "eu-central-1"},
    {"instance_id": "i-b1", "name": "b1", "state": "stopped", "project": "B", "portal_user": "alice", "instance_type": "g6f.xlarge", "region": "eu-central-1"},
    {"instance_id": "i-n1", "name": "n1", "state": "stopped", "project": "", "portal_user": "", "instance_type": "g6f.xlarge", "region": "eu-central-1"},
]


@pytest.fixture()
def client(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    import config, db, store
    path = str(tmp_path / "t.db")
    monkeypatch.setattr(config, "DB_PATH", path)
    monkeypatch.setattr(db, "DB_PATH", path)
    db.init_db(); store.init()
    import app as appmod
    insts = [dict(i) for i in INSTS]
    st = {"user": {"username": "lee", "role": "lead"}, "power": [], "tags": [], "audit": [], "jobs": []}
    store.set_lead_projects("lee", ["A"], "root")
    monkeypatch.setattr(appmod.aws_service, "list_instances", lambda use_cache=True: [dict(i) for i in insts])

    def set_tags(ids, vals):
        st["tags"].append((sorted(ids), vals))
        for i in insts:
            if i["instance_id"] in ids:
                i.update({k: v for k, v in vals.items()})
    monkeypatch.setattr(appmod.aws_service, "set_mgmt_tags", set_tags)
    monkeypatch.setattr(appmod.jobs, "start_power", lambda ids, action, op: st["power"].append((ids, action)) or 1)
    monkeypatch.setattr(appmod, "_audit", lambda *a, **k: st["audit"].append(a))
    monkeypatch.setattr(appmod, "_enriched", lambda xs: [{**x, "inspection": None, "health": "ok", "compliance": "unknown",
                                                          "template": None, "idle": False, "department": ""} for x in xs])

    class FakeCog:
        def list_users(self):
            return [{"username": "alice", "role": "desktop", "enabled": True, "status": "CONFIRMED", "email": "a@x"},
                    {"username": "lee", "role": "lead", "enabled": True, "status": "CONFIRMED", "email": ""},
                    {"username": "root", "role": "admin", "enabled": True, "status": "CONFIRMED", "email": ""}]
    monkeypatch.setattr(appmod, "_cog", lambda: FakeCog())
    appmod.app.dependency_overrides[appmod._auth] = lambda: st["user"]
    try:
        yield TestClient(appmod.app), st, appmod
    finally:
        appmod.app.dependency_overrides.clear()


def test_lead_sees_only_own_project(client):
    c, _, _ = client
    d = c.get("/api/instances").json()
    assert {i["instance_id"] for i in d["instances"]} == {"i-a1", "i-a2"}
    assert d["summary"]["my_projects"] == ["A"]


def test_lead_power_scoped(client):
    c, st, _ = client
    assert c.post("/api/jobs/power", json={"instance_ids": ["i-a1"], "action": "start"}).status_code == 200
    assert c.post("/api/jobs/power", json={"instance_ids": ["i-a1", "i-b1"], "action": "start"}).status_code == 403
    assert c.post("/api/instances/i-n1/power", json={"action": "start"}).status_code == 403
    assert st["power"] == [(["i-a1"], "start")]


def test_lead_cannot_move_server_out_of_own_projects(client):
    c, st, _ = client
    assert c.post("/api/instances/tags", json={"instance_ids": ["i-a1"], "project": "B"}).status_code == 403
    assert c.post("/api/instances/tags", json={"instance_ids": ["i-a1"], "project": ""}).status_code == 403
    assert c.post("/api/instances/tags", json={"instance_ids": ["i-a1"], "department": "研发"}).status_code == 200


def test_lead_admin_only_routes_forbidden(client):
    c, _, _ = client
    assert c.post("/api/jobs/terminate", json={"instance_ids": ["i-a1"]}).status_code == 403
    assert c.post("/api/jobs/migrate", json={"instance_ids": ["i-a1"]}).status_code == 403
    assert c.put("/api/users/lee/projects", json={"projects": ["B"]}).status_code == 403
    assert c.post("/api/users", json={"username": "x", "password": "p"}).status_code == 403
    assert c.get("/api/setup/status").status_code == 403


def test_lead_launch_requires_own_project(client):
    c, _, _ = client
    body = {"instance_type": "g6f.xlarge", "name": "n", "count": 1}
    assert c.post("/api/images/ami-1/launch", json={**body, "project": "B"}).status_code == 403
    assert c.post("/api/images/ami-1/launch", json=body).status_code == 403
    assert c.post("/api/images/ami-1/hunt", json={"instance_type": "g6f.xlarge", "name": "n", "target": 2}).status_code == 403


def test_only_supported_types(client):
    c, st, _ = client
    st["user"] = {"username": "root", "role": "admin"}
    r = c.post("/api/images/ami-1/launch", json={"instance_type": "g5.xlarge", "name": "n", "count": 1})
    assert r.status_code == 400 and "g6f.xlarge" in r.json()["detail"]


def test_lead_sees_only_desktop_users_and_assigns_within_project(client):
    c, st, _ = client
    users = c.get("/api/users").json()["users"]
    assert [u["username"] for u in users] == ["alice"] and "email" not in users[0]
    # 只看到本项目内的分配情况（i-b1 属于 B 项目，不显示）
    assert [i["instance_id"] for i in users[0]["instances"]] == ["i-a2"]
    # 分配 i-a1，收回 i-a2；B 项目的 i-b1 保持不变
    r = c.put("/api/users/alice/instances", json={"instance_ids": ["i-a1"]})
    assert r.status_code == 200 and r.json() == {"ok": True, "added": 1, "removed": 1}
    assert (["i-b1"], {"portal_user": ""}) not in st["tags"]
    # 不能分配其他项目的服务器、不能给非桌面用户分配
    assert c.put("/api/users/alice/instances", json={"instance_ids": ["i-b1"]}).status_code == 403
    assert c.put("/api/users/root/instances", json={"instance_ids": ["i-a1"]}).status_code == 400


def test_admin_sets_lead_projects(client):
    c, st, appmod = client
    st["user"] = {"username": "root", "role": "admin"}
    assert c.put("/api/users/lee/projects", json={"projects": ["B", " A ", "B"]}).json()["projects"] == ["A", "B"]
    assert c.put("/api/users/alice/projects", json={"projects": ["A"]}).status_code == 400
    lee = next(u for u in c.get("/api/users").json()["users"] if u["username"] == "lee")
    assert lee["projects"] == ["A", "B"]
    assert len(c.get("/api/instances").json()["instances"]) == 4


def test_lead_jobs_and_audit_scoped(client):
    c, st, appmod = client
    import store, db
    j1 = store.create_job("power", "a", {}, [("i-a1", "a1")], "root")
    j2 = store.create_job("power", "ab", {}, [("i-a1", "a1"), ("i-b1", "b1")], "root")
    assert [j["id"] for j in c.get("/api/jobs").json()["jobs"]] == [j1]
    assert c.get(f"/api/jobs/{j2}").status_code == 404
    db.add_audit("i-a1", "start", "root", "x")
    db.add_audit("i-b1", "start", "root", "y")
    db.add_audit("-", "login", "lee", "登录")
    db.add_audit("-", "user", "root", "z")
    items = c.get("/api/audit").json()["items"]
    assert sorted((i["instance_id"], i["operator"]) for i in items) == [("-", "lee"), ("i-a1", "root")]
