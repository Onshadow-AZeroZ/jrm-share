import hashlib
import json
import re

VERSION = "0.12.3"

MODEL = "restoration-model-name"
LTX = ["ltx-basic", "ltx", "ltx-4step", "ltx-8step", "ltx-undistilled"]
MODEL_LIMITS = {MODEL: "models", "detection-model": "detection_models",
                "secondary-restoration": "secondary_models", "upscale": "upscale_models",
                "frame-generation": "frame_models"}
LTX_ONLY = {MODEL: LTX}
BASIC_ONLY = {MODEL: ["basicvsrpp"]}
RTX_ONLY = {"secondary-restoration": ["rtx-super-res"]}
UPSCALE_RTX = {"upscale": ["rtx-super-res"]}
UPSCALE_ON = {"upscale": ["span", "realplksr", "rtx-super-res"]}
QUALITY = ["low", "medium", "high", "ultra"]
LEVELS = ["none", *QUALITY]


def choice(label, group, options, default=None, **kwargs):
    return dict(label=label, group=group, type="enum", options=options, default=default, **kwargs)


def number(label, group, low, high, **kwargs):
    return dict(label=label, group=group, type="integer", min=low, max=high, default=None, **kwargs)


def toggle(key, label, group, **kwargs):
    return dict(label=label, group=group, type="boolean", default=None,
                flags=["--" + key, "--no-" + key], **kwargs)


# Reviewed video options for Jasna 0.12.3 on Linux/NVIDIA.

