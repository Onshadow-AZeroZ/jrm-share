import hashlib
import json
import re

VERSION = "0.12.3"

# Flags and values reviewed against JRM and the Jasna v0.12.3 CLI.
PARAMETERS = {
    "codec": dict(label="编码器", group="输出", type="enum", options=["hevc", "h264"], default="hevc",
                  description="HEVC 文件通常更小。H.264 更便于浏览器播放。"),
    "cq": dict(label="编码质量", group="输出", type="integer", min=1, max=51, step=1, default=None,
               description="数值越小，编码质量越高。留空使用 Jasna 的编码器默认值。"),
    "sharpen": dict(label="锐化", group="输出", type="number", min=0, max=1, step=0.05, default=0,
                    description="在编码前应用锐化。"),
    "restoration-model-name": dict(label="修复模型", group="修复", type="enum", options=["basicvsrpp"],
                                   default="basicvsrpp", description="使用已安装的 BasicVSR++ 模型。",
                                   feature="restoration", model="basicvsrpp"),
    "detection-score-threshold": dict(label="检测置信阈值", group="检测", type="number", min=0.1, max=0.95,
                                      step=0.01, default=None, description="控制检测所需的最低置信度。"),
    "denoise": dict(label="修复区域降噪", group="修复", type="enum", options=["none", "low", "medium", "high"],
                    default="none", description="仅对修复区域应用降噪。"),
    "max-detection-gap": dict(label="检测间隔容差", group="检测", type="integer", min=0, max=60,
                              step=1, default=2, description="填补丢失的连续检测帧。"),
    "min-detection-duration": dict(label="最短检测长度", group="检测", type="integer", min=0, max=60,
                                   step=1, default=2, description="忽略短于该长度的检测。"),
    "scene-detection": dict(label="场景检测", group="检测", type="boolean", default=True,
                            description="在镜头切换时切分修复片段。", flags=["--scene-detection", "--no-scene-detection"]),
    "max-clip-size": dict(label="片段最大帧数", group="资源", type="integer", min=30, max=180, step=1,
                          default=None, description="限制单个修复片段的帧数。"),
    "temporal-overlap": dict(label="片段重叠帧", group="资源", type="integer", min=0, max=30, step=1,
                             default=None, description="相邻处理片段重叠的帧数。",
                             depends={"max-clip-size": {"min": 31}}),
    "output-container": dict(label="输出容器", group="输出", type="enum", options=["mkv", "mp4", "mov"],
                             default="mkv", description="原位替换要求输出与原视频容器扩展名相同。"),
}


def profile(version, flags, enabled=None, defaults=None):
    if version != VERSION or not {"--input", "--output"} <= set(flags):
        return None
    enabled = set(PARAMETERS if enabled is None else enabled)
    enabled.update({"output-container", "restoration-model-name"})
    if "--restoration-model-name" not in flags:
        return None
    fields = {k: v for k, v in PARAMETERS.items() if k in enabled and
              (k == "output-container" or set(v.get("flags", ["--" + k])) <= flags)}
    defaults = {k: v for k, v in (defaults or {}).items() if k in fields}
    result = {"jasna": version, "parameters": fields, "defaults": defaults,
              "work_arg": "--working-directory" in flags, "features": ["restoration"]}
    result["version"] = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()[:24]
    return result


def validated(capability, supplied, quotas=None):
    if not capability:
        raise ValueError("当前 Jasna 环境没有可用的能力定义")
    fields = capability["parameters"]
    if set(supplied) - set(fields):
        raise ValueError("包含当前服务器未启用的参数")
    params = {k: v["default"] for k, v in fields.items()}
    params.update(capability["defaults"])
    params.update(supplied)
    for key, value in params.items():
        schema = fields[key]
        if value is None and schema["default"] is None:
            continue
        kind = schema["type"]
        if kind == "enum":
            valid = type(value) is str and value in schema["options"]
        elif kind == "boolean":
            valid = type(value) is bool
        else:
            valid = (type(value) in ((int,) if kind == "integer" else (int, float)) and
                     schema["min"] <= value <= schema["max"])
        if not valid:
            raise ValueError(f"参数 {key} 的类型或范围无效")
        for other, requirement in schema.get("depends", {}).items():
            threshold = params.get(other, PARAMETERS[other]["default"])
            if (requirement.get("less_than_half") and
                    (type(threshold) is not int or value * 2 >= threshold)):
                raise ValueError(f"参数 {key} 必须小于 {other} 的一半")
    quotas = quotas or {}
    if quotas.get("features") is not None and "restoration" not in quotas["features"]:
        raise ValueError("此账户没有修复功能权限")
    if quotas.get("models") is not None and params.get("restoration-model-name") not in quotas["models"]:
        raise ValueError("此账户没有模型权限")
    return {key: value for key, value in params.items() if value is not None}


def command(binary, workspace, source, output, capability, params, current):
    if not current or capability["jasna"] != current["jasna"]:
        raise ValueError("Jasna 版本已变更")
    # Reconstruct the allowable CLI mapping from the Worker installation.
    flags = {"--input", "--output"}
    flags.update(flag for k, v in current["parameters"].items() for flag in v.get("flags", ["--" + k]))
    if current["work_arg"]:
        flags.add("--working-directory")
    expected = profile(current["jasna"], flags, capability["parameters"], capability["defaults"])
    if expected != capability or validated(expected, params) != params:
        raise ValueError("能力快照不兼容")
    args = [str(binary), "--input", str(source), "--output", str(output)]
    if current["work_arg"]:
        args.extend(["--working-directory", str(workspace)])
    for key, value in params.items():
        if key == "output-container":
            continue
        field = expected["parameters"][key]
        if field["type"] == "boolean":
            args.append(field["flags"][0 if value else 1])
        else:
            args.extend(["--" + key, str(value)])
    return args


def progress(line):
    match = re.search(r"(?<!\d)(100|\d{1,2})%\s*\|[^\r\n]{0,260}?\|\s*(\d{1,12})/(\d{1,12})", line)
    if not match:
        return None
    percent, frames, total = map(int, match.groups())
    if not total or frames > total:
        return None
    speed = re.search(r"(\d{1,8}(?:\.\d{1,3})?)\s*(?:it/s|fps)", line)
    fps = float(speed[1]) if speed else None
    return {"percent": percent, "frames": frames, "total": total, "fps": fps,
            "eta": (total - frames) / fps if fps else None}
