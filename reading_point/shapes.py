"""批注形状数据校验。

坐标全部归一化到页面对角坐标 ``[0, 1]``（与具体扫描分辨率无关），
服务只保存/使用这些形状数据与小图片代号，不接触原始大图。

支持：
* ``point``  {"kind":"point","x":..,"y":..}
* ``rect``   {"kind":"rect","x":..,"y":..,"w":..,"h":..}
* ``line``   {"kind":"line","x1":..,"y1":..,"x2":..,"y2":..}
* ``polygon``{"kind":"polygon","points":[[x,y],...>=3]}
"""

from __future__ import annotations

from typing import Any

from .errors import InvalidPayload

KINDS = {"point", "rect", "line", "polygon"}
_EPS = 1e-9


def _num(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidPayload(f"shape.{name} 必须是数字")
    v = float(value)
    if v != v or v in (float("inf"), float("-inf")):
        raise InvalidPayload(f"shape.{name} 不是有限数")
    if v < -_EPS or v > 1 + _EPS:
        raise InvalidPayload(f"shape.{name}={value} 超出归一化区间 [0,1]")
    return min(1.0, max(0.0, v))


def validate_shape(shape: Any) -> dict[str, Any]:
    if not isinstance(shape, dict):
        raise InvalidPayload("shape 必须是对象")
    kind = shape.get("kind")
    if kind not in KINDS:
        raise InvalidPayload(f"shape.kind 必须是 {sorted(KINDS)} 之一")

    out: dict[str, Any] = {"kind": kind}
    if kind == "point":
        out["x"] = _num(shape.get("x"), "x")
        out["y"] = _num(shape.get("y"), "y")
    elif kind == "rect":
        x, y = _num(shape.get("x"), "x"), _num(shape.get("y"), "y")
        w, h = _num(shape.get("w"), "w"), _num(shape.get("h"), "h")
        if w <= _EPS or h <= _EPS:
            raise InvalidPayload("rect 的 w/h 必须为正数")
        if x + w > 1 + _EPS or y + h > 1 + _EPS:
            raise InvalidPayload("rect 超出页面归一化范围")
        out.update(x=x, y=y, w=w, h=h)
    elif kind == "line":
        x1, y1 = _num(shape.get("x1"), "x1"), _num(shape.get("y1"), "y1")
        x2, y2 = _num(shape.get("x2"), "x2"), _num(shape.get("y2"), "y2")
        out.update(x1=x1, y1=y1, x2=x2, y2=y2)
    else:  # polygon
        points = shape.get("points")
        if not isinstance(points, list) or len(points) < 3:
            raise InvalidPayload("polygon.points 至少需要 3 个点")
        norm_points = []
        for i, p in enumerate(points):
            if not isinstance(p, (list, tuple)) or len(p) != 2:
                raise InvalidPayload(f"polygon.points[{i}] 必须是 [x, y]")
            norm_points.append([_num(p[0], f"points[{i}].x"),
                                _num(p[1], f"points[{i}].y")])
        out["points"] = norm_points
    return out