PARAMETERS = {
    MODEL: choice("修复模型", "修复", ["basicvsrpp", *LTX], "basicvsrpp",
                  description="BasicVSR++ 速度较快。LTX 需要对应权重和授权。"),
    "compile-basicvsrpp": toggle("compile-basicvsrpp", "编译 BasicVSR++", "修复", when=BASIC_ONLY,
                                 description="首次编译可能需要 15–60 分钟。"),
    "max-clip-size": number("片段最大帧数", "修复", 1, 4096, hint=90),
    "temporal-overlap": number("相邻片段重叠帧数", "修复", 0, 2047, hint=8,
                               description="须小于片段最大帧数的一半。"),
    "denoise": choice("修复区域降噪", "修复", ["none", "low", "medium", "high"], "none"),
    "ltx-large-canvas": toggle("ltx-large-canvas", "大画布", "LTX", when=LTX_ONLY,
                               description="大面积修复时增加细节，约需 12 GB 空闲显存。"),
    "ltx-fast": toggle("ltx-fast", "快速模式", "LTX", when=LTX_ONLY, description="仅限 RTX 50 系列。"),
    "ltx-overlap": choice("LTX 重叠帧数", "LTX", [17, 25, 33, 41, 49], when=LTX_ONLY, hint=17),
    "ltx-vae-encoder": choice("VAE 编码器", "LTX", ["auto", "full", "half", "max"], when=LTX_ONLY, hint="auto"),
    "ltx-vae-decoder": choice("VAE 解码器", "LTX", ["auto", "full", "half", "max"], when=LTX_ONLY, hint="auto"),
    "ltx-seed": number("随机种子", "LTX", 0, 4294967295, when=LTX_ONLY, hint=20260923),
    "ltx-auto-split": dict(label="自动分配阈值（%）", group="LTX", type="number", min=0.01, max=100,
                           default=None, when=LTX_ONLY, description="低于该画面高度比例的区域交给 BasicVSR++。留空关闭。"),
    "ltx-trial": toggle("ltx-trial", "仅测试速度", "LTX", when=LTX_ONLY,
                        description="试跑不会修复视频。"),
    "detection-model": choice("检测模型", "检测", ["rfdetr-v6", "rfdetr-v6-large", "rfdetr-vr-v1",
                                             "lada-yolo-v4", "zelefans-vr-yolo-v2", "rfdetr-v5"], "rfdetr-v6"),
    "detection-score-threshold": dict(label="检测置信阈值", group="检测", type="number", min=0, max=1,
                                      default=None, description="留空使用检测模型推荐值。"),
    "batch-size": number("检测批量", "检测", 1, 256, hint=4),
    "max-detection-gap": dict(label="检测间隔容差", group="检测", type="integer", min=0, max=10000, default=2),
    "min-detection-duration": dict(label="最短检测长度", group="检测", type="integer", min=0, max=10000, default=2),
    "scene-detection": dict(label="场景检测", group="检测", type="boolean", default=True,
                            description="在镜头切换时切分修复片段。", flags=["--scene-detection", "--no-scene-detection"]),
    "vr-mode": choice("VR 模式", "检测", ["auto", "off", "sbs", "sbs-fisheye", "tb"], hint="auto"),
    "secondary-restoration": choice("二次修复模型", "二次修复", ["none", "unet-4x", "rtx-super-res"], "none"),
    "rtx-scale": choice("RTX 放大倍数", "二次修复", [2, 4], when={**RTX_ONLY, **BASIC_ONLY},
                        description="LTX 固定使用 2 倍。"),
    "rtx-quality": choice("RTX 质量", "二次修复", QUALITY, when=RTX_ONLY, hint="high"),
    "rtx-denoise": choice("RTX 降噪", "二次修复", LEVELS, when=RTX_ONLY, hint="medium"),
    "rtx-deblur": choice("RTX 去模糊", "二次修复", LEVELS, when=RTX_ONLY, hint="none"),
    "upscale": choice("整片放大模型", "整片放大", ["none", *UPSCALE_ON["upscale"]], "none"),
    "upscale-height": choice("目标高度", "整片放大", [1080, 1440, 2160], when=UPSCALE_ON, hint=2160),
    "upscale-strength": dict(label="放大强度", group="整片放大", type="number", min=0, max=1, default=None,
                             when=UPSCALE_ON, hint=1),
    "upscale-rtx-quality": choice("RTX 质量", "整片放大", QUALITY, when=UPSCALE_RTX, hint="high"),
    "upscale-rtx-denoise": choice("RTX 降噪", "整片放大", LEVELS, when=UPSCALE_RTX, hint="none"),
    "upscale-rtx-deblur": choice("RTX 去模糊", "整片放大", LEVELS, when=UPSCALE_RTX, hint="none"),
    "fp16": toggle("fp16", "半精度计算", "资源", hint=True),
    "codec": choice("编码器", "输出", ["hevc", "h264", "av1"], "hevc",
                    description="AV1 需要支持 AV1 编码的显卡。"),
    "cq": number("编码质量", "输出", 1, 63, description="H.264 和 HEVC 为 1–51，AV1 为 1–63。"),
    "sharpen": dict(label="锐化", group="输出", type="number", min=0, max=1, step=0.05, default=0,
                    description="在编码前应用锐化。"),
    "frame-generation": choice("视频补帧", "输出", ["none", "2x"], "none", description="2x 需要 RTX 40 系列或更新型号。"),
    "retarget-high-fps": dict(label="60 转 30 FPS", group="输出", type="boolean", default=None),
    "fmp4": dict(label="分片 MP4 / MOV", group="输出", type="boolean", default=None),
    "segments": dict(label="处理时间段", group="输出", type="text", default=None,
                     description="例如 10-25,01:10-01:30.5。留空处理全部。"),
    "encoder-settings": dict(label="NVENC 高级设置", group="输出", type="text", default=None,
                             description="填写 key=value 列表，例如 rc-lookahead=32,bf=4。"),
    "output-container": dict(label="输出容器", group="输出", type="enum", options=["mkv", "mp4", "mov"],
                             default="mkv", description="原位替换要求输出与原视频容器扩展名相同。"),
}


def stamp(result):
    result["version"] = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()[:24]
    return result


