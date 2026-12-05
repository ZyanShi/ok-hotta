"""南音传送地图标记识别（nanyintp）：金色掩膜 + 掩膜归一化互相关（masked NCC）。

为什么不用普通模板匹配
----------------------
1. 模板是从 bbox 裁出来的，里面含背景像素。地图地形一变，TM_CCOEFF_NORMED 分数就掉；
2. TM_CCORR_NORMED 虽然支持 mask，但对"一大片纯亮色"给高分（实测白色按钮 0.92），照样误判；
3. 正确做法是"只比较图标自己的像素"：先按颜色生成掩膜，再在掩膜内做零均值归一化互相关。
   背景像素权重为 0，地形/迷雾/色温都不影响分数；纯色块方差≈0 也不会得分。

抗遮挡
------
地图上玩家自己的箭头图标常压在 nanyintp 上，压掉 35% 时整块分数会从 1.00 掉到 0.47。
所以整块不达标时改用「半幅掩膜」（上/下/左/右各一半）再搜一遍，没被压住的那一半仍能到 0.9+；
半幅形状不够独特，因此要求更高的阈值。

对外接口：find_nanyin_markers() / nanyin_template_usable() / NanyinMarker。
"""

from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np

# ============================ 南音传送标记识别 ============================
# 金色掩膜 + 掩膜归一化互相关（masked NCC）。
#
# 为什么不用普通模板匹配：
# 1. 模板是从 bbox 裁出来的，里面含背景像素，地图地形一变 TM_CCOEFF_NORMED 分数就掉；
# 2. TM_CCORR_NORMED 虽然支持 mask，但对"一大片纯亮色"给高分（实测白色按钮 0.92），照样误判；
# 3. 正确做法是"只比较图标自己的像素"：先按颜色生成掩膜，再在掩膜内做零均值归一化互相关。
#    背景像素权重为 0，地形/迷雾/色温都不影响分数；纯色块方差≈0 也不会得分。
#
# 抗遮挡：地图上玩家自己的箭头图标常压在 nanyintp 上，压掉 35% 时整块分数会从 1.00 掉到 0.47。
# 所以整块不达标时改用「半幅掩膜」（上/下/左/右各一半）再搜一遍，没被压住的那一半仍能到 0.9+；
# 半幅形状不够独特，因此要求更高的阈值。

# 幻塔地图金色标记的 HSV 范围（OpenCV: H 0-180）
_NANYIN_GOLD_LOWER = (8, 55, 130)
_NANYIN_GOLD_UPPER = (42, 255, 255)

# 模板里金色像素太少 = 没框到图标主体
_NANYIN_MIN_GOLD_RATIO = 0.06
_NANYIN_MIN_GOLD_PIXELS = 60
# 整把钥匙在低缩放下也可能只有 20px 左右，但"只框锁"的模板（13px）必须被挡掉
_NANYIN_MIN_TEMPLATE_SIDE = 18


@dataclass
class NanyinMarker:
    """一个候选标记。x/y/w/h 是屏幕坐标（Box 的等价物）。"""

    x: int
    y: int
    w: int
    h: int
    score: float
    partial: bool = False   # True = 只匹配到一半（另一半被人物图标之类压住了）

    @property
    def cx(self):
        return self.x + self.w // 2

    @property
    def cy(self):
        return self.y + self.h // 2


def _nanyin_gold_mask(bgr: np.ndarray) -> np.ndarray:
    """把图像里"金色"的像素挑出来（uint8，0/255）。"""
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    return cv2.inRange(hsv, np.array(_NANYIN_GOLD_LOWER), np.array(_NANYIN_GOLD_UPPER))


def nanyin_template_usable(template: np.ndarray) -> tuple[bool, str]:
    """模板够不够"有形状"。太小或金色像素太少的模板一定误判，先挡掉。"""
    if template is None:
        return False, "模板为空"
    h, w = template.shape[:2]
    if min(h, w) < _NANYIN_MIN_TEMPLATE_SIDE:
        return False, f"模板只有 {w}x{h}px，太小，框住整个钥匙+锁图标即可"
    mask = _nanyin_gold_mask(template)
    px = int((mask > 0).sum())
    ratio = px / float(h * w)
    if px < _NANYIN_MIN_GOLD_PIXELS or ratio < _NANYIN_MIN_GOLD_RATIO:
        return False, f"模板金色像素只有 {px}px（{ratio:.1%}），没框到图标主体"
    return True, ""


