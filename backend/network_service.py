"""网络：每个可用区用于创建服务器的子网，以及各可用区是否提供某机型。

（本版本不做容量检测：创建时按设置顺序尝试可用区，缺货由「持续创建」循环重试。）
"""
import time

import aws_service
import config

ec2 = aws_service.ec2
_subnet_cache = {}                  # {区域: {"ts", "map"}}
_offer_cache = {}                   # {区域: {"ts", "set"}}


def offerings(types, region=None):
    """{(可用区, 机型)}：该区域哪些可用区提供这些机型（缓存 1 小时）。"""
    region = region or aws_service.current_region()
    c = _offer_cache.get(region)
    if c and time.time() - c["ts"] < 3600 and c["types"] == tuple(types):
        return c["set"]
    with aws_service.use_region(region):
        r = ec2.describe_instance_type_offerings(LocationType="availability-zone",
                                                  Filters=[{"Name": "instance-type", "Values": list(types)}])
    out = {(o["Location"], o["InstanceType"]) for o in r["InstanceTypeOfferings"]}
    _offer_cache[region] = {"ts": time.time(), "set": out, "types": tuple(types)}
    return out


def zones(region=None, instance_type=None):
    """可用于创建服务器的可用区：[{az, subnet, offered}]；offered 表示该可用区是否提供 instance_type。"""
    region = region or config.HOME_REGION
    subs = launch_subnets(region)
    types = list(config.ALLOWED_INSTANCE_TYPES)
    off = offerings(types, region)
    return [{"az": az, "subnet": sub,
             "offered": {t: (az, t) in off for t in types} if not instance_type else (az, instance_type) in off}
            for az, sub in sorted(subs.items())]


def invalidate(region=None):
    if region:
        _subnet_cache.pop(region, None)
    else:
        _subnet_cache.clear()


def launch_subnets(region=None):
    """每个可用区可用于创建服务器的子网（{可用区: 子网}）。

    在「系统设置」中为该区域选定了子网时只用这些子网（按设置顺序，每个可用区取第一个）；
    否则自动发现：与默认子网同 VPC、路由到互联网网关的公有子网。
    """
    region = region or aws_service.current_region()
    c = _subnet_cache.get(region)
    if c and time.time() - c["ts"] < 300:
        return c["map"]
    with aws_service.use_region(region):
        out = _discover_subnets(config.region_cfg(region), explicit=bool((config.REGION_SETTINGS.get(region) or {}).get("subnet_ids")))
    _subnet_cache[region] = {"ts": time.time(), "map": out}
    return out


def _discover_subnets(rcfg, explicit):
    chosen = list(rcfg["subnet_ids"])
    if not chosen:
        return {}
    if explicit:
        got = {x["SubnetId"]: x for x in ec2.describe_subnets(SubnetIds=chosen)["Subnets"]}
        out = {}
        for sid in chosen:
            if sid in got and got[sid]["AvailabilityZone"] not in out:
                out[got[sid]["AvailabilityZone"]] = sid
        return out
    base_id = chosen[0]
    base = ec2.describe_subnets(SubnetIds=[base_id])["Subnets"][0]
    vpc = base["VpcId"]
    subs = ec2.describe_subnets(Filters=[{"Name": "vpc-id", "Values": [vpc]}])["Subnets"]
    rts = ec2.describe_route_tables(Filters=[{"Name": "vpc-id", "Values": [vpc]}])["RouteTables"]
    main_igw = False
    public = set()
    for rt in rts:
        has_igw = any(r.get("GatewayId", "").startswith("igw-") and r.get("DestinationCidrBlock") == "0.0.0.0/0" for r in rt["Routes"])
        for a in rt.get("Associations", []):
            if a.get("Main"):
                main_igw = has_igw
            elif a.get("SubnetId") and has_igw:
                public.add(a["SubnetId"])
    explicit_assoc = {a.get("SubnetId") for rt in rts for a in rt.get("Associations", []) if a.get("SubnetId")}
    out = {}
    for x in sorted(subs, key=lambda x: (x["SubnetId"] != base_id, -x["AvailableIpAddressCount"])):
        is_pub = x["SubnetId"] in public or (x["SubnetId"] not in explicit_assoc and main_igw)
        if is_pub and x["AvailabilityZone"] not in out:
            out[x["AvailabilityZone"]] = x["SubnetId"]
    return out