def profile(version, flags, enabled=None, defaults=None, limits=None):
    if version != VERSION or not {"--input", "--output", "--restoration-model-name"} <= set(flags):
        return None
    enabled = set(PARAMETERS if enabled is None else enabled)
    enabled.update({"output-container", MODEL})
    fields = {k: v for k, v in PARAMETERS.items() if k in enabled and
              (k == "output-container" or set(v.get("flags", ["--" + k])) <= flags)}
    defaults = {k: v for k, v in (defaults or {}).items() if k in fields}
    for key, permission in MODEL_LIMITS.items():
        allowed = (limits or {}).get(permission)
        if allowed is None:
            continue
        if key not in fields:
            if key == "detection-model" and "rfdetr-v6" not in allowed:
                return None
            continue
        schema = fields[key]
        options = [item for item in schema["options"] if item == "none" or item in allowed]
        if not options:
            return None
        initial = schema["default"] if schema["default"] in options else options[0]
        fields[key] = dict(schema, options=options, default=initial)
        if key in defaults and defaults[key] not in options:
            defaults.pop(key)
    if "basicvsrpp" not in fields[MODEL]["options"]:
        fields.pop("ltx-auto-split", None)
    for key, schema in list(fields.items()):
        if any(parent not in fields or not set(values).intersection(fields[parent]["options"])
               for parent, values in schema.get("when", {}).items()):
            fields.pop(key)
    result = {"jasna": version, "parameters": fields, "defaults": {k: v for k, v in defaults.items() if k in fields},
              "work_arg": "--working-directory" in flags, "features": ["restoration"]}
    return stamp(result)


def restrict(raw, enabled=None, defaults=None, quotas=None):
    if not raw:
        return None
    flags = {"--input", "--output"}
    flags.update(flag for k, v in raw["parameters"].items() for flag in v.get("flags", ["--" + k]))
    if raw["work_arg"]:
        flags.add("--working-directory")
    limits = {}
    for key, permission in MODEL_LIMITS.items():
        if key in raw["parameters"]:
            available = raw["parameters"][key]["options"]
            allowed = (quotas or {}).get(permission)
            limits[permission] = available if allowed is None else [v for v in available if v in allowed]
        elif (quotas or {}).get(permission) is not None:
            limits[permission] = quotas[permission]
    return profile(raw["jasna"], flags, enabled, defaults, limits)


def applies(schema, params):
    return all(params.get(key) in values for key, values in schema.get("when", {}).items())


def merge_params(capability, base, override):
    merged = dict(base, **override)
    effective = {k: v["default"] for k, v in capability["parameters"].items()}
    effective.update(capability["defaults"])
    effective.update(merged)
    for key, schema in capability["parameters"].items():
        if key not in override and not applies(schema, effective):
            merged.pop(key, None)
    return merged


ENCODER_KEYS = set("""preset tune rc qmin qmax init_qpI init_qpP init_qpB g bf b_ref_mode b_adapt nonref_p
spatial_aq spatial-aq temporal-aq aq-strength rc-lookahead lookahead_level maxrate bufsize multipass
weighted_pred tf_level profile tier coder tile-rows tile-columns""".split())


def validate_text(key, value):
    if not isinstance(value, str) or not 1 <= len(value) <= 2048:
        return False
    if key == "encoder-settings":
        seen = set()
        for pair in value.split(","):
            name, _, setting = pair.strip().partition("=")
            if name not in ENCODER_KEYS or name in seen or not re.fullmatch(r"[A-Za-z0-9_.-]{1,32}", setting):
                return False
            seen.add(name)
        return True
    if key == "segments":
        end = 0
        for pair in value.split(","):
            if not re.fullmatch(r"(?:[0-9]{1,6}:)?[0-9]{1,7}(?:\.[0-9]+)?-(?:[0-9]{1,6}:)?[0-9]{1,7}(?:\.[0-9]+)?", pair):
                return False
            times = []
            for item in pair.split("-"):
                minutes, colon, seconds = item.rpartition(":")
                if colon and float(seconds) >= 60:
                    return False
                times.append(int(minutes or 0) * 60 + float(seconds))
            if not end <= times[0] < times[1]:
                return False
            end = times[1]
        return True
    return False