def _nanyin_masked_ncc(image: np.ndarray, template: np.ndarray, mask: np.ndarray):
    """滑窗 masked NCC，返回分数图，范围 [-1, 1]。

    ncc = Σ m·(T-T̄)(I-Ī) / sqrt(Σ m·(T-T̄)² · Σ m·(I-Ī)²)
    因为 Σ m·(T-T̄) = 0，分子就是 matchTemplate(I, m·(T-T̄)) 的结果，
    所以整个过程能用几次 TM_CCORR 算完，不用逐像素循环。
    """
    th, tw = template.shape[:2]
    if image.shape[0] < th or image.shape[1] < tw:
        return None

    m = (mask > 0)
    msum = float(m.sum())
    if msum < 16:
        return None

    mf = m.astype(np.float32)
    tpl = template.astype(np.float32)
    img = image.astype(np.float32)

    out = np.zeros((image.shape[0] - th + 1, image.shape[1] - tw + 1), np.float32)
    weight = 0.0
    for c in range(3):
        ch = np.ascontiguousarray(img[:, :, c])
        t = tpl[:, :, c]
        t_bar = float((mf * t).sum() / msum)
        t_zm = (mf * (t - t_bar)).astype(np.float32)
        t_den = float(np.sqrt((mf * (t - t_bar) ** 2).sum()))
        if t_den < 1e-3:            # 这个通道在掩膜里是常数，没有信息
            continue

        sum_m_i = cv2.matchTemplate(ch, mf, cv2.TM_CCORR)
        sum_m_i2 = cv2.matchTemplate(ch * ch, mf, cv2.TM_CCORR)
        sum_t_i = cv2.matchTemplate(ch, t_zm, cv2.TM_CCORR)

        var_i = sum_m_i2 - (sum_m_i * sum_m_i) / msum
        den = t_den * np.sqrt(np.maximum(var_i, 0.0))
        # den 太小 = 窗口内几乎没有起伏（纯色背景/按钮），直接判 0 分
        part = np.where(den > 1.0, sum_t_i / np.maximum(den, 1.0), 0.0)
        np.clip(part, -1.0, 1.0, out=part)
        out += part.astype(np.float32) * t_den
        weight += t_den

    if weight <= 0:
        return None
    return out / weight


def _nanyin_resize_binary(mask: np.ndarray, size: tuple[int, int]):
    return cv2.resize(mask, size, interpolation=cv2.INTER_NEAREST)


