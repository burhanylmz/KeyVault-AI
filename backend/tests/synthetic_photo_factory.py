"""
Gerçekçi Sentetik Anahtar Fotoğrafı Üreticisi (tests/synthetic_photo_factory.py)

Ölçüleri milimetre cinsinden BİLİNEN (ground truth) bir anahtar ve ISO/IEC 7810 referans kartı,
gerçek bir telefon/tablet fotoğrafına benzeyecek şekilde üretir:
- Yuvarlak başlı (bow) + anahtarlık delikli + omuz çıkıntılı (collar) anahtar silüeti
- Gerçek CNC freze modeliyle oluşan SÜREKLİ diş profili (düz tabanlı kesimler, 45° yanaklar,
  komşu kesimler arasında sivri tepe veya basamak oluşumu) ve sivri uç (tip) pahı
- Dişler yukarı/aşağı, baş sola/sağa, rastgele dönüş açısı
- Kamera perspektifi (homografi), yumuşak gölge, ışık gradyanı, sensör gürültüsü, bulanıklık, JPEG sıkıştırma
- Koyu zemin üzerinde renkli desenli, yuvarlatılmış köşeli referans kart

Döndürülen ground-truth sözlüğü: kesim konumları (omuzdan X), kesim derinlikleri, namlu eni vb.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import cv2
import numpy as np

CARD_W_MM = 85.60
CARD_H_MM = 53.98
CARD_R_MM = 3.18


@dataclass
class KeySpec:
    cut_positions_mm: List[float]
    cut_depths_mm: List[float]
    blade_width_mm: float = 6.2
    flat_width_mm: float = 0.7
    flank_slope: float = 1.0  # derinlik / yatay (45° yanak = 1.0)
    blade_length_mm: float = 24.0
    tip_length_mm: float = 3.0
    collar_len_mm: float = 3.0
    collar_rise_mm: float = 2.2
    bow_radius_mm: float = 10.5
    hole_radius_mm: float = 2.4
    metal: str = "brass"  # brass | nickel
    brand_text: Optional[str] = None
    brand_vertical: bool = False


@dataclass
class SceneSpec:
    key: KeySpec
    key_angle_deg: float = 0.0
    teeth_up: bool = True
    bow_left: bool = True
    card_angle_deg: float = 0.0
    px_per_mm: float = 10.0
    perspective: float = 0.03
    image_size: Tuple[int, int] = (2400, 1800)  # (w, h)
    shadow: bool = True
    noise_sigma: float = 3.0
    blur_sigma: float = 0.8
    jpeg_quality: int = 88
    seed: int = 0
    card_offset_mm: Tuple[float, float] = (-30.0, -28.0)
    key_offset_mm: Tuple[float, float] = (5.0, 45.0)


def _key_profile_height(spec: KeySpec, x: np.ndarray) -> np.ndarray:
    """Omuzdan (X=0) itibaren dişli kenarın sırttan yüksekliği (mm)."""
    removed = np.zeros_like(x, dtype=np.float64)
    for xc, d in zip(spec.cut_positions_mm, spec.cut_depths_mm):
        r = d - spec.flank_slope * np.maximum(0.0, np.abs(x - xc) - spec.flat_width_mm / 2.0)
        removed = np.maximum(removed, r)
    h = spec.blade_width_mm - removed
    # Uç pahı: son tip_length_mm boyunca dişli kenar sırta doğru iner
    tip_start = spec.blade_length_mm - spec.tip_length_mm
    taper = np.clip((x - tip_start) / spec.tip_length_mm, 0.0, 1.0)
    h_tip_limit = spec.blade_width_mm * (1.0 - 0.80 * taper)
    return np.minimum(h, h_tip_limit)


def build_key_polygon_mm(spec: KeySpec) -> Tuple[np.ndarray, Tuple[float, float, float]]:
    """
    Anahtar dış konturunu (mm) üretir. Koordinat sistemi: X=0 omuz yüzü, Y=0 sırt,
    dişler +Y yönünde. Dönüş: (polygon Nx2, (delik_cx, delik_cy, delik_r)).
    """
    s = spec
    xs = np.linspace(0.0, s.blade_length_mm, int(s.blade_length_mm * 40) + 1)
    h = _key_profile_height(s, xs)

    # Uçta sırt kenarı da hafifçe yükselerek sivri uç oluşturur
    tip_start = s.blade_length_mm - s.tip_length_mm
    spine = np.where(
        xs > tip_start, 0.20 * s.blade_width_mm * np.clip((xs - tip_start) / s.tip_length_mm, 0, 1), 0.0
    )

    top_pts = list(zip(xs, h))
    bot_pts = list(zip(xs[::-1], spine[::-1]))

    # Omuz çıkıntısı (collar)
    collar_top = s.blade_width_mm + s.collar_rise_mm
    collar_bot = -1.2
    collar_x0 = -s.collar_len_mm

    # Baş (bow) dairesi
    bow_cx = collar_x0 - s.bow_radius_mm * 0.92
    bow_cy = s.blade_width_mm * 0.5
    ang_top = math.atan2(collar_top - bow_cy, collar_x0 - bow_cx)
    ang_bot = math.atan2(collar_bot - bow_cy, collar_x0 - bow_cx)
    if ang_bot < ang_top:
        ang_bot += 2 * math.pi
    arc = np.linspace(ang_top, ang_bot, 120)
    bow_pts = [(bow_cx + s.bow_radius_mm * math.cos(a), bow_cy + s.bow_radius_mm * math.sin(a)) for a in arc]

    poly: List[Tuple[float, float]] = []
    poly.append((collar_x0, collar_top))
    poly.append((-0.05, collar_top))
    poly.append((0.0, s.blade_width_mm))
    poly.extend(top_pts)
    poly.extend(bot_pts)
    poly.append((0.0, 0.0))
    poly.append((-0.05, collar_bot))
    poly.append((collar_x0, collar_bot))
    poly.extend(bow_pts[::-1])
    return np.array(poly, dtype=np.float64), (bow_cx - s.bow_radius_mm * 0.35, bow_cy, s.hole_radius_mm)


def _rounded_rect_mm(w: float, h: float, r: float) -> np.ndarray:
    pts: List[Tuple[float, float]] = []
    corners = [(w - r, r, -90, 0), (w - r, h - r, 0, 90), (r, h - r, 90, 180), (r, r, 180, 270)]
    for cx, cy, a0, a1 in corners:
        for a in np.linspace(math.radians(a0), math.radians(a1), 12):
            pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    return np.array(pts, dtype=np.float64)


def _transform(pts: np.ndarray, angle_deg: float, offset: Tuple[float, float], flip_x: bool = False, flip_y: bool = False) -> np.ndarray:
    p = pts.copy()
    if flip_x:
        p[:, 0] = -p[:, 0]
    if flip_y:
        p[:, 1] = -p[:, 1]
    a = math.radians(angle_deg)
    rot = np.array([[math.cos(a), -math.sin(a)], [math.sin(a), math.cos(a)]])
    p = p @ rot.T
    p[:, 0] += offset[0]
    p[:, 1] += offset[1]
    return p


def render_scene(scene: SceneSpec) -> Tuple[bytes, Dict]:
    rng = np.random.default_rng(scene.seed)
    world_ppm = 16.0
    # Dünya düzlemi: merkez (0,0), ±130mm x ±100mm
    wx0, wy0, ww, wh = -130.0, -100.0, 260.0, 200.0
    W, H = int(ww * world_ppm), int(wh * world_ppm)

    def to_world_px(p: np.ndarray) -> np.ndarray:
        return np.stack([(p[:, 0] - wx0) * world_ppm, (p[:, 1] - wy0) * world_ppm], axis=1)

    # Arka plan: hafif sıcak beyaz kağıt + ışık gradyanı + doku
    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    grad = 0.90 + 0.10 * (xx / W) - 0.06 * (yy / H)
    base = np.array([228, 232, 234], dtype=np.float32)  # BGR
    bg = (base[None, None, :] * grad[:, :, None])
    tex = cv2.GaussianBlur(rng.normal(0, 6, (H // 4, W // 4)).astype(np.float32), (0, 0), 2)
    tex = cv2.resize(tex, (W, H))
    world = np.clip(bg + tex[:, :, None], 0, 255).astype(np.float32)

    # ----- Referans Kart -----
    card_local = _rounded_rect_mm(CARD_W_MM, CARD_H_MM, CARD_R_MM) - np.array([CARD_W_MM / 2, CARD_H_MM / 2])
    card_w = _transform(card_local, scene.card_angle_deg, scene.card_offset_mm)
    card_px = to_world_px(card_w).astype(np.int32)
    card_mask = np.zeros((H, W), np.uint8)
    cv2.fillPoly(card_mask, [card_px], 255)
    if scene.shadow:
        sh = cv2.GaussianBlur(np.roll(np.roll(card_mask, 10, 0), 8, 1).astype(np.float32) / 255.0, (0, 0), 9)
        world *= (1.0 - 0.18 * sh)[:, :, None]
    card_layer = np.zeros((H, W, 3), dtype=np.uint8)
    card_layer[:] = (32, 30, 34)
    # Renkli desen + yazı
    cpx_c = card_px.mean(axis=0).astype(int)
    cv2.circle(card_layer, tuple(int(v) for v in (cpx_c + [180, -120])), 160, (40, 40, 200), -1)
    cv2.ellipse(card_layer, tuple(int(v) for v in cpx_c), (500, 120), scene.card_angle_deg, 0, 360, (90, 90, 110), 18)
    cv2.putText(card_layer, "CETIN OTOGAZ", tuple(int(v) for v in (cpx_c - [420, 0])), cv2.FONT_HERSHEY_DUPLEX, 4.0, (210, 210, 220), 9)
    world = np.where(card_mask[:, :, None] > 0, card_layer.astype(np.float32), world)

    # ----- Anahtar -----
    poly_mm, (hcx, hcy, hr) = build_key_polygon_mm(scene.key)
    flip_x = not scene.bow_left
    flip_y = not scene.teeth_up
    # Görüntüde Y aşağı doğru arttığı için "dişler yukarı" = -Y
    poly_w = _transform(poly_mm * np.array([1.0, -1.0]), scene.key_angle_deg, scene.key_offset_mm, flip_x, flip_y)
    hole_w = _transform(np.array([[hcx, -hcy]]), scene.key_angle_deg, scene.key_offset_mm, flip_x, flip_y)[0]
    key_px = to_world_px(poly_w)
    key_mask = np.zeros((H, W), np.uint8)
    cv2.fillPoly(key_mask, [np.round(key_px * 4).astype(np.int32)], 255, lineType=cv2.LINE_AA, shift=2)
    hole_px = to_world_px(hole_w[None, :])[0]
    cv2.circle(key_mask, (int(hole_px[0]), int(hole_px[1])), int(hr * world_ppm), 0, -1, cv2.LINE_AA)

    if scene.shadow:
        sh = cv2.GaussianBlur(np.roll(np.roll(key_mask, 9, 0), 6, 1).astype(np.float32) / 255.0, (0, 0), 7)
        world *= (1.0 - 0.22 * sh)[:, :, None]

    metal = np.zeros_like(world)
    if scene.key.metal == "brass":
        metal[:] = (70, 135, 170)
    else:
        metal[:] = (150, 150, 145)
    # Metal parlaklık bantları (specular)
    band = 0.75 + 0.35 * np.sin((xx * 0.6 + yy * 0.8) / (world_ppm * 2.5))
    metal = np.clip(metal * band[:, :, None], 0, 255)

    # Opsiyonel anahtar başı (bow) marka kabartması (emboss efekti: koyu gölge + parlak kabartma kenarı)
    if scene.key.brand_text:
        bow_cx_mm = -scene.key.collar_len_mm - scene.key.bow_radius_mm * 0.92
        bow_cy_mm = scene.key.blade_width_mm * 0.5
        # Yazıyı anahtarlık deliğinin sağındaki (omuz tarafı) düz baş yüzeyine yerleştir
        stamp_local_mm = np.array([[bow_cx_mm + scene.key.bow_radius_mm * 0.25, -bow_cy_mm]])
        stamp_w = _transform(stamp_local_mm, scene.key_angle_deg, scene.key_offset_mm, flip_x, flip_y)[0]
        stamp_px = to_world_px(stamp_w[None, :])[0]

        canvas_sz = int(round(scene.key.bow_radius_mm * 2.2 * world_ppm))
        txt_mask = np.zeros((canvas_sz, canvas_sz), dtype=np.uint8)
        font = cv2.FONT_HERSHEY_SIMPLEX
        # Metni baş genişliğine sığdır
        f_scale = 1.15 if len(scene.key.brand_text) <= 5 else 0.82
        thickness = 4
        (tw, th), _ = cv2.getTextSize(scene.key.brand_text, font, f_scale, thickness)
        tx = max(4, (canvas_sz - tw) // 2)
        ty = min(canvas_sz - 6, (canvas_sz + th) // 2)
        cv2.putText(txt_mask, scene.key.brand_text, (tx, ty), font, f_scale, 255, thickness, cv2.LINE_AA)
        rot_deg = -scene.key_angle_deg + (90.0 if scene.key.brand_vertical else 0.0)
        if flip_x:
            rot_deg += 180.0
        M_txt = cv2.getRotationMatrix2D((canvas_sz / 2.0, canvas_sz / 2.0), rot_deg, 1.0)
        txt_rot = cv2.warpAffine(txt_mask, M_txt, (canvas_sz, canvas_sz), flags=cv2.INTER_LINEAR)

        x_s = int(round(stamp_px[0] - canvas_sz / 2.0))
        y_s = int(round(stamp_px[1] - canvas_sz / 2.0))
        x0_c, y0_c = max(0, x_s), max(0, y_s)
        x1_c, y1_c = min(W, x_s + canvas_sz), min(H, y_s + canvas_sz)
        if x1_c > x0_c and y1_c > y0_c:
            sub = txt_rot[y0_c - y_s : y1_c - y_s, x0_c - x_s : x1_c - x_s].astype(np.float32) / 255.0
            # Kabartma (emboss): karanlık oluk + hafif parlak kenar
            sub_hi = np.roll(np.roll(sub, -2, axis=0), -2, axis=1)
            metal_patch = metal[y0_c:y1_c, x0_c:x1_c]
            metal_patch = np.clip(metal_patch * (1.0 - 0.68 * sub[:, :, None]) + 28.0 * sub_hi[:, :, None], 0, 255)
            metal[y0_c:y1_c, x0_c:x1_c] = metal_patch

    alpha = (key_mask.astype(np.float32) / 255.0)[:, :, None]
    world = world * (1 - alpha) + metal * alpha

    # ----- Kamera Projeksiyonu -----
    out_w, out_h = scene.image_size
    s = scene.px_per_mm
    # Dünya merkezini görüntü merkezine eşleyen temel ölçek + perspektif bozulması
    src = np.array([[wx0, wy0], [wx0 + ww, wy0], [wx0 + ww, wy0 + wh], [wx0, wy0 + wh]], dtype=np.float64)
    dst = np.stack([out_w / 2 + src[:, 0] * s, out_h / 2 + src[:, 1] * s], axis=1)
    jitter = rng.uniform(-1, 1, (4, 2)) * scene.perspective * np.array([ww * s, wh * s]) * 0.5
    dst = dst + jitter
    src_px = to_world_px(src)
    Hm = cv2.getPerspectiveTransform(src_px.astype(np.float32), dst.astype(np.float32))

    # Örtüşmeyi (aliasing) önlemek için ön bulanıklaştırma
    pre_sigma = max(0.0, 0.5 * world_ppm / s - 0.3)
    if pre_sigma > 0.1:
        world = cv2.GaussianBlur(world, (0, 0), pre_sigma)
    img = cv2.warpPerspective(world, Hm, (out_w, out_h), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
    if scene.blur_sigma > 0:
        img = cv2.GaussianBlur(img, (0, 0), scene.blur_sigma)
    img = img + rng.normal(0, scene.noise_sigma, img.shape)
    img = np.clip(img, 0, 255).astype(np.uint8)
    ok, enc = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), scene.jpeg_quality])
    assert ok

    k = scene.key
    gt = {
        "cut_positions_mm": list(k.cut_positions_mm),
        "cut_depths_mm": list(k.cut_depths_mm),
        "blade_width_mm": k.blade_width_mm,
        "blade_length_mm": k.blade_length_mm,
        "remaining_heights_mm": [round(k.blade_width_mm - d, 3) for d in k.cut_depths_mm],
    }
    return enc.tobytes(), gt


def random_key_spec(rng: np.random.Generator) -> KeySpec:
    n = int(rng.choice([5, 5, 6]))
    pitch = float(rng.uniform(3.0, 4.2))
    first = float(rng.uniform(3.2, 4.5))
    blade_w = float(rng.uniform(5.8, 7.6))
    max_d = min(2.8, blade_w * 0.42)
    depths = [round(float(rng.uniform(0.35, max_d)), 2) for _ in range(n)]
    positions = [round(first + i * pitch, 2) for i in range(n)]
    tip_len = float(rng.uniform(2.6, 3.6))
    blade_len = positions[-1] + float(rng.uniform(1.8, 2.6)) + tip_len
    return KeySpec(
        cut_positions_mm=positions,
        cut_depths_mm=depths,
        blade_width_mm=round(blade_w, 2),
        flat_width_mm=float(rng.uniform(0.5, 1.0)),
        flank_slope=float(rng.uniform(0.85, 1.3)),
        blade_length_mm=round(blade_len, 2),
        tip_length_mm=tip_len,
        metal=str(rng.choice(["brass", "nickel"])),
    )


def random_scene(seed: int) -> SceneSpec:
    rng = np.random.default_rng(seed)
    key = random_key_spec(rng)
    size = [(1600, 1200), (2400, 1800), (3264, 2448), (1200, 1600)][seed % 4]
    # Sahnenin (kart + anahtar) kadraja sığması için azami ölçek
    ppm_fit = min(size[0] / 2.0 / 78.0, size[1] / 2.0 / 66.0) * 0.92
    ppm = float(rng.uniform(0.55, 1.0)) * ppm_fit
    ppm = max(5.5, min(ppm, 18.0))
    return SceneSpec(
        key=key,
        key_angle_deg=float(rng.uniform(-30, 30)),
        teeth_up=bool(rng.integers(0, 2)),
        bow_left=bool(rng.integers(0, 2)),
        card_angle_deg=float(rng.uniform(-12, 12)),
        px_per_mm=ppm,
        perspective=float(rng.uniform(0.0, 0.06)),
        image_size=size,
        noise_sigma=float(rng.uniform(1.5, 5.0)),
        blur_sigma=float(rng.uniform(0.4, 1.2)),
        jpeg_quality=int(rng.integers(75, 95)),
        seed=seed,
        card_offset_mm=(float(rng.uniform(-40, -20)), float(rng.uniform(-35, -20))),
        key_offset_mm=(float(rng.uniform(0, 15)), float(rng.uniform(38, 50))),
    )
