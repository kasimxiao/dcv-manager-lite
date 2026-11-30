"""从 platform.yaml 导出平台角色的最小权限策略，生成 deploy/platform-role-policy.json，
并同步到 platform-existing.yaml（部署到已有服务器时附加到其实例角色的内联策略）。

用于不使用本仓库 CloudFormation、手工创建平台角色的场景：把文件中的占位符替换为实际值后，
作为内联策略附加到平台服务器的实例角色上。
  ${AWS::AccountId}   AWS 账号 ID
  ${ArtifactBucket}   部署存储桶名称（仅用 deploy.sh 部署时需要）
  ${UserPool.Arn}     平台 Cognito 用户池 ARN
另需附加托管策略 arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore（平台服务器自身接受 SSM 管理）。

用法：python deploy/render_policy.py            # 生成 / 更新 JSON
      python deploy/render_policy.py --check    # 检查 JSON 是否与模板一致（CI / 单元测试用）
"""
import json
import os
import sys

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATE = os.path.join(HERE, "platform.yaml")
EXISTING = os.path.join(HERE, "platform-existing.yaml")
OUT = os.path.join(HERE, "platform-role-policy.json")
BEGIN, END = "# >>> POLICY-STATEMENTS", "# <<< POLICY-STATEMENTS"


def statements_text():
    """platform.yaml 中平台角色策略 Statement 列表的原文（含注释与 !Sub 标签），缩进与 platform-existing.yaml 对齐。"""
    lines = open(TEMPLATE, encoding="utf-8").read().split("\n")
    i = next(n for n, l in enumerate(lines) if l.strip() == "- PolicyName: dcv-lite-platform")
    i = next(n for n in range(i, len(lines)) if lines[n].strip() == "Statement:") + 1
    out = []
    while i < len(lines) and (lines[i].startswith(" " * 14) or not lines[i].strip()):
        out.append(lines[i][4:] if lines[i].strip() else "")
        i += 1
    while out and not out[-1]:
        out.pop()
    return out


def sync_existing(check=False):
    """把同一份 Statement 写入 platform-existing.yaml 的标记区间；check=True 时只比较。返回是否一致。"""
    text = open(EXISTING, encoding="utf-8").read()
    lines = text.split("\n")
    b = next(n for n, l in enumerate(lines) if l.strip().startswith(BEGIN))
    e = next(n for n, l in enumerate(lines) if l.strip().startswith(END))
    new = lines[:b + 1] + statements_text() + lines[e:]
    same = new == lines
    if not check and not same:
        with open(EXISTING, "w", encoding="utf-8") as f:
            f.write("\n".join(new))
    return same


class _Loader(yaml.SafeLoader):
    pass


def _tag(name):
    def ctor(loader, node):
        if isinstance(node, yaml.ScalarNode):
            v = loader.construct_scalar(node)
        elif isinstance(node, yaml.SequenceNode):
            v = loader.construct_sequence(node, deep=True)
        else:
            v = loader.construct_mapping(node, deep=True)
        if name == "Sub":
            return v if isinstance(v, str) else v[0]
        if name == "GetAtt":
            return "${" + (v if isinstance(v, str) else ".".join(v)) + "}"
        if name == "Ref":
            return "${" + v + "}"
        return {f"Fn::{name}": v}
    return ctor


for t in ("Sub", "GetAtt", "Ref", "If", "Join", "Select", "Cidr", "GetAZs", "Equals", "Base64"):
    _Loader.add_constructor(f"!{t}", _tag(t))


def render():
    with open(TEMPLATE, encoding="utf-8") as f:
        tpl = yaml.load(f, Loader=_Loader)
    pol = next(p for p in tpl["Resources"]["PlatformRole"]["Properties"]["Policies"] if p["PolicyName"] == "dcv-lite-platform")
    return pol["PolicyDocument"]


def dump(doc):
    return json.dumps(doc, ensure_ascii=False, indent=2) + "\n"


if __name__ == "__main__":
    text = dump(render())
    if "--check" in sys.argv:
        cur = open(OUT, encoding="utf-8").read() if os.path.exists(OUT) else ""
        if cur != text:
            sys.exit("platform-role-policy.json 与 platform.yaml 不一致，请运行 python deploy/render_policy.py")
        if not sync_existing(check=True):
            sys.exit("platform-existing.yaml 中的平台策略与 platform.yaml 不一致，请运行 python deploy/render_policy.py")
        print("一致")
    else:
        with open(OUT, "w", encoding="utf-8") as f:
            f.write(text)
        sync_existing()
        size = len(json.dumps(render(), separators=(",", ":")))
        print(f"已生成 {OUT}（{len(render()['Statement'])} 条语句，压缩后 {size} 字符，IAM 内联策略上限 10240）")