def validated(capability, supplied, quotas=None):
    if not capability:
        raise ValueError("当前 Jasna 环境没有可用的能力定义")
    fields = capability["parameters"]
    if set(supplied) - set(fields):
        raise ValueError("包含当前服务器未启用的参数")
    params = {k: v["default"] for k, v in fields.items()}
    params.update(capability["defaults"])
    params.update(supplied)
    for key, schema in fields.items():
        value = params[key]
        if not applies(schema, params):
            if supplied.get(key) is not None:
                raise ValueError(f"参数 {key} 与当前所选模型不兼容")
            params.pop(key)
            continue
        if value is None and schema["default"] is None:
            continue
        kind = schema["type"]
        if kind == "enum":
            valid = type(value) in (int, str) and value in schema["options"]
        elif kind == "boolean":
            valid = type(value) is bool
        elif kind == "text":
            valid = validate_text(key, value)
        else:
            valid = (type(value) in ((int,) if kind == "integer" else (int, float)) and
                     schema["min"] <= value <= schema["max"])
        if not valid:
            raise ValueError(f"参数 {key} 的类型或范围无效")
    params = {key: value for key, value in params.items() if value is not None}
    if params.get("cq", 0) > 51 and params.get("codec") != "av1":
        raise ValueError("HEVC 与 H.264 编码质量上限为 51")
    if params.get("temporal-overlap", 8) * 2 >= params.get("max-clip-size", 90):
        raise ValueError("相邻片段重叠帧数必须小于片段最大帧数的一半")
    if params.get("fmp4") and params["output-container"] not in ("mp4", "mov"):
        raise ValueError("分片输出需要 MP4 或 MOV 容器")
    if params.get("segments") and (params.get("retarget-high-fps") or "ltx-auto-split" in params):
        raise ValueError("指定时间段与高帧率转换、LTX 自动分配互斥")
    if ("segments" in params or "ltx-auto-split" in params) and (
            params.get("fmp4") or params.get("frame-generation") == "2x"):
        raise ValueError("指定时间段和 LTX 自动分配均不能与分片输出或补帧同时使用")
    quotas = quotas or {}
    if quotas.get("features") is not None and "restoration" not in quotas["features"]:
        raise ValueError("此账户没有修复功能权限")
    for key, permission in MODEL_LIMITS.items():
        value = params.get(key, PARAMETERS[key]["default"])
        allowed = quotas.get(permission)
        if allowed is not None and value != "none" and value not in allowed:
            raise ValueError(f"此账户没有模型权限：{value}")
    if "ltx-auto-split" in params and quotas.get("models") is not None and "basicvsrpp" not in quotas["models"]:
        raise ValueError("LTX 自动分配还需要 BasicVSR++ 权限")
    return params


def command(binary, workspace, source, output, capability, params, current):
    if not current or capability["jasna"] != current["jasna"]:
        raise ValueError("Jasna 版本已变更")
    # Reconstruct flags and permitted choices from the installation, never from client-provided argv.
    fields = capability["parameters"]
    limits = {permission: fields[k]["options"] for k, permission in MODEL_LIMITS.items() if k in fields}
    expected = restrict(current, fields, capability["defaults"], limits)
    if not expected or validated(expected, params) != params:
        raise ValueError("能力快照不兼容")
    if expected != capability:
        # Old 1.2 jobs used narrower numeric ranges and a BasicVSR++-only schema.
        if fields[MODEL].get("model") != "basicvsrpp" or params[MODEL] != "basicvsrpp" or (
                set(expected["parameters"]) != set(fields) or
                stamp({k: v for k, v in capability.items() if k != "version"}) != capability):
            raise ValueError("能力快照不兼容")
    args = [str(binary), "--input", str(source), "--output", str(output)]
    if current["work_arg"]:
        args.extend(["--working-directory", str(workspace)])
    for key, value in params.items():
        if key == "output-container":
            continue
        field = expected["parameters"][key]
        if field["type"] == "boolean":
            if "flags" in field:
                args.append(field["flags"][0 if value else 1])
            elif value:
                args.append("--" + key)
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
