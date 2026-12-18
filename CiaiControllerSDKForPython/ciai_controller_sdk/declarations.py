"""Declarative driver metadata and startup validation."""
import base64
import inspect
import json
import mimetypes
from pathlib import Path
from typing import get_type_hints

from .models import FunctionData, OperationData, EnterOrExitData, wire


def device_driver(name, *, name_en=None, model="", manufacturer="", version="1.0.0",
                  equipment_type=1, functional_resources=1, can_emergency_stop=True,
                  runtime_accessibility=1, parallelizability=0, icon="", icon_file="",
                  author="", equipment_class=""):
    def decorate(cls):
        if not name.strip() or type(functional_resources) is not int or functional_resources < 1:
            raise ValueError("Expected driver name and positive functional_resources")
        cls.driver_attribute = dict(
            equipmentName=name, equipmentNameEN=name_en or name, equipmentModel=model,
            equipmentManufacturer=manufacturer, version=version, author=author,
            equipmentClass=equipment_class, equipmentType=equipment_type,
            functionalResources=functional_resources, canE_Stop=int(can_emergency_stop),
            runtimeAccessibility=runtime_accessibility, parallelizability=parallelizability,
            equipmentIcon=icon, iconFile=icon_file)
        return cls
    return decorate


def _declare(kind, name, title_cn, title_en, **extra):
    def decorate(method):
        method.__ciai__ = kind, name, {
            kind + "Name": name, kind + "TitleCN": title_cn or name,
            kind + "TitleEN": title_en or name, **extra}
        return method
    return decorate


def device_function(name, title_cn=None, title_en=None, *, description="", default_period=60,
                    category_cn="", category_en="", form_json="", icon_black="", icon_white="",
                    icon_file_black="", icon_file_white=""):
    return _declare("function", name, title_cn, title_en, functionDescription=description,
                    functionDefaultPeriod=str(default_period), functionCategoryCN=category_cn,
                    functionCategoryEN=category_en, functionFormJsonStructure=form_json,
                    iconBlack=icon_black, iconWhite=icon_white,
                    iconFileBlack=icon_file_black, iconFileWhite=icon_file_white)


def device_operation(name, title_cn=None, title_en=None, *, description="", form_json=""):
    return _declare("operation", name, title_cn, title_en, operationDescription=description,
                    operationFormJsonStructure=form_json)


def device_get(name, title_cn=None, title_en=None, *, type="string", unit="", description=""):
    return _declare("get", name, title_cn, title_en, getType=type, getUnit=unit,
                    getDescription=description)


def device_set(name, title_cn=None, title_en=None, *, type="input", values=(), unit="", description=""):
    return _declare("set", name, title_cn, title_en, setType=type, setValue=list(values),
                    setUnit=unit, setDescription=description)


def device_enter_exit(name, title_cn=None, title_en=None):
    return _declare("enterAndExit", name, title_cn, title_en)


def device_nest(order=0):
    def decorate(method):
        (method.fget if isinstance(method, property) else method).__nest_order__ = order
        return method
    return decorate


def _icon(config, info, suffix, fallback):
    key = "icon" + suffix if suffix else "equipmentIcon"
    path = info.pop("iconFile" + suffix)
    if info[key]:
        return
    if path:
        file = Path(config.resolve_path(path))
        if file.is_file():
            mime = mimetypes.guess_type(file.name)[0] or "image/png"
            info[key] = f"data:{mime};base64," + base64.b64encode(file.read_bytes()).decode()
            return
    asset = Path(__file__).with_name("assets") / (fallback + ".b64")
    info[key] = "data:image/png;base64," + asset.read_text("ascii").strip()


class Registry:
    def __init__(self, driver):
        if not hasattr(driver, "driver_attribute"):
            raise ValueError("Missing @device_driver")
        self.driver = driver
        self.methods = {k: {} for k in ("function", "operation", "set", "get", "enterAndExit")}
        self.nests = []
        members = {}
        for base in reversed(type(driver).__mro__):
            members.update(vars(base))
        for key, member in members.items():
            fn = member.fget if isinstance(member, property) else member
            if hasattr(fn, "__nest_order__"):
                if len(inspect.signature(fn).parameters) != 1 or inspect.iscoroutinefunction(fn):
                    raise ValueError("Nests must be synchronous, no-argument getters")
                self.nests.append((fn.__nest_order__, key))
            if not hasattr(fn, "__ciai__"):
                continue
            kind, name, meta = fn.__ciai__
            method = getattr(driver, key)
            group = self.methods[kind]
            if not name.strip() or name in group or (kind == "enterAndExit" and group):
                raise ValueError(f"Invalid or duplicate {kind}: {name}")
            params = list(inspect.signature(method).parameters.values())
            if len(params) != (0 if kind == "get" else 1) or any(
                    p.kind not in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD) for p in params):
                raise ValueError(f"Invalid signature: {name}")
            expected = {"function": FunctionData, "operation": OperationData,
                        "enterAndExit": EnterOrExitData}.get(kind)
            if expected and get_type_hints(method).get(params[0].name, expected) is not expected:
                raise ValueError(f"{name} must accept {expected.__name__}")
            info = meta.copy()
            form = kind + "FormJsonStructure"
            if form in info:
                if not isinstance(info[form], str):
                    info[form] = json.dumps(info[form], ensure_ascii=False, allow_nan=False)
                if info[form]:
                    json.loads(info[form])
            group[name] = (method, info)

    def info(self):
        d = self.driver
        basic = d.driver_attribute.copy()
        _icon(d.configuration, basic, "", "device")

        def items(kind):
            result = []
            for _, metadata in self.methods[kind].values():
                entry = metadata.copy()
                if kind == "function":
                    _icon(d.configuration, entry, "Black", "black")
                    _icon(d.configuration, entry, "White", "white")
                result.append(entry)
            return result

        nests = []
        for _, key in sorted(self.nests, key=lambda pair: pair[0]):
            value = getattr(d, key)
            nests.append(value() if callable(value) else value)
        nests.extend(d.get_dynamic_equipment_nests() or [])
        advanced = dict(equipmentFunctions=items("function"), equipmentOperations=items("operation"),
                        equipmentGetInfos=items("get"), equipmentSetInfos=items("set"),
                        equipmentEnterAndExit=next(iter(items("enterAndExit")), None),
                        equipmentNests=[wire(n) for n in nests if n is not None])
        return dict(basicInfo=basic, advancedInfo=advanced)
