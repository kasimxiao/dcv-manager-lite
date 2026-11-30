"""从快照创建：可用区回退、批量放置；开机不换机型；AMI 命名与系统盘大小。"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))
os.environ.setdefault("AWS_REGION", "eu-central-1")
os.environ.setdefault("AWS_DEFAULT_REGION", "eu-central-1")


# ---------------- 创建时可用区回退 ----------------

class CapErr(Exception):
    response = {"Error": {"Code": "InsufficientInstanceCapacity"}}


class OtherErr(Exception):
    response = {"Error": {"Code": "InvalidParameterValue"}}


def fake_ec2(monkeypatch, full_subnets, other_error=False):
    import aws_service
    calls = []

    class E:
        def describe_images(self, **kw):
            return {"Images": [{"RootDeviceName": "/dev/sda1",
                                "BlockDeviceMappings": [{"DeviceName": "/dev/sda1", "Ebs": {"VolumeSize": 100}}]}]}

        def run_instances(self, **kw):
            sub = kw["NetworkInterfaces"][0]["SubnetId"]
            calls.append(sub)
            if other_error:
                raise OtherErr("bad")
            if sub in full_subnets:
                raise CapErr("no capacity")
            return {"Instances": [{"InstanceId": f"i-{len(calls)}", "Placement": {"AvailabilityZone": {"sa": "az-a", "sb": "az-b"}[sub]}}]}
    monkeypatch.setattr(aws_service, "ec2", E())
    monkeypatch.setattr(aws_service, "invalidate_cache", lambda: None)
    return aws_service, calls


@pytest.fixture(autouse=True)
def _region_cfg(monkeypatch):
    import config
    monkeypatch.setattr(config, "region_cfg", lambda r: {"vpc_id": "v", "subnet_ids": ["sa"], "security_group_id": "sg", "key_name": "k"})
    import aws_service
    monkeypatch.setattr(aws_service, "image_region", lambda i: "eu-central-1")


def test_launch_falls_back_to_next_zone(monkeypatch):
    a, calls = fake_ec2(monkeypatch, {"sa"})
    ids, placed, errs = a.launch_from_image("ami-1", "g6f.xlarge", "n", count=2, subnets=[["sa", "sb"], ["sa", "sb"]])
    assert placed == ["az-b", "az-b"] and len(ids) == 2 and errs == []
    assert calls == ["sa", "sb", "sa", "sb"]


def test_launch_spread_plan(monkeypatch):
    a, _ = fake_ec2(monkeypatch, set())
    _, placed, _ = a.launch_from_image("ami-1", "g6f.xlarge", "n", count=3, subnets=[["sa", "sb"], ["sb", "sa"], ["sa", "sb"]])
    assert placed == ["az-a", "az-b", "az-a"]


def test_launch_all_zones_full_raises(monkeypatch):
    a, _ = fake_ec2(monkeypatch, {"sa", "sb"})
    with pytest.raises(CapErr):
        a.launch_from_image("ami-1", "g6f.xlarge", "n", count=1, subnets=[["sa", "sb"]])


def test_launch_non_capacity_error_does_not_try_other_zones(monkeypatch):
    a, calls = fake_ec2(monkeypatch, set(), other_error=True)
    with pytest.raises(OtherErr):
        a.launch_from_image("ami-1", "g6f.xlarge", "n", count=3, subnets=[["sa", "sb"]] * 3)
    assert calls == ["sa"]


# ---------------- 开机：机型永不自动更改 ----------------

def run_power(monkeypatch, capacity_ok):
    import jobs, aws_service, db
    state = {"changes": []}

    def power(iid, action):
        if not capacity_ok:
            raise CapErr("no")
    monkeypatch.setattr(aws_service, "power_action", power)
    monkeypatch.setattr(aws_service, "change_instance_type", lambda *a, **k: state["changes"].append(a))
    monkeypatch.setattr(db, "add_audit", lambda *a, **k: None)
    captured = {}

    def fake_start(jtype, title, params, ids, op, worker):
        inst = {"instance_id": "i-1", "name": "n", "state": "stopped", "instance_type": "g6f.xlarge", "az": "az-a"}
        monkeypatch.setattr(jobs, "_pool", lambda jid, insts, fn, w: captured.update(r=fn(insts[0])))
        worker(1, [inst])
        return 1
    monkeypatch.setattr(jobs, "_start", fake_start)
    jobs.start_power(["i-1"], "start", "t")
    return captured["r"], state


def test_power_start_ok(monkeypatch):
    (st, _), s = run_power(monkeypatch, True)
    assert st == "success" and s["changes"] == []


def test_power_capacity_error_never_changes_type(monkeypatch):
    (st, msg), s = run_power(monkeypatch, False)
    assert st == "failed" and "容量不足" in msg and s["changes"] == []


def test_only_two_types_allowed():
    import config
    assert config.ALLOWED_INSTANCE_TYPES == ["g6f.xlarge", "g6f.2xlarge"]


def test_ami_name_is_aws_compliant():
    import re, aws_service
    n = aws_service.ami_safe_name("全功能测试快照 v2 (设计)", "i-09184731af230a0a7")
    assert re.fullmatch(r"[A-Za-z0-9()./_-]{3,128}", n), n
    assert aws_service.ami_safe_name("中文", "i-abc12345678").startswith("dcv-snapshot-")


def test_launch_volume_not_smaller_than_image_snapshot(monkeypatch):
    """镜像系统盘 100GB 时，不能按设置的 60GB 创建，否则 AWS 报 InvalidBlockDeviceMapping。"""
    a, _ = fake_ec2(monkeypatch, set())
    seen = {}

    orig = a.ec2.run_instances

    def spy(**kw):
        seen.update(kw)
        return orig(**kw)

    monkeypatch.setattr(a.ec2, "run_instances", spy)
    monkeypatch.setattr(a, "LAUNCH_VOLUME_GB", 60)
    a.launch_from_image("ami-1", "g6f.xlarge", "n")
    bdm = seen["BlockDeviceMappings"][0]
    assert bdm["DeviceName"] == "/dev/sda1" and bdm["Ebs"]["VolumeSize"] == 100
