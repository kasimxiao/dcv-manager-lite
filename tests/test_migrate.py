"""跨可用区迁移的单元测试，不访问 AWS。"""
import os
import sys

import pytest
from botocore.exceptions import ClientError

ROOT = os.path.dirname(os.path.dirname(__file__))
sys.path.insert(0, os.path.join(ROOT, "backend"))
os.environ.setdefault("AWS_REGION", "eu-central-1")
os.environ.setdefault("AWS_DEFAULT_REGION", "eu-central-1")


def cerr(code):
    return ClientError({"Error": {"Code": code, "Message": code}}, "op")


def test_plan_zones(monkeypatch):
    import migrate_service as m
    monkeypatch.setattr(m.network_service, "launch_subnets", lambda: {"a": "s-a", "b": "s-b", "c": "s-c"})
    monkeypatch.setattr(m.network_service, "offerings", lambda types: {("a", "g6f.xlarge"), ("b", "g6f.xlarge")})
    assert m.plan_zones({"az": "a"}, "auto", "g6f.xlarge") == ["b"]          # c 不提供该机型
    assert m.plan_zones({"az": "a"}, "b", "g6f.xlarge") == ["b"]
    with pytest.raises(m.MigrateError):
        m.plan_zones({"az": "a"}, "a", "g6f.xlarge")
    monkeypatch.setattr(m.network_service, "offerings", lambda types: {("a", "g6f.xlarge")})
    with pytest.raises(m.MigrateError):
        m.plan_zones({"az": "a"}, "auto", "g6f.xlarge")


def test_migrate_without_capacity_deletes_image_and_keeps_server(monkeypatch):
    import migrate_service as m
    import aws_service
    deleted = []

    class E:
        def describe_instances(self, InstanceIds):
            return {"Reservations": [{"Instances": [{"InstanceId": "i-1", "InstanceType": "g6f.xlarge", "State": {"Name": "stopped"}, "Tags": []}]}]}

        def terminate_instances(self, **k):
            raise AssertionError("不应删除原服务器")
    monkeypatch.setattr(m, "ec2", E())
    monkeypatch.setattr(m, "plan_zones", lambda *a: ["b"])
    monkeypatch.setattr(m, "create_backup_image", lambda d, n: "ami-x")
    monkeypatch.setattr(m, "_wait", lambda *a: True)
    monkeypatch.setattr(m, "launch_clone", lambda *a: (_ for _ in ()).throw(m.MigrateError("b 均暂无 g6f.xlarge 容量")))
    monkeypatch.setattr(aws_service, "delete_image", lambda ami, region=None: deleted.append(ami))
    with pytest.raises(m.MigrateError, match="容量"):
        m.migrate_one({"instance_id": "i-1", "az": "a"})
    assert deleted == ["ami-x"]


def test_launch_clone_copies_config_and_tries_next_zone(monkeypatch):
    import migrate_service as m
    import aws_service
    seen = []

    class E:
        def run_instances(self, **kw):
            seen.append(kw)
            if kw["NetworkInterfaces"][0]["SubnetId"] == "s-b":
                raise cerr("InsufficientInstanceCapacity")
            return {"Instances": [{"InstanceId": "i-new"}]}
    monkeypatch.setattr(m, "ec2", E())
    monkeypatch.setattr(m.network_service, "launch_subnets", lambda: {"b": "s-b", "c": "s-c"})
    monkeypatch.setattr(aws_service, "is_capacity_error", lambda e: "Insufficient" in str(e))
    d = {"InstanceId": "i-old", "InstanceType": "g6f.xlarge", "KeyName": "k", "IamInstanceProfile": {"Arn": "arn:p"},
         "SecurityGroups": [{"GroupId": "sg-1"}], "MetadataOptions": {"HttpTokens": "required"},
         "Tags": [{"Key": "Name", "Value": "王工"}, {"Key": "dcv", "Value": "true"}, {"Key": "dcv:project", "Value": "设计"},
                  {"Key": "aws:cloudformation:x", "Value": "y"}, {"Key": "dcv:pending-template", "Value": "1"},
                  {"Key": "dcv:hunt", "Value": "3"}]}
    nid, az = m.launch_clone(d, "ami-1", ["b", "c"], "g6f.xlarge")
    assert (nid, az) == ("i-new", "c") and len(seen) == 2
    kw = seen[-1]
    tags = {t["Key"]: t["Value"] for t in kw["TagSpecifications"][0]["Tags"]}
    assert tags == {"Name": "王工", "dcv": "true", "dcv:project": "设计", "dcv:migrated-from": "i-old"}
    assert kw["KeyName"] == "k" and kw["IamInstanceProfile"] == {"Arn": "arn:p"}
    assert kw["NetworkInterfaces"][0]["Groups"] == ["sg-1"] and kw["MetadataOptions"] == {"HttpTokens": "required"}


def test_remap_platform_moves_records(monkeypatch, tmp_path):
    import config, db, store
    path = str(tmp_path / "t.db")
    monkeypatch.setattr(config, "DB_PATH", path)
    monkeypatch.setattr(db, "DB_PATH", path)
    import migrate_service as m
    db.init_db(); store.init()
    tid = store.list_templates()[0]["id"]
    store.bind_template("i-old", tid, 1, "t")
    db.save_meta("i-old", owner="dcvuser", note="n")
    monkeypatch.setattr(m, "ec2", type("E", (), {"describe_addresses": lambda self, **k: {"Addresses": []}})())
    notes = m.remap_platform("i-old", "i-new", "t")
    b = store.all_bindings()
    assert "i-new" in b and "i-old" not in b
    assert db.get_meta("i-new")["owner"] == "dcvuser"
    assert notes == ["权限模板绑定"]