def _nanyin_half_masks(mask: np.ndarray, min_ratio: float = 0.25):
    """把掩膜裁成 4 个"只保留一半"的版本，过滤掉像素太少的一半。"""
    total = int((mask > 0).sum())
    h, w = mask.shape[:2]
    out = []
    for name, keep in (
            ("top", (slice(0, max(1, h // 2)), slice(None))),
            ("bottom", (slice(h // 2, h), slice(None))),
            ("left", (slice(None), slice(0, max(1, w // 2)))),
            ("right", (slice(None), slice(w // 2, w)))):
        m = np.zeros_like(mask)
        m[keep] = mask[keep]
        if (m > 0).sum() >= total * min_ratio:
            out.append((name, m))
    return out


def _nanyin_coarse_best(small: np.ndarray, template: np.ndarray, mask: np.ndarray,
                        scales: tuple[float, ...], step: int):
    """在缩小图上跑多尺度搜索，返回 (最高分, 尺度, 位置) 或 None。"""
    best = None
    for scale in scales:
        f = scale / step
        if f <= 0:
            continue
        tw = max(8, int(round(template.shape[1] * f)))
        th = max(8, int(round(template.shape[0] * f)))
        if th > small.shape[0] or tw > small.shape[1]:
            continue
        t = cv2.resize(template, (tw, th), interpolation=cv2.INTER_AREA)
        m = _nanyin_resize_binary(mask, (tw, th))
        if (m > 0).sum() < 16:
            continue
        score_map = _nanyin_masked_ncc(small, t, m)
        if score_map is None:
            continue
        score_map = np.nan_to_num(score_map, nan=0.0, posinf=0.0, neginf=0.0)
        _, max_val, _, max_loc = cv2.minMaxLoc(score_map)
        if best is None or max_val > best[0]:
            best = (float(max_val), scale, max_loc)
    return best


def find_nanyin_markers(frame: np.ndarray, template: np.ndarray, threshold: float = 0.6,
                        scales: tuple[float, ...] = (1.0,), downscale: int = 2,
                        max_results: int = 3, partial_threshold: float = 0.78,
                        return_below: bool = False) -> list[NanyinMarker]:
    """在 frame 里找和 template 同样形状的金色标记，按分数从高到低返回。

    模板已由框架按当前分辨率缩放好，默认不做多尺度（需要时通过 scales 传入）。
    整块掩膜达标就用整块；不达标时用半幅掩膜兜底（抗人物图标遮挡），
    半幅命中要求 partial_threshold，避免半幅形状不够独特导致误判。
    return_below=True 时即使没到阈值也把最高分的候选返回，供调用方打日志/调参。
    """
    if frame is None or template is None:
        return []
    ok, _reason = nanyin_template_usable(template)
    if not ok:
        return []

    mask = _nanyin_gold_mask(template)
    # 掩膜稍微膨胀 1px，避免抗锯齿边缘把图标边缘的像素漏掉
    mask = cv2.dilate(mask, np.ones((3, 3), np.uint8))

    step = max(1, int(downscale))
    small = frame if step == 1 else cv2.resize(
        frame, (frame.shape[1] // step, frame.shape[0] // step), interpolation=cv2.INTER_AREA)

    best = _nanyin_coarse_best(small, template, mask, scales, step)
    if best is None:
        return []

    used_mask = mask
    partial = False
    if best[0] < threshold:
        # 整块掩膜不达标：可能是被人物图标压住了一部分，换半幅掩膜再找
        for _name, half in _nanyin_half_masks(mask):
            alt = _nanyin_coarse_best(small, template, half, scales, step)
            if alt and alt[0] >= partial_threshold and alt[0] > best[0]:
                best = alt
                used_mask = half
                partial = True

    coarse_score, scale, (cx, cy) = best
    accept = partial_threshold if partial else threshold
    if coarse_score < accept and not return_below:
        return []

    # 粗搜在缩小图上做，位置最多差 step 像素；回到原图局部再精算一次分数
    full_tw = max(8, int(round(template.shape[1] * scale)))
    full_th = max(8, int(round(template.shape[0] * scale)))
    margin = max(6, step * 3)
    x0 = max(0, cx * step - margin)
    y0 = max(0, cy * step - margin)
    x1 = min(frame.shape[1], cx * step + full_tw + margin)
    y1 = min(frame.shape[0], cy * step + full_th + margin)
    patch = frame[y0:y1, x0:x1]
    t = cv2.resize(template, (full_tw, full_th), interpolation=cv2.INTER_AREA)
    m = _nanyin_resize_binary(used_mask, (full_tw, full_th))
    score_map = _nanyin_masked_ncc(patch, t, m)
    if score_map is None:
        return []

    score_map = np.nan_to_num(score_map, nan=0.0, posinf=0.0, neginf=0.0)
    results: list[NanyinMarker] = []
    work = score_map.copy()
    for _ in range(max(1, max_results)):
        _, val, _, loc = cv2.minMaxLoc(work)
        if val < accept:
            break
        results.append(NanyinMarker(x0 + loc[0], y0 + loc[1], full_tw, full_th, float(val), partial))
        cv2.circle(work, loc, max(4, step * 2), -2.0, -1)
    if not results and return_below:
        _, val, _, loc = cv2.minMaxLoc(score_map)
        if val > 0:
            results.append(NanyinMarker(x0 + loc[0], y0 + loc[1], full_tw, full_th, float(val), partial))
    return results
# ========================== 南音传送标记识别 end ==========================
