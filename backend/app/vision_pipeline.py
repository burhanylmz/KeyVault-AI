"""
FAZ 1: Görüntü İşleme, Metrik Homografi Kalibrasyonu, Marka Tanıma ve Sayısal Ölçüm (vision_pipeline.py)
- In-Memory (RAM) görüntü okuma (np.frombuffer + cv2.imdecode) ve finally bloğunda güvenli imha (img[:] = 0 + gc.collect).
- Aydınlatmadan bağımsız CIE Lab düzlem çıkarımlı önplan skoru ile koyu/açık zemin ve parlak metal (pirinç/nikel) desteği.
- ISO/IEC 7810 Referans Kart (85.60 mm x 53.98 mm) gölge-dirençli alt-piksel 4-kenar yönlü gradyan köşe bulma
  ve tam metrik düzleme (1 px = 1/ppm mm izotropik) 3x3 Homografi projeksiyonu.
- Metrik düzlemde kart maskelenmiş anahtar tespiti, eksene döndürme (de-rotation), düz sırt (spine) hizalaması
  ve yönlü türev (dy_dist) ile gölge temizlenmiş alt-piksel kenar ölçümü.
- Plato merkezli SciPy tepe (find_peaks) + ortalama-normalize 5/6 pim ızgara (lattice) uydurma.
- Anahtar başından (bow) RapidOCR + bulanık eşleştirme ile otomatik marka tespiti (BAY-TEC, KALE, YALE, BKS, İTO vb.).
- Standart profiller, kapalı kaynak profiller (RAW_MODE) ve bilyalı anahtarlar için DimpleKeyHardwareError.
"""

from __future__ import annotations

import base64
import difflib
import gc
import logging
import math
import os
import re
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np
from scipy.ndimage import gaussian_filter1d, median_filter
from scipy.signal import find_peaks

logger = logging.getLogger("keyvault.vision")

# ISO/IEC 7810 ID-1 Standart Kart Boyutları (mm)
ISO_CARD_WIDTH_MM: float = 85.60
ISO_CARD_HEIGHT_MM: float = 53.98

# Standart Bitting Derinlik Tablosu (mm cinsinden çukur derinliği)
YALE_DEPTH_TABLE_MM: Dict[int, float] = {
    1: 0.50,
    2: 1.00,
    3: 1.50,
    4: 2.00,
    5: 2.50,
    6: 3.00,
    7: 3.50,
    8: 4.00,
    9: 4.50,
}

STANDARD_PROFILES: Dict[str, Dict[str, Any]] = {
    "YALE-5": {"pin_count": 5, "depths_mm": YALE_DEPTH_TABLE_MM, "tolerance_mm": 0.24},
    "YALE-6": {"pin_count": 6, "depths_mm": YALE_DEPTH_TABLE_MM, "tolerance_mm": 0.24},
}

KNOWN_KEY_BRANDS: Dict[str, str] = {
    "BAYTEC": "BAY-TEC",
    "BAY-TEC": "BAY-TEC",
    "BMETES": "BAY-TEC",
    "KALE": "KALE",
    "KALEKILIT": "KALE",
    "YALE": "YALE",
    "ITO": "ITO",
    "ITOKILIT": "ITO",
    "BKS": "BKS",
    "DAF": "DAF",
    "DAFKILIT": "DAF",
    "HOK": "HOK",
    "HOKKILIT": "HOK",
    "ABUS": "ABUS",
    "CISA": "CISA",
    "ISEO": "ISEO",
    "ASSA": "ASSA",
    "ABLOY": "ABLOY",
    "ASSAABLOY": "ASSA ABLOY",
    "MULTLOCK": "MUL-T-LOCK",
    "MUL-T-LOCK": "MUL-T-LOCK",
    "SILCA": "SILCA",
    "JMA": "JMA",
    "ERREBI": "ERREBI",
    "VIRO": "VIRO",
    "MAUER": "MAUER",
    "DOM": "DOM",
    "EVVA": "EVVA",
    "WINKHAUS": "WINKHAUS",
    "KESO": "KESO",
    "SCHLAGE": "SCHLAGE",
    "KWIKSET": "KWIKSET",
    "MASTER": "MASTER",
    "MASTERLOCK": "MASTER",
    "YUMAS": "YUMAS",
    "VOLKAN": "VOLKAN",
    "ATABEY": "ATABEY",
    "TEKSAN": "TEKSAN",
    "MERONI": "MERONI",
    "CORBIN": "CORBIN",
    "TESA": "TESA",
    "MOTTURA": "MOTTURA",
    "SECUREMME": "SECUREMME",
    "KABA": "KABA",
    "WILKA": "WILKA",
    "IKON": "IKON",
    "TRICIRCLE": "TRI-CIRCLE",
    "SOLEX": "SOLEX",
    "TITAN": "TITAN",
    "GERDA": "GERDA",
    "ELZETT": "ELZETT",
    "FAB": "FAB",
}

_OCR_ENGINE: Any = None


def _get_ocr_engine() -> Any:
    global _OCR_ENGINE
    if _OCR_ENGINE is None:
        try:
            from rapidocr_onnxruntime import RapidOCR  # type: ignore

            _OCR_ENGINE = RapidOCR()
        except Exception:
            _OCR_ENGINE = False
    return _OCR_ENGINE if _OCR_ENGINE is not False else None


class DimpleKeyHardwareError(Exception):
    """Z ekseninde çukurları olan bilyalı anahtar veya yetersiz 2D diş profili hatası."""


def order_points(pts: np.ndarray) -> np.ndarray:
    """4 köşe noktasını [sol-üst, sağ-üst, sağ-alt, sol-alt] sırasına diz."""
    rect = np.zeros((4, 2), dtype=np.float32)
    s = pts.sum(axis=1)
    rect[0] = pts[np.argmin(s)]  # Top-left
    rect[2] = pts[np.argmax(s)]  # Bottom-right

    diff = np.diff(pts, axis=1)
    rect[1] = pts[np.argmin(diff)]  # Top-right
    rect[3] = pts[np.argmax(diff)]  # Bottom-left
    return rect


def _lab_fg_score(
    img_bgr: np.ndarray, valid_mask: Optional[np.ndarray] = None
) -> np.ndarray:
    """
    Aydınlatma gradyanından bağımsız CIE Lab önplan skoru üretir.
    valid_mask verildiğinde yalnızca maske içindeki piksellerle arka plan düzlemi uydurulur
    (koyu kart veya eğri görüntü sınırları anahtar eşiğini bozamaz).
    """
    h, w = img_bgr.shape[:2]
    lab = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2LAB).astype(np.float32)
    scale = max(1, min(h, w) // 80)
    sw, sh = max(8, w // scale), max(8, h // scale)
    small = cv2.resize(lab, (sw, sh), interpolation=cv2.INTER_AREA)

    if valid_mask is not None:
        small_mask = cv2.resize(valid_mask, (sw, sh), interpolation=cv2.INTER_NEAREST)
        valid_px = small[small_mask > 0]
        if len(valid_px) >= 16:
            bg_l = float(np.median(valid_px[:, 0]))
            bg_a = float(np.median(valid_px[:, 1]))
            bg_b = float(np.median(valid_px[:, 2]))
            dist0 = np.sqrt(
                (small[:, :, 0] - bg_l) ** 2
                + 1.5 * (small[:, :, 1] - bg_a) ** 2
                + 1.5 * (small[:, :, 2] - bg_b) ** 2
            )
            dist0_valid = dist0[small_mask > 0]
            thr0 = max(14.0, float(np.percentile(dist0_valid, 55)))
            bg_mask = (small_mask > 0) & (dist0 <= thr0)
        else:
            bg_l = float(np.median(small[:, :, 0]))
            bg_a = float(np.median(small[:, :, 1]))
            bg_b = float(np.median(small[:, :, 2]))
            dist0 = np.sqrt(
                (small[:, :, 0] - bg_l) ** 2
                + 1.5 * (small[:, :, 1] - bg_a) ** 2
                + 1.5 * (small[:, :, 2] - bg_b) ** 2
            )
            bg_mask = dist0 <= max(14.0, float(np.percentile(dist0, 45)))
    else:
        bg_l = float(np.median(small[:, :, 0]))
        bg_a = float(np.median(small[:, :, 1]))
        bg_b = float(np.median(small[:, :, 2]))
        # Dış çerçevedeki baskın küme (en yakın %65) ile köşe dağınıklığını/koyu nesneyi dışla
        b_strip = np.concatenate(
            [
                small[:2, :, :].reshape(-1, 3),
                small[-2:, :, :].reshape(-1, 3),
                small[:, :2, :].reshape(-1, 3),
                small[:, -2:, :].reshape(-1, 3),
            ],
            axis=0,
        )
        if len(b_strip) >= 16:
            bl_med = np.median(b_strip, axis=0)
            b_dists = np.linalg.norm(b_strip - bl_med, axis=1)
            inlier_thr = float(np.percentile(b_dists, 65))
            inliers = b_strip[b_dists <= inlier_thr]
            if len(inliers) >= 12:
                in_med = np.median(inliers, axis=0)
                in_spread = float(np.percentile(np.linalg.norm(inliers - in_med, axis=1), 75))
                if in_spread < 28.0:
                    bg_l, bg_a, bg_b = float(in_med[0]), float(in_med[1]), float(in_med[2])

        dist0 = np.sqrt(
            (small[:, :, 0] - bg_l) ** 2
            + 1.5 * (small[:, :, 1] - bg_a) ** 2
            + 1.5 * (small[:, :, 2] - bg_b) ** 2
        )
        bg_mask = dist0 <= max(14.0, float(np.percentile(dist0, 45)))

    # 2 turlu IRLS 2D Kuadratik Aydınlatma Yüzeyi (1, x, y, x^2, xy, y^2):
    # Hem doğrusal pencere ışığı gradyanını hem de yuvarlak tavan lambası parlamasını / tablet gölgesini modelleyip çıkarır.
    sx_n = np.arange(sw, dtype=np.float32) / float(sw)
    sy_n = np.arange(sh, dtype=np.float32) / float(sh)
    gxx, gyy = np.meshgrid(sx_n, sy_n)

    def _fit_quad_small(mask_2d: np.ndarray) -> Tuple[np.ndarray, List[np.ndarray]]:
        ys_m, xs_m = np.where(mask_2d)
        if len(xs_m) < 20:
            return np.zeros_like(small), []
        x_v = xs_m.astype(np.float32) / float(sw)
        y_v = ys_m.astype(np.float32) / float(sh)
        A_q = np.column_stack([x_v, y_v, x_v * x_v, x_v * y_v, y_v * y_v, np.ones_like(x_v)])
        surf_s = np.zeros_like(small)
        coefs: List[np.ndarray] = []
        for ch_i in range(3):
            coef, _, _, _ = np.linalg.lstsq(A_q, small[ys_m, xs_m, ch_i], rcond=None)
            coefs.append(coef)
            surf_s[:, :, ch_i] = (
                coef[0] * gxx
                + coef[1] * gyy
                + coef[2] * (gxx * gxx)
                + coef[3] * (gxx * gyy)
                + coef[4] * (gyy * gyy)
                + coef[5]
            )
        return surf_s, coefs

    # 1. tur: kaba arka plan maskesi ile ilk yüzey; 2. tur: parlama kubbesi dahil masanın %78'ini kapsayan IRLS rafinasyonu
    surf1, coefs = _fit_quad_small(bg_mask)
    if coefs:
        r_dL = small[:, :, 0] - surf1[:, :, 0]
        r_da = small[:, :, 1] - surf1[:, :, 1]
        r_db = small[:, :, 2] - surf1[:, :, 2]
        res1 = np.sqrt(r_dL**2 + 1.5 * (r_da**2 + r_db**2))
        if valid_mask is not None:
            v_bool = small_mask > 0
            r_valid = res1[v_bool]
            if len(r_valid) >= 24:
                thr2 = max(18.0, min(42.0, float(np.percentile(r_valid, 78))))
                bg_mask2 = v_bool & (res1 <= thr2)
                _, coefs2 = _fit_quad_small(bg_mask2)
                if coefs2:
                    coefs = coefs2
        else:
            thr2 = max(18.0, min(38.0, float(np.percentile(res1, 62))))
            bg_mask2 = res1 <= thr2
            _, coefs2 = _fit_quad_small(bg_mask2)
            if coefs2:
                coefs = coefs2

    if not coefs:
        dL = lab[:, :, 0] - bg_l
        da = lab[:, :, 1] - bg_a
        db = lab[:, :, 2] - bg_b
        return np.sqrt(dL**2 + 2.2 * (da**2 + db**2))

    bg_plane = np.zeros_like(lab)
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    xn = xx / float(w)
    yn = yy / float(h)
    xn2 = xn * xn
    xnyn = xn * yn
    yn2 = yn * yn
    for ch in range(3):
        c_ = coefs[ch]
        bg_plane[:, :, ch] = c_[0] * xn + c_[1] * yn + c_[2] * xn2 + c_[3] * xnyn + c_[4] * yn2 + c_[5]

    dL = lab[:, :, 0] - bg_plane[:, :, 0]
    da = lab[:, :, 1] - bg_plane[:, :, 1]
    db = lab[:, :, 2] - bg_plane[:, :, 2]
    return np.sqrt(dL**2 + 2.2 * (da**2 + db**2))


def _fit_card_quad_gradient(card_cnt: np.ndarray, score: np.ndarray) -> np.ndarray:
    """
    Kartın 4 düz kenarını (yuvarlatılmış köşeler hariç orta %14..%86 bandı)
    Lab skor haritasının içe dönük yönlü gradyanı ile alt-piksel hassasiyetinde oturtur.
    Yumuşak düşen gölgeleri dışarıda bırakıp gerçek perspektif dörtgen köşelerini üretir.
    """
    h, w = score.shape[:2]
    rect = cv2.minAreaRect(card_cnt)
    box = order_points(cv2.boxPoints(rect).astype(np.float32))
    pts = card_cnt.reshape(-1, 2).astype(np.float32)
    center = box.mean(axis=0)

    score_s = cv2.GaussianBlur(score, (3, 3), 0.8)
    gx = cv2.Sobel(score_s, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(score_s, cv2.CV_32F, 0, 1, ksize=3)

    lines: List[Tuple[float, float, float, float]] = []
    for i in range(4):
        p0, p1 = box[i], box[(i + 1) % 4]
        v = p1 - p0
        L = float(np.linalg.norm(v))
        if L < 25.0:
            return box
        u = v / L
        n = np.array([-u[1], u[0]], dtype=np.float32)
        if float(np.dot(center - 0.5 * (p0 + p1), n)) < 0.0:
            n = -n

        rel = pts - p0
        t_c = rel @ u
        d_c = np.abs(rel @ n)
        sel = (t_c >= 0.14 * L) & (t_c <= 0.86 * L) & (d_c <= max(6.0, L * 0.08))
        if int(np.sum(sel)) >= 12:
            vx0, vy0, x00, y00 = cv2.fitLine(
                pts[sel], cv2.DIST_HUBER, 0, 0.01, 0.01
            ).flatten()
            u0 = np.array([vx0, vy0], dtype=np.float32)
            if float(np.dot(u0, u)) < 0.0:
                u0 = -u0
            n0 = np.array([-u0[1], u0[0]], dtype=np.float32)
            origin0 = np.array([x00, y00], dtype=np.float32)
            if float(np.dot(center - origin0, n0)) < 0.0:
                n0 = -n0
            q0 = origin0 + float(np.dot(p0 - origin0, u0)) * u0
            q1 = origin0 + float(np.dot(p1 - origin0, u0)) * u0
        else:
            q0, q1, n0 = p0, p1, n

        search_r = max(8, int(round(L * 0.025)))
        offsets = np.arange(-search_r, search_r + 1, dtype=np.float32)
        refined_pts: List[np.ndarray] = []
        for alpha in np.linspace(0.14, 0.86, 70):
            base = q0 * (1.0 - float(alpha)) + q1 * float(alpha)
            xs = base[0] + offsets * n0[0]
            ys = base[1] + offsets * n0[1]
            valid = (xs >= 1) & (xs < w - 2) & (ys >= 1) & (ys < h - 2)
            if int(np.sum(valid)) < 5:
                continue
            xi = np.round(xs[valid]).astype(int)
            yi = np.round(ys[valid]).astype(int)
            g_in = gx[yi, xi] * n0[0] + gy[yi, xi] * n0[1]
            pk = int(np.argmax(g_in))
            if float(g_in[pk]) > 15.0:
                sub = 0.0
                if 0 < pk < len(g_in) - 1:
                    a, b, d = float(g_in[pk - 1]), float(g_in[pk]), float(g_in[pk + 1])
                    denom = a - 2.0 * b + d
                    if abs(denom) > 1e-6:
                        sub = float(np.clip(0.5 * (a - d) / denom, -0.5, 0.5))
                refined_pts.append(base + (float(offsets[valid][pk]) + sub) * n0)

        if len(refined_pts) < 12:
            return box
        vx, vy, x0, y0 = cv2.fitLine(
            np.array(refined_pts, dtype=np.float32), cv2.DIST_HUBER, 0, 0.01, 0.01
        ).flatten()
        lines.append((float(vx), float(vy), float(x0), float(y0)))

    def _intersect(
        l1: Tuple[float, float, float, float],
        l2: Tuple[float, float, float, float],
    ) -> Optional[np.ndarray]:
        vx1, vy1, x1, y1 = l1
        vx2, vy2, x2, y2 = l2
        det = vx1 * (-vy2) - vy1 * (-vx2)
        if abs(det) < 1e-6:
            return None
        t1 = ((x2 - x1) * (-vy2) - (y2 - y1) * (-vx2)) / det
        return np.array([x1 + t1 * vx1, y1 + t1 * vy1], dtype=np.float32)

    raw_corners = [_intersect(lines[a], lines[b]) for a, b in [(3, 0), (0, 1), (1, 2), (2, 3)]]
    if any(c is None for c in raw_corners):
        return box

    corners = np.array(raw_corners, dtype=np.float32)
    max_side = max(float(np.linalg.norm(box[1] - box[0])), float(np.linalg.norm(box[3] - box[0])))
    if float(np.max(np.linalg.norm(corners - box, axis=1))) > max_side * 0.15:
        return box
    return order_points(corners)


def _binarize_foreground(gray: np.ndarray) -> np.ndarray:
    """Eski/yardımcı çağrılar için yerel arka plan duyarlı Otsu eşiklemesi."""
    blurred = cv2.GaussianBlur(gray, (5, 5), 0)
    h, w = blurred.shape[:2]
    margin_y = max(2, min(20, h // 20))
    margin_x = max(2, min(20, w // 20))
    border_pixels = np.concatenate([
        blurred[margin_y, margin_x : w - margin_x],
        blurred[h - 1 - margin_y, margin_x : w - margin_x],
        blurred[margin_y : h - margin_y, margin_x],
        blurred[margin_y : h - margin_y, w - 1 - margin_x],
    ])
    bg_median = float(np.median(border_pixels))
    if bg_median > 110.0:
        _, thresh = cv2.threshold(blurred, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    else:
        _, thresh = cv2.threshold(blurred, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    return thresh


def _find_card_pts_yolo(
    img: np.ndarray, yolo_weights_path: Optional[str]
) -> Optional[Tuple[np.ndarray, Tuple[int, int, int, int]]]:
    if not yolo_weights_path or not os.path.isfile(yolo_weights_path):
        return None
    try:
        from ultralytics import YOLO  # type: ignore

        model = YOLO(yolo_weights_path)
        results = model(img, verbose=False)
        if results and len(results[0].boxes) >= 2:
            boxes = results[0].boxes.xyxy.cpu().numpy()
            areas = (boxes[:, 2] - boxes[:, 0]) * (boxes[:, 3] - boxes[:, 1])
            sorted_idx = np.argsort(areas)[::-1]
            c_box = boxes[sorted_idx[0]]
            k_box = boxes[sorted_idx[1]]
            card_pts = order_points(
                np.array(
                    [
                        [c_box[0], c_box[1]],
                        [c_box[2], c_box[1]],
                        [c_box[2], c_box[3]],
                        [c_box[0], c_box[3]],
                    ],
                    dtype=np.float32,
                )
            )
            key_bbox = (
                int(k_box[0]),
                int(k_box[1]),
                int(k_box[2] - k_box[0]),
                int(k_box[3] - k_box[1]),
            )
            return card_pts, key_bbox
    except Exception:
        return None
    return None


def _find_card_contour_from_mask(
    mask: np.ndarray,
    h: int,
    w: int,
    min_area_frac: float,
    aspect_lo: float,
    aspect_hi: float,
    min_rect_ratio: float,
    prefer_iso_aspect: bool = True,
) -> Optional[np.ndarray]:
    mask_c = cv2.morphologyEx(
        mask, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (7, 7)), iterations=2
    )
    cnts, _ = cv2.findContours(mask_c, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    card_cnt = None
    best_score = -1.0
    for c in cnts:
        area = cv2.contourArea(c)
        if area < h * w * min_area_frac:
            continue
        bx, by, bw, bh = cv2.boundingRect(c)
        if bx <= 2 or by <= 2 or bx + bw >= w - 2 or by + bh >= h - 2:
            continue
        rect = cv2.minAreaRect(c)
        rw, rh = rect[1]
        if min(rw, rh) < 18:
            continue
        aspect = max(rw, rh) / min(rw, rh)
        rect_ratio = area / float(rw * rh)
        if aspect_lo <= aspect <= aspect_hi and rect_ratio >= min_rect_ratio:
            if prefer_iso_aspect:
                sv = area * rect_ratio * max(0.1, 1.0 - abs(aspect - 1.585) / 1.585)
            else:
                sv = area * rect_ratio
            if sv > best_score:
                best_score = sv
                card_cnt = c
    return card_cnt


def _detect_card_and_warp_metric(
    img: np.ndarray, yolo_weights_path: Optional[str] = None
) -> Tuple[np.ndarray, np.ndarray, float, np.ndarray, np.ndarray, float, str, np.ndarray]:
    """
    Referans kartı tespit edip 4 köşesini yönlü gradyanla alt-piksel hassasiyetinde oturtur,
    ardından kart çevresindeki çalışma penceresini izotropik metrik düzleme (1 px = 1/ppm mm) projekte eder.
    Dönüş: (metric_img, H, ppm, card_pts_orig, metric_card_pts, card_px_width, detector_used, inframe_mask)
    """
    h, w = img.shape[:2]
    detector_used = "OPENCV_METRIC_LAB"
    card_pts: Optional[np.ndarray] = None
    score = _lab_fg_score(img)

    yolo_hit = _find_card_pts_yolo(img, yolo_weights_path)
    if yolo_hit is not None:
        card_pts, _ = yolo_hit
        detector_used = "YOLOV8"
    else:
        thr_card = max(18.0, min(50.0, float(np.percentile(score, 50)) * 4.0 + 12.0))
        mask1 = (score > thr_card).astype(np.uint8) * 255
        card_cnt = _find_card_contour_from_mask(mask1, h, w, 0.015, 1.30, 1.95, 0.78, True)

        if card_cnt is None:
            card_cnt = _find_card_contour_from_mask(mask1, h, w, 0.008, 1.20, 2.05, 0.72, False)

        if card_cnt is None:
            # İkinci eşik denemesi: güçlü perspektif veya dağınık kenar için Otsu
            s_max = max(30.0, float(np.percentile(score, 99.5)))
            s_u8 = np.clip(score * (255.0 / s_max), 0, 255).astype(np.uint8)
            _, mask_otsu = cv2.threshold(s_u8, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
            card_cnt = _find_card_contour_from_mask(mask_otsu, h, w, 0.008, 1.15, 2.25, 0.68, False)

        if card_cnt is None:
            logger.warning("Card detection failed: shape=%s, score_p50=%.1f, score_p95=%.1f", img.shape, float(np.percentile(score, 50)), float(np.percentile(score, 95)))
            raise ValueError(
                "Görüntüde referans kart tespit edilemedi. "
                "Lütfen kartın tamamının kadraj içinde ve düz zeminde olduğundan emin olun."
            )
        card_pts = _fit_card_quad_gradient(card_cnt, score)

    w_px = float(np.linalg.norm(card_pts[1] - card_pts[0]) + np.linalg.norm(card_pts[2] - card_pts[3])) / 2.0
    h_px = float(np.linalg.norm(card_pts[3] - card_pts[0]) + np.linalg.norm(card_pts[2] - card_pts[1])) / 2.0

    # Kenar 0->1 her zaman kartın uzun kenarı (85.60 mm) olsun
    if w_px < h_px:
        card_pts = np.array([card_pts[1], card_pts[2], card_pts[3], card_pts[0]], dtype=np.float32)
        w_px, h_px = h_px, w_px

    if w_px <= 1.0:
        raise ValueError("Geçersiz referans kart piksel genişliği.")

    ppm = float(np.clip(w_px / ISO_CARD_WIDTH_MM, 8.0, 14.0))
    pad_x_mm = 135.0
    pad_y_mm = 145.0
    img_corners = np.array([[[0, 0], [w, 0], [w, h], [0, h]]], dtype=np.float32)

    def _compute_warp_window(cur_ppm: float) -> Tuple[np.ndarray, int, int, int, int]:
        dst_card = np.array(
            [
                [0.0, 0.0],
                [ISO_CARD_WIDTH_MM * cur_ppm, 0.0],
                [ISO_CARD_WIDTH_MM * cur_ppm, ISO_CARD_HEIGHT_MM * cur_ppm],
                [0.0, ISO_CARD_HEIGHT_MM * cur_ppm],
            ],
            dtype=np.float32,
        )
        H0_cur = cv2.getPerspectiveTransform(card_pts, dst_card)
        wc = cv2.perspectiveTransform(img_corners, H0_cur)[0]
        wc_min_x, wc_min_y = int(math.floor(float(wc[:, 0].min()))), int(math.floor(float(wc[:, 1].min())))
        wc_max_x, wc_max_y = int(math.ceil(float(wc[:, 0].max()))), int(math.ceil(float(wc[:, 1].max())))

        min_x = max(wc_min_x, -int(round(pad_x_mm * cur_ppm)))
        max_x = min(wc_max_x, int(round((ISO_CARD_WIDTH_MM + pad_x_mm) * cur_ppm)))
        min_y = max(wc_min_y, -int(round(pad_y_mm * cur_ppm)))
        max_y = min(wc_max_y, int(round((ISO_CARD_HEIGHT_MM + pad_y_mm) * cur_ppm)))

        # Kart alanı her zaman pencere içinde kalsın
        card_max_x = int(round(ISO_CARD_WIDTH_MM * cur_ppm))
        card_max_y = int(round(ISO_CARD_HEIGHT_MM * cur_ppm))
        if max_x - min_x < 100 or min_x > 0 or max_x < card_max_x:
            min_x = min(wc_min_x, -int(round(50.0 * cur_ppm)))
            max_x = max(wc_max_x, card_max_x + int(round(50.0 * cur_ppm)))
        if max_y - min_y < 100 or min_y > 0 or max_y < card_max_y:
            min_y = min(wc_min_y, -int(round(50.0 * cur_ppm)))
            max_y = max(wc_max_y, card_max_y + int(round(50.0 * cur_ppm)))
        return H0_cur, min_x, min_y, max_x, max_y

    H0, min_x, min_y, max_x, max_y = _compute_warp_window(ppm)
    max_dim = max(max_x - min_x, max_y - min_y)
    if max_dim > 3600:
        ppm = ppm * (3600.0 / float(max_dim))
        H0, min_x, min_y, max_x, max_y = _compute_warp_window(ppm)

    out_w = max(100, max_x - min_x)
    out_h = max(100, max_y - min_y)
    T = np.array([[1.0, 0.0, -float(min_x)], [0.0, 1.0, -float(min_y)], [0.0, 0.0, 1.0]], dtype=np.float64)
    H = T @ H0

    metric_img = cv2.warpPerspective(
        img,
        H,
        (out_w, out_h),
        flags=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_REPLICATE,
    )
    src_valid = np.full((h, w), 255, dtype=np.uint8)
    inframe_mask = cv2.warpPerspective(
        src_valid,
        H,
        (out_w, out_h),
        flags=cv2.INTER_NEAREST,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=0,
    )
    erode_px = max(6, int(round(0.8 * ppm)))
    inframe_mask = cv2.erode(
        inframe_mask,
        cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (erode_px * 2 + 1, erode_px * 2 + 1)),
    )
    metric_card_pts = cv2.perspectiveTransform(card_pts.reshape(1, 4, 2), H)[0]
    return metric_img, H, ppm, card_pts, metric_card_pts, w_px, detector_used, inframe_mask


def _pick_best_key_contour(
    fg_mask: np.ndarray,
    card_center: np.ndarray,
    ppm: float,
) -> Tuple[Optional[np.ndarray], List[Tuple[float, float, float]]]:
    h, w = fg_mask.shape[:2]
    cnts, _ = cv2.findContours(fg_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    best_cnt = None
    best_rank = -1e9
    summaries: List[Tuple[float, float, float]] = []

    for c in cnts:
        area_mm2 = cv2.contourArea(c) / (ppm * ppm)
        rect = cv2.minAreaRect(c)
        rw_mm = max(rect[1]) / ppm
        rh_mm = min(rect[1]) / ppm
        if area_mm2 >= 20.0:
            summaries.append((round(area_mm2, 1), round(rw_mm, 1), round(rh_mm, 1)))
        if not (80.0 <= area_mm2 <= 5000.0):
            continue
        bx, by, bw, bh = cv2.boundingRect(c)
        if bx <= 2 or by <= 2 or bx + bw >= w - 2 or by + bh >= h - 2:
            continue
        aspect = rw_mm / max(1.0, rh_mm)
        if 18.0 <= rw_mm <= 115.0 and 5.5 <= rh_mm <= 48.0 and aspect >= 1.15:
            cx, cy = rect[0]
            dist_mm = float(np.hypot(cx - card_center[0], cy - card_center[1])) / ppm
            # Makul anahtar alanı (200..2200 mm²) ve karta yakınlık tercih edilir
            size_bonus = 1000.0 if 200.0 <= area_mm2 <= 2200.0 else 0.0
            rank = size_bonus + min(area_mm2, 1800.0) - dist_mm * 3.0
            if rank > best_rank:
                best_rank = rank
                best_cnt = c

    summaries.sort(key=lambda t: t[0], reverse=True)
    return best_cnt, summaries[:5]


def _find_key_contour_in_metric(
    metric_img: np.ndarray,
    metric_card_pts: np.ndarray,
    ppm: float,
    inframe_mask: Optional[np.ndarray] = None,
) -> np.ndarray:
    """
    Metrik düzlemde referans kartı (+2.8mm güvenlik marjını) ve eğri görüntü sınırlarını
    maskeleyerek anahtarı 3 kademeli adaptif geçişle tespit eder.
    """
    h, w = metric_img.shape[:2]
    valid_mask = inframe_mask.copy() if inframe_mask is not None else np.full((h, w), 255, dtype=np.uint8)
    cv2.fillPoly(valid_mask, [metric_card_pts.astype(np.int32)], 0)
    m_px = max(4, int(round(2.8 * ppm)))
    valid_mask = cv2.erode(
        valid_mask, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (m_px * 2 + 1, m_px * 2 + 1))
    )

    score = _lab_fg_score(metric_img, valid_mask=valid_mask)
    v_s = score[valid_mask > 0]
    if len(v_s) == 0:
        raise ValueError("Referans kart dışında anahtar aranabilecek alan bulunamadı.")

    med_s = float(np.median(v_s))
    mad_s = float(np.median(np.abs(v_s - med_s))) + 1.0
    thr1 = max(12.0, min(30.0, med_s + 4.0 * mad_s))
    card_center = metric_card_pts.mean(axis=0)

    k_sz = max(5, int(round(ppm * 1.0)) | 1)
    k_cl = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k_sz, k_sz))

    # Geçiş 0: Yerel Morfolojik Aydınlatma Yüzeyi (28mm Closing/Opening + Lab renk farkı)
    # Tavan lambası parlamasını, çapraz ışık kubbelerini ve tablet gölgesini piksel bazında siler!
    try:
        lab_m = cv2.cvtColor(metric_img, cv2.COLOR_BGR2LAB).astype(np.float32)
        ds = max(1, int(round(ppm / 1.2)))
        sh_m, sw_m = max(16, h // ds), max(16, w // ds)
        s_valid = cv2.resize(valid_mask, (sw_m, sh_m), interpolation=cv2.INTER_NEAREST) > 0
        s_lab = cv2.resize(lab_m, (sw_m, sh_m), interpolation=cv2.INTER_AREA)
        if int(np.sum(s_valid)) >= 64:
            desk_med = np.median(s_lab[s_valid], axis=0)
            s_fill = s_lab.copy()
            s_fill[~s_valid] = desk_med
            k_bg_sz = max(21, int(round(28.0 * (ppm / ds))) | 1)
            k_bg = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k_bg_sz, k_bg_sz))
            if float(desk_med[0]) >= 105.0:
                bg_l_s = cv2.GaussianBlur(cv2.morphologyEx(s_fill[:, :, 0], cv2.MORPH_CLOSE, k_bg), (0, 0), 3.0)
                bg_l_full = cv2.resize(bg_l_s, (w, h), interpolation=cv2.INTER_LINEAR)
                dL_loc = np.maximum(0.0, bg_l_full - lab_m[:, :, 0])
            else:
                bg_l_s = cv2.GaussianBlur(cv2.morphologyEx(s_fill[:, :, 0], cv2.MORPH_OPEN, k_bg), (0, 0), 3.0)
                bg_l_full = cv2.resize(bg_l_s, (w, h), interpolation=cv2.INTER_LINEAR)
                dL_loc = np.maximum(0.0, lab_m[:, :, 0] - bg_l_full)
            bg_a_full = cv2.resize(cv2.GaussianBlur(s_fill[:, :, 1], (0, 0), 8.0), (w, h), interpolation=cv2.INTER_LINEAR)
            bg_b_full = cv2.resize(cv2.GaussianBlur(s_fill[:, :, 2], (0, 0), 8.0), (w, h), interpolation=cv2.INTER_LINEAR)
            loc_score = np.sqrt(
                dL_loc**2
                + 2.2 * ((lab_m[:, :, 1] - bg_a_full) ** 2 + (lab_m[:, :, 2] - bg_b_full) ** 2)
            )
            v_loc = loc_score[valid_mask > 0]
            loc_med = float(np.median(v_loc))
            loc_mad = float(np.median(np.abs(v_loc - loc_med))) + 1.0
            loc_thr = max(14.0, min(28.0, loc_med + 4.5 * loc_mad))
            fg0 = cv2.bitwise_and((loc_score > loc_thr).astype(np.uint8) * 255, valid_mask)
            fg0 = cv2.morphologyEx(fg0, cv2.MORPH_CLOSE, k_cl, iterations=1)
            cnt0, _ = _pick_best_key_contour(fg0, card_center, ppm)
            if cnt0 is not None:
                a0_mm2 = cv2.contourArea(cnt0) / (ppm * ppm)
                r0 = cv2.minAreaRect(cnt0)
                if a0_mm2 >= 220.0 and max(r0[1]) / ppm >= 28.0:
                    return cnt0
    except Exception:
        pass

    # Geçiş 1: Lab + Canny (parlak nikel/pirinç anahtarlar için)
    gray = cv2.cvtColor(metric_img, cv2.COLOR_BGR2GRAY)
    edges = cv2.Canny(cv2.GaussianBlur(gray, (5, 5), 0), 28, 90)
    edges_d = cv2.dilate(edges, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)), iterations=1)
    fg1 = cv2.bitwise_and(((score > thr1) | (edges_d > 0)).astype(np.uint8) * 255, valid_mask)
    fg1 = cv2.morphologyEx(fg1, cv2.MORPH_CLOSE, k_cl, iterations=1)
    best_cnt, sum1 = _pick_best_key_contour(fg1, card_center, ppm)
    if best_cnt is not None:
        return best_cnt

    # Geçiş 2: Yalnızca Lab skoru (dokulu ahşap/mermer masalarda Canny arka planı birleştirdiğinde)
    fg2 = cv2.bitwise_and((score > thr1).astype(np.uint8) * 255, valid_mask)
    fg2 = cv2.morphologyEx(fg2, cv2.MORPH_CLOSE, k_cl, iterations=1)
    best_cnt, sum2 = _pick_best_key_contour(fg2, card_center, ppm)
    if best_cnt is not None:
        return best_cnt

    # Geçiş 3: Maske içi Otsu (düşük kontrast / farklı aydınlatma için)
    s_max = max(25.0, float(np.percentile(v_s, 99.5)))
    v_u8 = np.clip(v_s * (255.0 / s_max), 0, 255).astype(np.uint8)
    otsu_val, _ = cv2.threshold(v_u8, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    thr3 = max(10.0, float(otsu_val) * s_max / 255.0)
    fg3 = cv2.bitwise_and((score > thr3).astype(np.uint8) * 255, valid_mask)
    fg3 = cv2.morphologyEx(fg3, cv2.MORPH_CLOSE, k_cl, iterations=1)
    best_cnt, sum3 = _pick_best_key_contour(fg3, card_center, ppm)
    if best_cnt is not None:
        return best_cnt

    logger.warning(
        "Key detection failed: metric_shape=%s ppm=%.2f med_s=%.2f mad_s=%.2f thr1=%.2f thr3=%.2f "
        "p1_top=%s p2_top=%s p3_top=%s",
        metric_img.shape,
        ppm,
        med_s,
        mad_s,
        thr1,
        thr3,
        sum1,
        sum2,
        sum3,
    )
    raise ValueError(
        "Görüntüde referans kart yanında anahtar tespit edilemedi. "
        "Lütfen anahtarın tamamının karttan en az 5mm uzakta ve kadraj içinde olduğundan emin olun."
    )


def detect_card_and_key(
    img: np.ndarray, yolo_weights_path: Optional[str] = None
) -> Tuple[np.ndarray, Tuple[int, int, int, int], str]:
    """
    Geriye dönük uyumlu yardımcı: Referans kartın 4 köşesini ve orijinal görüntüdeki
    anahtar bounding box (x, y, w, h) değerini döndürür.
    """
    metric_img, H, ppm, card_pts, metric_card_pts, _, detector_used, inframe_mask = (
        _detect_card_and_warp_metric(img, yolo_weights_path)
    )
    key_cnt = _find_key_contour_in_metric(metric_img, metric_card_pts, ppm, inframe_mask=inframe_mask)
    H_inv = np.linalg.inv(H)
    pts_orig = cv2.perspectiveTransform(key_cnt.reshape(-1, 1, 2).astype(np.float32), H_inv)
    kx, ky, kw, kh = cv2.boundingRect(pts_orig.astype(np.int32))
    return card_pts, (kx, ky, kw, kh), detector_used


def calibrate_and_rectify(
    img: np.ndarray, card_pts: np.ndarray
) -> Tuple[np.ndarray, np.ndarray, float, float]:
    """
    3x3 Homografi matrisi (cv2.getPerspectiveTransform) ve cv2.warpPerspective ile
    görüntüyü 90° dik düzleme oturtur ve ölçek katsayısı k = 85.60 / card_pixel_width hesaplar.
    """
    tl, tr, br, bl = card_pts

    width_top = float(np.linalg.norm(tr - tl))
    width_bottom = float(np.linalg.norm(br - bl))
    card_pixel_width = (width_top + width_bottom) / 2.0

    height_left = float(np.linalg.norm(bl - tl))
    height_right = float(np.linalg.norm(br - tr))
    card_pixel_height = (height_left + height_right) / 2.0

    if card_pixel_width < card_pixel_height:
        card_pixel_width, card_pixel_height = card_pixel_height, card_pixel_width

    if card_pixel_width <= 0:
        raise ValueError("Geçersiz referans kart piksel genişliği.")

    k = ISO_CARD_WIDTH_MM / card_pixel_width

    dst_pts = np.array(
        [
            [tl[0], tl[1]],
            [tl[0] + card_pixel_width, tl[1]],
            [tl[0] + card_pixel_width, tl[1] + card_pixel_height],
            [tl[0], tl[1] + card_pixel_height],
        ],
        dtype=np.float32,
    )

    homography_matrix = cv2.getPerspectiveTransform(card_pts, dst_pts)
    h_img, w_img = img.shape[:2]
    border_val = tuple(int(v) for v in img[0, 0])
    warped_img = cv2.warpPerspective(
        img,
        homography_matrix,
        (w_img, h_img),
        flags=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=border_val,
    )
    return warped_img, homography_matrix, k, card_pixel_width


def _segment_and_extract_edges(
    crop: np.ndarray, ppm: float
) -> Tuple[np.ndarray, np.ndarray, int, int, np.ndarray, np.ndarray, np.ndarray]:
    """
    Hizalanmış anahtar ROI üzerinde 4 aşamalı ışık/gölge-dirençli ön filtreleme ve kenar çıkarımı:
    1. Kenar-koruyucu Bilateral gürültü giderme (düşük kaliteli tablet kamera gürültüsünü temizler).
    2. Dış çerçeve piksellerine 2D kuadratik arka plan yüzeyi (L, a, b) uydurma — tavan lambası
       parlama kubbelerini, çapraz oda ışığını ve tablet gölgesini tamamen düzler.
    3. Işığı düzlenmiş görüntüde gölge-baskılamalı GrabCut + merkez-öncelikli kontur seçimi ile
       kusursuz anahtar kalıbı çıkarır.
    4. Yönlü dikey gradyan (dy_dist) ve parabolik alt-piksel enterpolasyonla diş profilini kilitler.
    Dönüş: (raw_mask, solid, x0, x1, y_top, y_bot, dx_dist)
    """
    ch_, cw_ = crop.shape[:2]
    # 1. Kenar koruyucu ince gürültü temizleme (0.7mm dar diş diplerini yuvarlamadan ISO gürültüsünü siler)
    crop_clean = cv2.bilateralFilter(crop, d=5, sigmaColor=18, sigmaSpace=14)
    lab = cv2.cvtColor(crop_clean, cv2.COLOR_BGR2LAB).astype(np.float32)

    # 2. Dış çerçeve (5 px halka) üzerinde 2D Kuadratik Arka Plan Yüzeyi uydurma
    bw_strip = max(3, min(6, min(ch_, cw_) // 12))
    border_mask = np.zeros((ch_, cw_), dtype=bool)
    border_mask[:bw_strip, :] = True
    border_mask[-bw_strip:, :] = True
    border_mask[:, :bw_strip] = True
    border_mask[:, -bw_strip:] = True

    by_i, bx_i = np.where(border_mask)
    b_px = lab[by_i, bx_i]
    bg0 = np.median(b_px, axis=0)
    b_d0 = np.sqrt(
        (b_px[:, 0] - bg0[0]) ** 2
        + 2.0 * ((b_px[:, 1] - bg0[1]) ** 2 + (b_px[:, 2] - bg0[2]) ** 2)
    )
    keep = b_d0 <= max(12.0, float(np.percentile(b_d0, 82)))
    if int(np.sum(keep)) < 24:
        keep = np.ones(len(bx_i), dtype=bool)

    bx_k = bx_i[keep].astype(np.float32) / float(cw_)
    by_k = by_i[keep].astype(np.float32) / float(ch_)
    A_b = np.column_stack([bx_k, by_k, bx_k * bx_k, bx_k * by_k, by_k * by_k, np.ones_like(bx_k)])

    yy, xx = np.mgrid[0:ch_, 0:cw_].astype(np.float32)
    xn = xx / float(cw_)
    yn = yy / float(ch_)
    xn2, xnyn, yn2 = xn * xn, xn * yn, yn * yn

    bg_surf = np.zeros_like(lab)
    for ch_i in range(3):
        coef, _, _, _ = np.linalg.lstsq(A_b, lab[by_i[keep], bx_i[keep], ch_i], rcond=None)
        bg_surf[:, :, ch_i] = (
            coef[0] * xn
            + coef[1] * yn
            + coef[2] * xn2
            + coef[3] * xnyn
            + coef[4] * yn2
            + coef[5]
        )

    dL = lab[:, :, 0] - bg_surf[:, :, 0]
    da = lab[:, :, 1] - bg_surf[:, :, 1]
    db = lab[:, :, 2] - bg_surf[:, :, 2]
    chroma = np.sqrt(da**2 + db**2)
    dist = np.sqrt(dL**2 + 2.5 * (da**2 + db**2))

    b_dist = dist[by_i[keep], bx_i[keep]]
    b_p95 = float(np.percentile(b_dist, 95))
    thr_lo = max(12.0, min(26.0, b_p95 + 7.5))

    # Işığı düzlenmiş (stüdyo kutusu gibi homojen zeminli) BGR görüntü — GrabCut ve Canny için
    lab_flat = lab.copy()
    lab_flat[:, :, 0] = np.clip(215.0 + dL, 0.0, 255.0)
    lab_flat[:, :, 1] = np.clip(128.0 + da, 0.0, 255.0)
    lab_flat[:, :, 2] = np.clip(128.0 + db, 0.0, 255.0)
    crop_flat = cv2.cvtColor(lab_flat.astype(np.uint8), cv2.COLOR_LAB2BGR)

    gray = cv2.cvtColor(crop_flat, cv2.COLOR_BGR2GRAY)
    g_blur = cv2.GaussianBlur(gray, (3, 3), 0.7)
    # Gürültüye duyarlı adaptif Canny (tablet kamera gürültüsünü arka planda patlatmaz)
    gx_f = cv2.Sobel(g_blur, cv2.CV_32F, 1, 0, ksize=3)
    gy_f = cv2.Sobel(g_blur, cv2.CV_32F, 0, 1, ksize=3)
    g_mag = np.sqrt(gx_f**2 + gy_f**2)
    b_grad_p95 = float(np.percentile(g_mag[border_mask], 95))
    canny_lo = max(25.0, min(70.0, b_grad_p95 * 1.35))
    canny_hi = max(75.0, min(160.0, canny_lo * 2.5))
    edges = cv2.Canny(g_blur, canny_lo, canny_hi)
    edges_d = cv2.dilate(edges, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3)), iterations=1)

    raw_fg = (dist > thr_lo).astype(np.uint8) * 255
    m = ((dist > thr_lo) | (edges_d > 0)).astype(np.uint8) * 255
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)), iterations=1)

    cnts, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    if not cnts:
        raise DimpleKeyHardwareError("Anahtar silüeti ayrıştırılamadı.")

    # Merkezdeki anahtar konturunu seç (köşe parlama/gölge parçalarının anahtarı çalmasını engelle)
    def _pick_center_contour(contours_list: List[np.ndarray]) -> np.ndarray:
        interior_c = [
            c
            for c in contours_list
            if cv2.contourArea(c) > 50
            and not (
                cv2.boundingRect(c)[0] <= 1
                or cv2.boundingRect(c)[1] <= 1
                or cv2.boundingRect(c)[0] + cv2.boundingRect(c)[2] >= cw_ - 2
                or cv2.boundingRect(c)[1] + cv2.boundingRect(c)[3] >= ch_ - 2
            )
        ]
        pool = interior_c if interior_c else contours_list
        cx_mid, cy_mid = cw_ * 0.5, ch_ * 0.5

        def _score_c(c: np.ndarray) -> float:
            area = float(cv2.contourArea(c))
            bx_, by_, bw_, bh_ = cv2.boundingRect(c)
            dc = math.hypot((bx_ + bw_ * 0.5) - cx_mid, (by_ + bh_ * 0.5) - cy_mid)
            return area / (1.0 + dc / max(20.0, cw_ * 0.25))

        return max(pool, key=_score_c)

    main = _pick_center_contour(cnts)
    solid = np.zeros_like(m)
    cv2.drawContours(solid, [main], -1, 255, -1)

    # 3. Gölge-baskılamalı GrabCut kalıp iyileştirme (parlama deliklerini kapatır, yumuşak masa gölgesini atar)
    area_init = float(cv2.countNonZero(solid))
    if area_init > 200 and min(ch_, cw_) >= 30:
        try:
            k_er = max(3, int(round(1.25 * ppm)) | 1)
            k_di = max(5, int(round(2.0 * ppm)) | 1)
            core_fg = cv2.erode(solid, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k_er, k_er)))
            outer_ring = cv2.dilate(solid, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k_di, k_di)))
            core_vals = dist[core_fg > 0]
            if len(core_vals) >= 40:
                core_med = float(np.median(core_vals))
                gc_mask = np.full((ch_, cw_), cv2.GC_PR_BGD, dtype=np.uint8)
                gc_mask[outer_ring == 0] = cv2.GC_BGD
                gc_mask[border_mask] = cv2.GC_BGD
                gc_mask[solid > 0] = cv2.GC_PR_FGD
                # Renksiz zayıf düşen gölge adaylarını olası arka plana işaretle
                shadow_cand = (
                    (solid > 0)
                    & (core_fg == 0)
                    & (dL < -4.0)
                    & (chroma < 3.5)
                    & (dist < 0.60 * core_med)
                )
                gc_mask[shadow_cand] = cv2.GC_PR_BGD
                gc_mask[(core_fg > 0) & (dist > thr_lo * 0.90)] = cv2.GC_FGD

                if np.any(gc_mask == cv2.GC_FGD) and np.any(gc_mask == cv2.GC_BGD):
                    bgd_m = np.zeros((1, 65), np.float64)
                    fgd_m = np.zeros((1, 65), np.float64)
                    cv2.grabCut(crop_flat, gc_mask, None, bgd_m, fgd_m, 2, cv2.GC_INIT_WITH_MASK)
                    gc_bin = np.where((gc_mask == cv2.GC_FGD) | (gc_mask == cv2.GC_PR_FGD), 255, 0).astype(np.uint8)
                    gc_cnts, _ = cv2.findContours(gc_bin, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
                    if gc_cnts:
                        gc_main = _pick_center_contour(gc_cnts)
                        gc_solid = np.zeros_like(solid)
                        cv2.drawContours(gc_solid, [gc_main], -1, 255, -1)
                        area_gc = float(cv2.countNonZero(gc_solid))
                        if 0.55 * area_init <= area_gc <= 1.20 * area_init:
                            solid = gc_solid
        except Exception:
            pass

    dist_s = cv2.GaussianBlur(dist, (3, 3), 0.7)
    dy_dist = cv2.Sobel(dist_s, cv2.CV_32F, 0, 1, ksize=3)
    dx_dist = cv2.Sobel(dist_s, cv2.CV_32F, 1, 0, ksize=3)
    chroma_s = cv2.GaussianBlur(chroma, (3, 3), 0.7)
    dy_chroma = cv2.Sobel(chroma_s, cv2.CV_32F, 0, 1, ksize=3)
    dy_gray = np.abs(cv2.Sobel(g_blur, cv2.CV_32F, 0, 1, ksize=3))

    valid_cols = np.where(np.any(solid > 0, axis=0))[0]
    if len(valid_cols) < 20:
        raise DimpleKeyHardwareError("Yetersiz 2D anahtar profili: Anahtar silüeti çok kısa.")

    x0 = int(valid_cols[0])
    x1 = int(valid_cols[-1])
    yt = np.zeros(x1 - x0 + 1, dtype=np.float64)
    yb = np.zeros(x1 - x0 + 1, dtype=np.float64)
    for idx, c in enumerate(range(x0, x1 + 1)):
        fg_rows = np.where(solid[:, c] > 0)[0]
        if len(fg_rows) > 0:
            yt[idx] = float(fg_rows[0])
            yb[idx] = float(fg_rows[-1])
        elif idx > 0:
            yt[idx] = yt[idx - 1]
            yb[idx] = yb[idx - 1]

    # Yumuşak düşen gölgeleri tamamen geçip gerçek metal kenara oturmak için içe doğru 2.0mm arama
    w_out = max(2, int(round(0.35 * ppm)))
    w_in = max(4, int(round(2.0 * ppm)))
    for i, c in enumerate(range(x0, x1 + 1)):
        mid_y = int(round(0.5 * (yt[i] + yb[i])))

        # Üst kenar: dışarıdan içeriye (+dy_dist maksimumu)
        y_c = int(round(yt[i]))
        lo = max(1, y_c - w_out)
        hi = min(ch_ - 2, y_c + w_in + 1)
        hi = min(hi, max(lo + 3, mid_y))
        if hi > lo + 2:
            prof = dy_dist[lo:hi, c]
            pk = int(np.argmax(prof))
            y_best: Optional[float] = None
            if float(prof[pk]) > 8.0:
                off = 0.0
                if 0 < pk < len(prof) - 1:
                    a, b, d = float(prof[pk - 1]), float(prof[pk]), float(prof[pk + 1])
                    denom = a - 2.0 * b + d
                    if abs(denom) > 1e-6:
                        off = float(np.clip(0.5 * (a - d) / denom, -0.5, 0.5))
                y_best = lo + pk + off
                # Renksiz (chroma≈0) ve yerel namlu ortasından belirgin zayıf yumuşak gölgede kalmışsa iç metal sınırına otur
                y_chk = int(np.clip(round(y_best), 0, ch_ - 1))
                local_metal_dist = max(20.0, float(dist_s[mid_y, c]))
                if (
                    float(prof[pk]) < 45.0
                    and float(chroma[y_chk, c]) < 1.5
                    and float(dist_s[y_chk, c]) < 0.85 * local_metal_dist
                    and y_chk + 1 < hi
                ):
                    c_prof = dy_chroma[y_chk:hi, c]
                    pk_c = int(np.argmax(c_prof))
                    if float(c_prof[pk_c]) >= 3.2:
                        y_best = float(y_chk + pk_c)
            else:
                pg = dy_gray[lo:hi, c]
                pk2 = int(np.argmax(pg))
                if float(pg[pk2]) > 15.0:
                    y_best = float(lo + pk2)
            if y_best is not None:
                yt[i] = y_best

        # Alt kenar: içeriden dışarıya (-dy_dist maksimumu)
        y_c = int(round(yb[i]))
        lo = max(1, y_c - w_in)
        hi = min(ch_ - 2, y_c + w_out + 1)
        lo = max(lo, min(hi - 3, mid_y))
        if hi > lo + 2:
            prof = -dy_dist[lo:hi, c]
            pk = int(np.argmax(prof))
            y_best = None
            if float(prof[pk]) > 8.0:
                off = 0.0
                if 0 < pk < len(prof) - 1:
                    a, b, d = float(prof[pk - 1]), float(prof[pk]), float(prof[pk + 1])
                    denom = a - 2.0 * b + d
                    if abs(denom) > 1e-6:
                        off = float(np.clip(0.5 * (a - d) / denom, -0.5, 0.5))
                y_best = lo + pk + off
                y_chk = int(np.clip(round(y_best), 0, ch_ - 1))
                local_metal_dist = max(20.0, float(dist_s[mid_y, c]))
                if (
                    float(prof[pk]) < 45.0
                    and float(chroma[y_chk, c]) < 1.5
                    and float(dist_s[y_chk, c]) < 0.85 * local_metal_dist
                    and lo < y_chk
                ):
                    c_prof = -dy_chroma[lo : y_chk + 1, c]
                    pk_c = int(np.argmax(c_prof))
                    if float(c_prof[pk_c]) >= 3.2:
                        y_best = float(lo + pk_c)
            else:
                pg = dy_gray[lo:hi, c]
                pk2 = int(np.argmax(pg))
                if float(pg[pk2]) > 15.0:
                    y_best = float(lo + pk2)
            if y_best is not None:
                yb[i] = y_best

    yt = median_filter(yt, size=3)
    yb = median_filter(yb, size=3)
    return raw_fg, solid, x0, x1, yt, yb, dx_dist


def _ocr_glyph_norm(token: str) -> str:
    """Kabartma metal üzerindeki OCR harf/rakam karışıklıklarını normalize eder."""
    table = str.maketrans({"0": "O", "1": "I", "5": "S", "8": "B", "-": ""})
    return token.translate(table)


def detect_key_brand_from_bow(roi_bgr: np.ndarray, shoulder_offset: int) -> Optional[str]:
    """
    Anahtarın baş (bow) kısmındaki kabartma/baskı yazıyı (örn. BAY-TEC, KALE, YALE, ABUS, SCHLAGE)
    çoklu kontrast (CLAHE, unsharp mask, ters kontrast, iç baş kırpma) + RapidOCR
    ve çoklu görünüm oylamalı bulanık eşleştirme ile yüksek doğrulukla tanır.
    """
    ocr = _get_ocr_engine()
    if ocr is None:
        return None

    h_roi, w_roi = roi_bgr.shape[:2]
    bow_end = max(shoulder_offset, min(w_roi, int(w_roi * 0.52)))
    if bow_end < 15 or h_roi < 15:
        return None

    bow_crop = roi_bgr[:, :bow_end]
    pad_x = max(2, int(bow_crop.shape[1] * 0.14))
    pad_y = max(2, int(bow_crop.shape[0] * 0.10))
    inner_crop = bow_crop[pad_y : max(pad_y + 10, h_roi - pad_y), pad_x:bow_end]

    def _build_enhanced(crop_bgr: np.ndarray) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        sc = 4.0 if crop_bgr.shape[1] < 200 else 2.5
        up = cv2.resize(crop_bgr, (0, 0), fx=sc, fy=sc, interpolation=cv2.INTER_CUBIC)
        gray = cv2.cvtColor(up, cv2.COLOR_BGR2GRAY)
        clahe_g = cv2.createCLAHE(clipLimit=3.5, tileGridSize=(8, 8)).apply(gray)
        blur = cv2.GaussianBlur(clahe_g, (0, 0), 2.0)
        sharp_g = cv2.addWeighted(clahe_g, 1.8, blur, -0.8, 0)
        clahe_bgr = cv2.cvtColor(clahe_g, cv2.COLOR_GRAY2BGR)
        sharp_bgr = cv2.cvtColor(sharp_g, cv2.COLOR_GRAY2BGR)
        sharp_inv_bgr = cv2.cvtColor(255 - sharp_g, cv2.COLOR_GRAY2BGR)
        return up, clahe_bgr, sharp_bgr, sharp_inv_bgr

    full_up, _, full_sharp, full_sharp_inv = _build_enhanced(bow_crop)
    _, inner_clahe, inner_sharp, _ = _build_enhanced(inner_crop)

    candidates = [
        full_up,
        cv2.rotate(full_up, cv2.ROTATE_90_CLOCKWISE),
        cv2.rotate(full_up, cv2.ROTATE_90_COUNTERCLOCKWISE),
        full_sharp,
        cv2.rotate(full_sharp, cv2.ROTATE_90_CLOCKWISE),
        cv2.rotate(full_sharp, cv2.ROTATE_90_COUNTERCLOCKWISE),
        cv2.rotate(full_sharp, cv2.ROTATE_180),
        cv2.rotate(full_sharp_inv, cv2.ROTATE_90_CLOCKWISE),
        cv2.rotate(full_sharp_inv, cv2.ROTATE_90_COUNTERCLOCKWISE),
        inner_clahe,
        cv2.rotate(inner_clahe, cv2.ROTATE_90_CLOCKWISE),
        cv2.rotate(inner_clahe, cv2.ROTATE_90_COUNTERCLOCKWISE),
        cv2.rotate(inner_sharp, cv2.ROTATE_90_CLOCKWISE),
        cv2.rotate(inner_sharp, cv2.ROTATE_90_COUNTERCLOCKWISE),
    ]

    detected: List[Tuple[str, float]] = []
    for cand in candidates:
        try:
            res, _ = ocr(cand)
            if not res:
                continue
            cand_tokens: List[str] = []
            cand_confs: List[float] = []
            for line in res:
                txt = str(line[1]).upper().strip()
                conf = float(line[2]) if len(line) > 2 else 0.5
                cleaned = re.sub(r"[^A-Z0-9\-]", "", txt)
                if len(cleaned) >= 2:
                    cand_tokens.append(cleaned)
                    cand_confs.append(conf)
                if len(cleaned) >= 3:
                    detected.append((cleaned, conf))
                    norm_tok = _ocr_glyph_norm(cleaned)
                    # Yüksek güvenli birebir marka eşleşmesinde erken çık (hız optimizasyonu)
                    if conf >= 0.78 and (cleaned in KNOWN_KEY_BRANDS or norm_tok in KNOWN_KEY_BRANDS):
                        return KNOWN_KEY_BRANDS.get(cleaned) or KNOWN_KEY_BRANDS[norm_tok]
            # Parçalanmış marka metinlerini birleştir (örn. "BAY" + "TEC" -> "BAYTEC")
            if len(cand_tokens) >= 2:
                joined = "".join(cand_tokens)
                if 4 <= len(joined) <= 14:
                    avg_c = float(np.mean(cand_confs))
                    detected.append((joined, avg_c))
                    norm_j = _ocr_glyph_norm(joined)
                    if avg_c >= 0.72 and norm_j in KNOWN_KEY_BRANDS:
                        return KNOWN_KEY_BRANDS[norm_j]
        except Exception:
            continue

    # 1. Tam veya alt-dize (substring) marka eşleşmesi
    for token, _ in detected:
        norm_tok = _ocr_glyph_norm(token)
        if token in KNOWN_KEY_BRANDS:
            return KNOWN_KEY_BRANDS[token]
        if norm_tok in KNOWN_KEY_BRANDS:
            return KNOWN_KEY_BRANDS[norm_tok]
        for key_pat, canonical in KNOWN_KEY_BRANDS.items():
            if len(key_pat) >= 4 and key_pat in norm_tok:
                return canonical

    # 2. Çoklu görünüm oylamalı bulanık marka eşleştirme
    brand_stats: Dict[str, Tuple[float, int]] = {}  # canonical -> (max_ratio, vote_count)
    for token, _ in detected:
        norm_tok = _ocr_glyph_norm(token)
        if len(norm_tok) < 3:
            continue
        best_for_tok_brand: Optional[str] = None
        best_for_tok_score: float = 0.0
        for key_pat, canonical in KNOWN_KEY_BRANDS.items():
            if len(key_pat) < 4:
                continue  # 3 harfli markalar (ITO, BKS, DAF, HOK, DOM, JMA) yanlış bulanık eşleşmesin
            ratio = difflib.SequenceMatcher(None, norm_tok, key_pat).ratio()
            if ratio > best_for_tok_score:
                best_for_tok_score = ratio
                best_for_tok_brand = canonical
        if best_for_tok_brand and best_for_tok_score >= 0.64:
            prev_max, prev_votes = brand_stats.get(best_for_tok_brand, (0.0, 0))
            brand_stats[best_for_tok_brand] = (
                max(prev_max, best_for_tok_score),
                prev_votes + 1,
            )

    if brand_stats:
        best_brand, (max_ratio, votes) = max(
            brand_stats.items(),
            key=lambda kv: kv[1][0] + min(0.12, kv[1][1] * 0.03),
        )
        if max_ratio >= 0.72 or (max_ratio >= 0.66 and votes >= 2 and len(best_brand) >= 5):
            return best_brand

    # 3. Veritabanında olmayan bilinmeyen markalar için en tutarlı ve yüksek güvenli okuma
    alpha_counts: Dict[str, Tuple[int, float]] = {}
    for token, conf in detected:
        letters = sum(ch.isalpha() for ch in token)
        if len(token) >= 3 and letters / max(1, len(token)) >= 0.70:
            cnt, best_c = alpha_counts.get(token, (0, 0.0))
            alpha_counts[token] = (cnt + 1, max(best_c, conf))
    if alpha_counts:
        return max(alpha_counts.items(), key=lambda kv: (kv[1][0], kv[1][1], len(kv[0])))[0]

    return None


def _check_for_dimple_key(
    blade_mask: np.ndarray,
    blade_height_variation_mm: float,
    profile_type: str,
) -> None:
    """
    Z ekseninde çukurları olan bilyalı anahtarları (dimple key) tespit eder.
    Yalnızca namlu (blade) bölgesinin doldurulmamış (un-filled) maskesini inceler;
    anahtar başındaki (bow) marka kabartmalarını veya tırtıklı desenleri bilya çukuru olarak algılamaz.
    """
    if profile_type.strip().upper() in {"DIMPLE", "BILYALI", "DIMPLE-KEY"}:
        raise DimpleKeyHardwareError(
            "Donanım Kısıtlaması: Z ekseninde çukurları olan bilyalı anahtar (Dimple Key) "
            "2D optik profilometri ile kesilemez."
        )

    # Eğer namlu kenarında gerçek diş kesimleri varsa (> 0.40 mm), bilyalı anahtar değildir
    if blade_height_variation_mm >= 0.40:
        return

    contours, hierarchy = cv2.findContours(
        blade_mask, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE
    )
    if hierarchy is not None:
        internal_holes = 0
        for idx, h_info in enumerate(hierarchy[0]):
            parent_idx = h_info[3]
            if parent_idx != -1:
                area = cv2.contourArea(contours[idx])
                peri = cv2.arcLength(contours[idx], True)
                if area > 12 and peri > 0:
                    circularity = 4.0 * np.pi * area / (peri * peri)
                    if circularity > 0.60:
                        internal_holes += 1
        if internal_holes >= 3:
            raise DimpleKeyHardwareError(
                f"Donanım Kısıtlaması: Anahtar namlusunda {internal_holes} adet Z-eksenli bilya çukuru tespit edildi."
            )


def _extract_aligned_key_metrics(
    metric_img: np.ndarray,
    key_cnt: np.ndarray,
    ppm: float,
    profile_type: str = "AUTO",
) -> Tuple[List[float], List[float], np.ndarray, Optional[str], Dict[str, Any], np.ndarray]:
    """
    Metrik düzlemde tespit edilen anahtarı yataya döndürür, düz sırt (spine) eksenine
    hassas hizalar ve tüm ölçümleri (X=0 omuz, sırt referanslı namlu eni, kesim derinlikleri,
    kalan et kalınlıkları, yatay X ve ΔX) çıkarır.
    """
    rect = cv2.minAreaRect(key_cnt)
    (cx, cy), (rw, rh), ang = rect
    if rw < rh:
        ang += 90.0
        rw, rh = rh, rw

    pad = int(round(6.0 * ppm))
    cw = max(40, int(round(rw)) + 2 * pad)
    ch = max(40, int(round(rh)) + 2 * pad)
    M = cv2.getRotationMatrix2D((cx, cy), ang, 1.0)
    M[0, 2] += cw / 2.0 - cx
    M[1, 2] += ch / 2.0 - cy
    roi = cv2.warpAffine(metric_img, M, (cw, ch), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)

    raw_fg, solid, x0, x1, yt, yb, dx_dist = _segment_and_extract_edges(roi, ppm)
    hs = yb - yt
    # Baş (bow) sağdaysa 180° çevir (yazı yönü OCR için korunur)
    if float(np.median(hs[2 * len(hs) // 3 :])) > float(np.median(hs[: len(hs) // 3])) * 1.25:
        roi = cv2.rotate(roi, cv2.ROTATE_180)
        raw_fg, solid, x0, x1, yt, yb, dx_dist = _segment_and_extract_edges(roi, ppm)

    # Düz sırt (spine) hattına hassas hizalama (yuvarlak baş + ince namlu minAreaRect eğimini ±35°'ye kadar düzeltir)
    for _ in range(3):
        n_cur = len(yt)
        b0, b1 = int(n_cur * 0.56), int(n_cur * 0.88)
        if b1 <= b0 + 5:
            break
        xs_b = np.arange(b0, b1, dtype=np.float32)

        def _fit_edge_res(ys_arr: np.ndarray) -> Tuple[float, float]:
            pts_e = np.column_stack([xs_b, ys_arr[b0:b1]]).astype(np.float32)
            vx, vy, lx, ly = cv2.fitLine(pts_e, cv2.DIST_HUBER, 0, 0.01, 0.01).flatten()
            sl = float(vy / (vx + 1e-9))
            res = float(np.percentile(np.abs(ys_arr[b0:b1] - (ly + sl * (xs_b - lx))), 85))
            return sl, res

        s_top, r_top = _fit_edge_res(yt)
        s_bot, r_bot = _fit_edge_res(yb)
        fine_deg = math.degrees(math.atan(s_bot if r_bot < r_top else s_top))
        if 0.10 < abs(fine_deg) < 35.0:
            M2 = cv2.getRotationMatrix2D((roi.shape[1] / 2.0, roi.shape[0] / 2.0), fine_deg, 1.0)
            roi = cv2.warpAffine(
                roi, M2, (roi.shape[1], roi.shape[0]), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE
            )
            raw_fg, solid, x0, x1, yt, yb, dx_dist = _segment_and_extract_edges(roi, ppm)
        else:
            break

    h_total_mm = (yb - yt) / ppm
    n = len(h_total_mm)
    b0, b1 = int(n * 0.56), int(n * 0.88)
    top_var = float(np.percentile(yt[b0:b1], 95) - np.percentile(yt[b0:b1], 5))
    bot_var = float(np.percentile(yb[b0:b1], 95) - np.percentile(yb[b0:b1], 5))
    teeth_on_top = top_var >= bot_var

    # Düz sırt referans satırı (y_spine_ref): omuz tarafındaki sırt kavisinin namlu enini şişirmesini önler!
    spine_edge = yb if teeth_on_top else yt
    y_spine_ref = float(np.median(spine_edge[b0:b1]))
    h_from_spine_mm = (
        (y_spine_ref - yt) / ppm if teeth_on_top else (yb - y_spine_ref) / ppm
    )

    # Omuz (X=0) tespiti: yaka çıkıntısı düşüş bölgesi + dik omuz için -dx_dist gradyan tepesi
    bow_peak_idx = int(np.argmax(h_total_mm[: max(10, int(n * 0.55))]))
    blade_h_est = float(np.percentile(h_from_spine_mm[b0:b1], 95))
    last_collar_idx = bow_peak_idx
    for i in range(bow_peak_idx, int(n * 0.62)):
        if h_from_spine_mm[i] > blade_h_est + 0.70:
            last_collar_idx = i

    if teeth_on_top:
        blade_edge_row = y_spine_ref - blade_h_est * ppm
        ov_y1 = max(1, int(round(blade_edge_row - 1.8 * ppm)))
        ov_y2 = max(ov_y1 + 2, int(round(blade_edge_row - 0.35 * ppm)))
    else:
        blade_edge_row = y_spine_ref + blade_h_est * ppm
        ov_y1 = min(roi.shape[0] - 3, int(round(blade_edge_row + 0.35 * ppm)))
        ov_y2 = min(roi.shape[0] - 1, max(ov_y1 + 2, int(round(blade_edge_row + 1.8 * ppm))))

    lo_s = max(bow_peak_idx, last_collar_idx - int(round(1.8 * ppm)))
    hi_s = min(int(n * 0.65), last_collar_idx + int(round(0.8 * ppm)))
    h_sm = gaussian_filter1d(h_from_spine_mm, sigma=max(0.8, 0.12 * ppm))
    dh = np.gradient(h_sm)
    if hi_s > lo_s + 2 and ov_y2 > ov_y1:
        c_lo = max(0, x0 + lo_s)
        c_hi = min(dx_dist.shape[1], x0 + hi_s)
        if c_hi > c_lo + 2:
            ov_prof = np.mean(-dx_dist[ov_y1:ov_y2, c_lo:c_hi], axis=0)
            pk_ov = int(np.argmax(ov_prof))
            if float(ov_prof[pk_ov]) > 18.0:
                shoulder_idx = lo_s + pk_ov
            else:
                shoulder_idx = lo_s + int(np.argmin(dh[lo_s:hi_s]))
        else:
            shoulder_idx = lo_s + int(np.argmin(dh[lo_s:hi_s]))
    else:
        shoulder_idx = last_collar_idx

    bh = h_from_spine_mm[shoulder_idx:]
    b_top = yt[shoulder_idx:]
    b_bot = yb[shoulder_idx:]
    blade_len_mm = float(len(bh) / ppm)

    if len(bh) < max(15, int(round(6.0 * ppm))):
        raise DimpleKeyHardwareError(
            "Omuz (X=0) referansından sonra yeterli namlu profili bulunamadı."
        )

    # Doldurulmamış namlu maskesi üzerinde bilyalı anahtar (dimple) kontrolü
    blade_raw_mask = raw_fg[:, x0 + shoulder_idx : x1 + 1]
    active_prelim = max(12, int(len(bh) * 0.86))
    blade_variation_mm = float(
        np.percentile(bh[:active_prelim], 95) - np.percentile(bh[:active_prelim], 5)
    )
    _check_for_dimple_key(blade_raw_mask, blade_variation_mm, profile_type)

    # Kesilmemiş namlu eni (Uncut Blade Width):
    # İlk diş derin olsa bile (örn. rand_6), [0.25mm .. 2.2mm] aralığındaki düz boyun örneklerini yakala!
    bh_sm = gaussian_filter1d(bh, sigma=max(0.8, 0.12 * ppm))
    dbh = np.gradient(bh_sm) * ppm
    neck_start = max(1, int(round(0.25 * ppm)))
    neck_end = min(len(bh), int(round(2.2 * ppm)))
    neck_samples = [
        float(bh[i])
        for i in range(neck_start, neck_end)
        if abs(float(dbh[i])) < 0.35 and float(bh[i]) <= blade_h_est + 1.0
    ]
    body_s = min(len(bh) - 1, int(round(1.5 * ppm)))
    body_e = max(body_s + 2, int(len(bh) * 0.86))
    body_max_w = float(np.percentile(bh[body_s:body_e], 97))
    if len(neck_samples) >= 3:
        neck_w = float(np.percentile(neck_samples, 85))
        blade_w = max(neck_w, body_max_w)
    else:
        # Tüm dişlerin derin olup ilk diş yanağının omuzdan hemen sonra başladığı durumlarda (örn. rand_6)
        # omuzdan 0.30..0.55 mm sonraki boyun noktasını dahil et (yaka çıkıntısının altında olmak şartıyla).
        early_lo = max(1, int(round(0.28 * ppm)))
        early_hi = min(len(bh), max(early_lo + 1, int(round(0.55 * ppm))))
        early_vals = [float(v) for v in bh[early_lo:early_hi] if float(v) <= blade_h_est + 1.2]
        blade_w = max(body_max_w, max(early_vals)) if early_vals else body_max_w

    cut_depth = np.maximum(0.0, blade_w - bh)

    # Sağdan sola uç pahı (tip bevel) başlangıcı
    spine_y = b_bot if teeth_on_top else b_top
    tip_spine_idx = len(bh) - 1
    for i in range(len(bh) - 1, int(len(bh) * 0.68), -1):
        if abs(float(spine_y[i]) - y_spine_ref) / ppm <= 0.40:
            tip_spine_idx = i
            break
    tip_cut_idx = len(bh) - 1
    for i in range(len(bh) - 1, int(len(bh) * 0.68), -1):
        if float(cut_depth[i]) <= blade_w * 0.52:
            tip_cut_idx = i
            break
    active_end = min(tip_spine_idx, tip_cut_idx)
    active_end = max(int(len(bh) * 0.78), min(len(bh) - 2, active_end))

    cd_s = gaussian_filter1d(cut_depth[:active_end], sigma=max(1.0, 0.14 * ppm))
    grad_d = np.gradient(cd_s) * ppm
    curv_d = np.gradient(grad_d) * ppm

    min_dist_px = max(4, int(round(2.2 * ppm)))
    pks, props = find_peaks(cd_s, prominence=0.08, distance=min_dist_px, height=0.16)
    centered_pks: List[float] = []
    for p in pks:
        val = float(cd_s[p])
        l_i, r_i = int(p), int(p)
        while l_i > 0 and float(cd_s[l_i - 1]) >= val - 0.08:
            l_i -= 1
        while r_i < len(cd_s) - 1 and float(cd_s[r_i + 1]) >= val - 0.08:
            r_i += 1
        centered_pks.append(0.5 * (l_i + r_i))
    pk_mm = np.array(centered_pks, dtype=float) / ppm
    pk_prom = props["prominences"]

    if blade_variation_mm < 0.28 and len(pks) < 4:
        raise DimpleKeyHardwareError(
            f"Donanım/Profil Kısıtlaması: Yetersiz 2D diş profili ({len(pks)} çukur bulundu, en az 4 gerekli)."
        )

    # Aday pin sayıları: profilde açıkça belirtilmişse onu kullan, aksi halde [5, 6]
    norm_prof = profile_type.strip().upper()
    if "5" in norm_prof:
        n_cands = [5]
    elif "6" in norm_prof:
        n_cands = [6]
    else:
        n_cands = [5, 6]

    active_mm = active_end / ppm
    # 0.28 mm eşiği boyun gürültüsünün ilk istasyonu erkene çekmesini önler (örn. rand_4)
    cut_idx = np.where(cd_s > 0.28)[0]
    first_cut_mm = float(cut_idx[0] / ppm) if len(cut_idx) > 0 else 2.8

    best_score = -1e9
    best_stations_mm: Optional[np.ndarray] = None
    for N in n_cands:
        x0_lo = max(2.2, first_cut_mm - 0.3)
        x0_hi = max(x0_lo + 0.5, min(5.8, first_cut_mm + 2.8))
        x0_grid = np.linspace(x0_lo, x0_hi, 34)
        p_lo = max(2.5, (active_mm - 8.5) / max(1, N - 1))
        p_hi = min(5.0, (active_mm - 1.0) / max(1, N - 1))
        if p_lo >= p_hi:
            p_lo, p_hi = 2.5, 4.8
        p_grid = np.linspace(p_lo, p_hi, 40)

        for x0_m in x0_grid:
            for p_m in p_grid:
                xs_m = x0_m + np.arange(N) * p_m
                if xs_m[-1] > active_mm - 0.25:
                    continue
                idxs = np.round(xs_m * ppm).astype(int)
                if np.any(idxs < 1) or np.any(idxs >= len(cd_s) - 1):
                    continue
                sl = np.abs(grad_d[idxs])
                cv = curv_d[idxs]
                d_at = cd_s[idxs]

                # Ortalama-normalize skor (6 pimli ızgara gereksiz bonus almasın)
                sc = -float(np.mean(np.minimum(sl, 1.5)) * 12.0)
                sc -= float(np.mean(np.maximum(0.0, cv - 0.18)) * 8.0)
                # Kesilmemiş düz kuyruğa veya eğimli yanağa düşen sahte pinleri güçlü cezalandır
                sc -= float(np.sum(d_at < 0.22)) * 8.0
                sc -= float(np.sum(sl > 0.45)) * 2.5

                matched_st = 0
                for pm, pr in zip(pk_mm, pk_prom):
                    dmin = float(np.min(np.abs(xs_m - pm)))
                    w_pr = min(2.0, float(pr) + 0.30)
                    if dmin < 0.60:
                        sc += 6.0 * w_pr * (1.0 - dmin / 0.60)
                        matched_st += 1
                    elif float(pr) > 0.22:
                        sc -= 14.0 * w_pr

                sc += (matched_st / float(N)) * 4.0
                tail_ref = max(float(pk_mm[-1]) + 1.0, active_mm - 3.5) if len(pk_mm) > 0 else active_mm
                tail_gap = tail_ref - float(xs_m[-1])
                if tail_gap > 3.5:
                    sc -= (tail_gap - 3.5) * 2.5
                sc -= N * 0.4

                if sc > best_score:
                    best_score = sc
                    best_stations_mm = xs_m

    if best_stations_mm is None:
        N = n_cands[0]
        best_stations_mm = np.linspace(max(2.5, first_cut_mm + 0.6), max(4.5, active_mm - 1.2), N)

    # Sıkı hizalama: güçlü tepe (>=0.20mm prom, <=0.45mm mesafe) varsa ona otur,
    # aksi halde ızgara merkezinde ±0.20mm mikro-iyileştirme yap.
    raw_depths_mm: List[float] = []
    remaining_heights_mm: List[float] = []
    valley_positions_mm: List[float] = []
    valley_roi_pts: List[Tuple[int, int, int, int]] = []
    win_micro = max(1, int(round(0.20 * ppm)))
    hw = max(1, int(round(0.16 * ppm)))

    for xm in best_stations_mm:
        strong_near = [
            (float(pm), float(pr))
            for pm, pr in zip(pk_mm, pk_prom)
            if float(pr) >= 0.20 and abs(float(pm) - float(xm)) <= 0.45
        ]
        if strong_near:
            best_xm = min(strong_near, key=lambda t: abs(t[0] - float(xm)))[0]
            best_p = int(np.clip(round(best_xm * ppm), 0, active_end - 1))
        else:
            c_i = int(np.clip(round(float(xm) * ppm), 1, len(cd_s) - 2))
            lo = max(1, c_i - win_micro)
            hi = min(len(cd_s) - 1, c_i + win_micro + 1)
            loc_cost = np.abs(grad_d[lo:hi]) + np.maximum(0.0, curv_d[lo:hi]) * 0.6
            best_p = lo + int(np.argmin(loc_cost))
            best_xm = best_p / ppm

        d_slice = cut_depth[max(0, best_p - hw) : min(active_end, best_p + hw + 1)]
        # Keskin V-dişlerde tepe noktasını kaybetmeden tek-piksellik gürültüye karşı 75. yüzdelik
        d_val = float(np.percentile(d_slice, 75)) if strong_near else float(np.median(d_slice))
        d_val = round(max(0.10, d_val), 2)
        rem_val = round(max(0.50, blade_w - d_val), 2)

        valley_positions_mm.append(round(float(best_xm), 2))
        raw_depths_mm.append(d_val)
        remaining_heights_mm.append(rem_val)

        px_x = x0 + shoulder_idx + best_p
        if teeth_on_top:
            px_y = int(round(b_top[best_p]))
            base_y = int(round(y_spine_ref - blade_w * ppm))
            sp_y = int(round(y_spine_ref))
        else:
            px_y = int(round(b_bot[best_p]))
            base_y = int(round(y_spine_ref + blade_w * ppm))
            sp_y = int(round(y_spine_ref))
        valley_roi_pts.append((px_x, px_y, base_y, sp_y))

    pitch_values_mm = [
        round(valley_positions_mm[i] - valley_positions_mm[i - 1], 2)
        for i in range(1, len(valley_positions_mm))
    ]
    total_length_mm = round(float(n / ppm), 2)
    bow_height_mm = round(float(np.max(h_total_mm[: max(1, shoulder_idx)])), 2)
    blade_length_mm = round(blade_len_mm, 2)
    blade_width_mm = round(blade_w, 2)

    # OCR marka tespiti: Perspektifi düzeltilmiş ve başı yatay hizalanmış roi üzerinde çok daha net!
    detected_brand: Optional[str] = None
    if profile_type.strip().upper() in {"AUTO", "OTOMATIK", "OTOMATİK"}:
        detected_brand = detect_key_brand_from_bow(roi, x0 + shoulder_idx)

    # 2D teknik vektör çizimi için Omuz (X=0) ve Sırt (Y=0) referanslı milimetrik dış kontur
    step_sz = max(1, n // 90)
    sampled_indices = list(range(0, n, step_sz))
    if sampled_indices[-1] != n - 1:
        sampled_indices.append(n - 1)

    x_mm_curve: List[float] = []
    y_upper_mm_curve: List[float] = []
    y_lower_mm_curve: List[float] = []
    for idx_c in sampled_indices:
        x_rel_mm = round(float((idx_c - shoulder_idx) / ppm), 2)
        if teeth_on_top:
            u_mm = round(float((y_spine_ref - yt[idx_c]) / ppm), 2)
            l_mm = round(float((y_spine_ref - yb[idx_c]) / ppm), 2)
        else:
            u_mm = round(float((yb[idx_c] - y_spine_ref) / ppm), 2)
            l_mm = round(float((yt[idx_c] - y_spine_ref) / ppm), 2)
        x_mm_curve.append(x_rel_mm)
        y_upper_mm_curve.append(u_mm)
        y_lower_mm_curve.append(l_mm)

    edges_out = cv2.Canny(cv2.GaussianBlur(cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY), (5, 5), 0), 50, 150)

    vis_meta: Dict[str, Any] = {
        "shoulder_x": x0 + shoulder_idx,
        "key_start_x": x0,
        "key_end_x": x1,
        "y_spine_ref": y_spine_ref,
        "y_uncut_edge": (y_spine_ref - blade_w * ppm) if teeth_on_top else (y_spine_ref + blade_w * ppm),
        "teeth_on_top": teeth_on_top,
        "valley_roi_pts": valley_roi_pts,
        "valley_positions_mm": valley_positions_mm,
        "total_length_mm": total_length_mm,
        "bow_height_mm": bow_height_mm,
        "blade_length_mm": blade_length_mm,
        "blade_width_mm": blade_width_mm,
        "remaining_heights_mm": remaining_heights_mm,
        "pitch_values_mm": pitch_values_mm,
        "ppm": ppm,
        "profile_outline_mm": {
            "x_mm": x_mm_curve,
            "y_upper_mm": y_upper_mm_curve,
            "y_lower_mm": y_lower_mm_curve,
        },
    }

    return raw_depths_mm, valley_positions_mm, edges_out, detected_brand, vis_meta, roi


def extract_key_profile_and_valleys(
    warped_img: np.ndarray,
    key_bbox: Tuple[int, int, int, int],
    k: float,
    profile_type: str = "YALE-5",
    ky: Optional[float] = None,
) -> Tuple[List[float], List[float], np.ndarray, Optional[str], Dict[str, Any]]:
    """
    Geriye dönük uyumlu sarmalayıcı: Verilen key_bbox bölgesini dikdörtgen kontur olarak
    yeni hizalanmış sırt-referanslı analiz motorundan geçirir.
    """
    kx, ky_box, kw, kh = key_bbox
    ppm = 1.0 / max(1e-6, float(k))
    key_cnt = np.array(
        [[[kx, ky_box]], [[kx + kw, ky_box]], [[kx + kw, ky_box + kh]], [[kx, ky_box + kh]]],
        dtype=np.int32,
    )
    raw_depths_mm, valley_positions_mm, edges_out, detected_brand, vis_meta, _ = (
        _extract_aligned_key_metrics(warped_img, key_cnt, ppm, profile_type=profile_type)
    )
    return raw_depths_mm, valley_positions_mm, edges_out, detected_brand, vis_meta


def _render_annotated_proof_base64(
    aligned_roi: np.ndarray,
    k: float,
    card_px_width: float,
    effective_profile: str,
    bitting_code: Optional[str],
    raw_depths_mm: List[float],
    vis_meta: Dict[str, Any],
) -> str:
    """
    Perspektifi düzeltilmiş ve sırt eksenine yatay hizalanmış anahtar görüntüsü üzerine:
    - Kalibrasyon ve marka/kod başlık bandı,
    - Düz sırt (yeşil), kesilmemiş namlu üst sınırı (kesik sarı), Omuz X=0 (kırmızı dikey),
    - Toplam boy / namlu boyu / namlu eni kumpas çubuğu,
    - Her diş için yeşil kalan et çizgisi, sarı kesim derinliği çizgisi, camgöbeği tepe noktası
      ve çakışmayan etiketler çizerek yakınlaştırılmış kanıt fotoğrafı (Base64 JPEG) üretir.
    """
    h_r, w_r = aligned_roi.shape[:2]
    target_w = 880.0
    zoom_scale = float(np.clip(target_w / max(1.0, float(w_r)), 1.0, 3.0))
    zoomed = cv2.resize(
        aligned_roi,
        (0, 0),
        fx=zoom_scale,
        fy=zoom_scale,
        interpolation=cv2.INTER_CUBIC,
    )
    try:
        def tx(px: float) -> int:
            return int(round(px * zoom_scale))

        def ty(py: float) -> int:
            return int(round(py * zoom_scale))

        zh, zw = zoomed.shape[:2]
        sx = tx(vis_meta["shoulder_x"])
        ks_x = tx(vis_meta["key_start_x"])
        ke_x = tx(vis_meta["key_end_x"])
        y_sp = ty(vis_meta["y_spine_ref"])
        y_uc = ty(vis_meta["y_uncut_edge"])
        teeth_on_top: bool = vis_meta["teeth_on_top"]
        valley_pts = vis_meta["valley_roi_pts"]
        rem_heights = vis_meta.get("remaining_heights_mm", [])
        valley_x_mm = vis_meta.get("valley_positions_mm", [])

        # Düz sırt çizgisi (yeşil)
        cv2.line(zoomed, (sx, y_sp), (ke_x, y_sp), (60, 230, 110), 1, cv2.LINE_AA)
        # Kesilmemiş namlu üst hizası (kesikli turuncu/yeşil)
        for dash_x in range(sx, ke_x, 12):
            cv2.line(zoomed, (dash_x, y_uc), (min(ke_x, dash_x + 6), y_uc), (80, 200, 255), 1, cv2.LINE_AA)

        # Toplam boy / namlu boyu / namlu eni kumpas çubuğu
        total_len_mm = vis_meta.get("total_length_mm", 0.0)
        blade_len_mm = vis_meta.get("blade_length_mm", 0.0)
        blade_w_mm = vis_meta.get("blade_width_mm", 0.0)

        dim_y = max(24, min(y_sp, y_uc) - 56) if teeth_on_top else min(zh - 18, max(y_sp, y_uc) + 74)
        cv2.line(zoomed, (ks_x, dim_y), (ke_x, dim_y), (60, 200, 255), 2)
        cv2.line(zoomed, (ks_x, dim_y - 6), (ks_x, dim_y + 6), (60, 200, 255), 2)
        cv2.line(zoomed, (ke_x, dim_y - 6), (ke_x, dim_y + 6), (60, 200, 255), 2)
        cv2.putText(
            zoomed,
            f"Toplam: {total_len_mm:.2f}mm | Namlu: {blade_len_mm:.2f}mm | En: {blade_w_mm:.2f}mm",
            (max(8, ks_x), max(16, dim_y - 8)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.46,
            (110, 230, 255),
            1,
            cv2.LINE_AA,
        )

        # Omuz (X=0) referans çizgisi (kırmızı dikey)
        cv2.line(
            zoomed,
            (sx, max(12, min(y_sp, y_uc) - 36)),
            (sx, min(zh - 12, max(y_sp, y_uc) + 36)),
            (60, 60, 255),
            2,
        )
        cv2.putText(
            zoomed,
            "X=0",
            (max(4, sx - 16), min(zh - 6, max(y_sp, y_uc) + 52) if teeth_on_top else max(16, min(y_sp, y_uc) - 40)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.46,
            (100, 100, 255),
            2,
            cv2.LINE_AA,
        )

        # Her diş noktasında kalan et (yeşil), kesim derinliği (sarı), camgöbeği tepe noktası ve etiket
        for idx, (pt, d_mm) in enumerate(zip(valley_pts, raw_depths_mm), start=1):
            vx, vy, by, spy = tx(pt[0]), ty(pt[1]), ty(pt[2]), ty(pt[3])
            rem_mm = rem_heights[idx - 1] if idx - 1 < len(rem_heights) else 0.0
            x_mm = valley_x_mm[idx - 1] if idx - 1 < len(valley_x_mm) else 0.0

            cv2.line(zoomed, (vx - 2, spy), (vx - 2, vy), (80, 240, 120), 2)
            cv2.line(zoomed, (vx + 2, by), (vx + 2, vy), (0, 215, 255), 2)
            cv2.circle(zoomed, (vx, vy), 5, (0, 255, 255), -1)
            cv2.circle(zoomed, (vx, vy), 5, (15, 23, 42), 1)

            stagger = ((idx - 1) % 2) * 32
            if teeth_on_top:
                lbl_y = max(24, min(y_uc, vy) - 18 - stagger)
            else:
                lbl_y = min(zh - 18, max(y_uc, vy) + 20 + stagger)

            cv2.putText(
                zoomed,
                f"D{idx} X:{x_mm:.1f}",
                (max(4, min(zw - 85, vx - 28)), lbl_y),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.40,
                (255, 255, 255),
                1,
                cv2.LINE_AA,
            )
            cv2.putText(
                zoomed,
                f"-{d_mm:.2f} K:{rem_mm:.2f}",
                (max(4, min(zw - 95, vx - 34)), min(zh - 5, lbl_y + 14)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.38,
                (0, 255, 255),
                1,
                cv2.LINE_AA,
            )

        code_txt = bitting_code if bitting_code else "Yok (Milimetrik CNC)"
        key_header = f"MARKA: {effective_profile} | BITTING: {code_txt}"

        banner_h = 56
        banner = np.full((banner_h, zw, 3), (15, 23, 42), dtype=np.uint8)
        cv2.putText(
            banner,
            f"Ref Kart: 85.60x53.98mm ({card_px_width:.0f}px) | 1px = {k:.4f}mm",
            (10, 21),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.46,
            (80, 240, 120),
            1,
            cv2.LINE_AA,
        )
        cv2.putText(
            banner,
            key_header,
            (10, 45),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.50,
            (255, 220, 80),
            2,
            cv2.LINE_AA,
        )
        zoomed_with_banner = np.vstack([banner, zoomed])

        ok, enc = cv2.imencode(
            ".jpg", zoomed_with_banner, [int(cv2.IMWRITE_JPEG_QUALITY), 92]
        )
        if not ok:
            return ""
        return base64.b64encode(enc.tobytes()).decode("ascii")
    finally:
        zoomed[:] = 0


def match_bitting_profile(
    raw_depths_mm: List[float], profile_type: str = "YALE-5"
) -> Tuple[str, Optional[str]]:
    """
    - Veritabanında resmi fabrika derinlik tablosu yalnızca YALE-5 ve YALE-6 için mevcuttur.
    - BAY-TEC, KALE, ITO, BKS veya AUTO gibi fabrika tablosu veritabanında bulunmayan
      markalarda uydurma bitting kodu ÜRETİLMEZ; ('RAW_MODE', None) döndürülerek
      doğrudan milimetrik CNC/kumpas ölçümleri kullanılır.
    """
    norm_profile = profile_type.strip().upper()

    if norm_profile in STANDARD_PROFILES:
        spec = STANDARD_PROFILES[norm_profile]
        expected_pins = spec["pin_count"]
        depth_table: Dict[int, float] = spec["depths_mm"]
        tolerance: float = spec["tolerance_mm"]

        if len(raw_depths_mm) != expected_pins:
            return "RAW_MODE", None

        bitting_digits: List[str] = []
        for d_mm in raw_depths_mm:
            best_code = min(depth_table.keys(), key=lambda c: abs(depth_table[c] - d_mm))
            if abs(depth_table[best_code] - d_mm) <= tolerance:
                bitting_digits.append(str(best_code))
            else:
                return "RAW_MODE", None

        return "STANDARD", "-".join(bitting_digits)

    return "RAW_MODE", None


def analyze_key_image(
    raw_bytes: bytes,
    profile_type: str = "YALE-5",
    yolo_weights_path: Optional[str] = None,
    img_ref_holder: Optional[List[np.ndarray]] = None,
) -> Dict[str, Any]:
    """
    Ana In-Memory Görüntü Analiz Boru Hattı:
    1. raw_bytes -> np.frombuffer -> cv2.imdecode (Diske ASLA kaydedilmez).
    2. ISO/IEC 7810 Referans Kart alt-piksel köşe tespiti + izotropik metrik düzleme 3x3 Homografi.
    3. Metrik düzlemde kart maskelenmiş anahtar tespiti, eksen/sırt hizalaması ve yönlü türev alt-piksel kenar ölçümü.
    4. Plato merkezli SciPy tepe + ortalama-normalize 5/6 pim ızgara uydurma.
    5. Yalnızca veritabanında tablosu olan profiller için Bitting, diğerleri için RAW_MODE.
    6. finally bloğunda img[:]=0, metric_img[:]=0, roi[:]=0, nparr[:]=0 ve gc.collect() ile RAM'den güvenli imha.
    """
    if not raw_bytes:
        raise ValueError("Boş görüntü verisi (raw_bytes) gönderildi.")

    nparr: Optional[np.ndarray] = None
    img: Optional[np.ndarray] = None
    metric_img: Optional[np.ndarray] = None
    aligned_roi: Optional[np.ndarray] = None

    try:
        nparr = np.frombuffer(raw_bytes, dtype=np.uint8).copy()
        img = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
        if img is None:
            raise ValueError("Görüntü byte dizisi çözümlenemedi (cv2.imdecode başarısız).")

        if img_ref_holder is not None:
            img_ref_holder.append(img)

        metric_img, homography_matrix, ppm, card_pts, metric_card_pts, card_px_width, detector_used, inframe_mask = (
            _detect_card_and_warp_metric(img, yolo_weights_path)
        )
        k_orig = ISO_CARD_WIDTH_MM / card_px_width

        key_cnt = _find_key_contour_in_metric(metric_img, metric_card_pts, ppm, inframe_mask=inframe_mask)

        raw_depths_mm, valley_positions_mm, _, detected_brand, vis_meta, aligned_roi = (
            _extract_aligned_key_metrics(metric_img, key_cnt, ppm, profile_type=profile_type)
        )

        effective_profile = profile_type
        if profile_type.strip().upper() in {"AUTO", "OTOMATIK", "OTOMATİK"}:
            effective_profile = detected_brand if detected_brand else "STANDART-5P"

        mode, bitting_code = match_bitting_profile(
            raw_depths_mm, profile_type=effective_profile
        )

        annotated_photo_b64 = _render_annotated_proof_base64(
            aligned_roi=aligned_roi,
            k=k_orig,
            card_px_width=card_px_width,
            effective_profile=effective_profile,
            bitting_code=bitting_code,
            raw_depths_mm=raw_depths_mm,
            vis_meta=vis_meta,
        )

        return {
            "profile_type": effective_profile,
            "detected_brand": detected_brand,
            "mode": mode,
            "bitting_code": bitting_code,
            "raw_depths_mm": raw_depths_mm,
            "valley_positions_mm": valley_positions_mm,
            "remaining_heights_mm": vis_meta["remaining_heights_mm"],
            "pitch_values_mm": vis_meta["pitch_values_mm"],
            "total_length_mm": vis_meta["total_length_mm"],
            "bow_height_mm": vis_meta["bow_height_mm"],
            "blade_length_mm": vis_meta["blade_length_mm"],
            "blade_width_mm": vis_meta["blade_width_mm"],
            "profile_outline_mm": vis_meta["profile_outline_mm"],
            "scale_factor_k": round(float(k_orig), 6),
            "card_pixel_width": round(float(card_px_width), 2),
            "homography_matrix": homography_matrix.tolist(),
            "detector": detector_used,
            "annotated_photo_b64": annotated_photo_b64,
            "memory_scrubbed": True,
        }
    finally:
        if img is not None:
            img[:] = 0
        if metric_img is not None:
            metric_img[:] = 0
        if aligned_roi is not None:
            aligned_roi[:] = 0
        if nparr is not None:
            nparr[:] = 0
        gc.collect()


def create_synthetic_key_image_bytes(
    depths_mm: Optional[List[float]] = None,
    card_pixel_width: int = 856,
    dimple_mode: bool = False,
) -> bytes:
    """
    Test ve doğrulama için RAM üzerinde sentetik bir görüntü (85.60mm oranlı referans kart +
    5 dişli anahtar silüeti) oluşturur ve PNG byte dizisi olarak döndürür. Diske kayıt yapmaz.
    """
    if depths_mm is None:
        depths_mm = [1.50, 0.50, 2.00, 1.00, 2.50]

    k = ISO_CARD_WIDTH_MM / float(card_pixel_width)
    card_pixel_height = int(round(ISO_CARD_HEIGHT_MM / k))

    canvas_h = max(900, card_pixel_height + 420)
    canvas_w = max(1100, card_pixel_width + 200)
    canvas = np.full((canvas_h, canvas_w, 3), 255, dtype=np.uint8)

    card_x1, card_y1 = 80, 50
    card_x2 = card_x1 + card_pixel_width
    card_y2 = card_y1 + card_pixel_height
    cv2.rectangle(canvas, (card_x1, card_y1), (card_x2, card_y2), (30, 30, 30), -1)

    blade_y_top = card_y2 + 110
    blade_height_px = int(round(8.5 / k))
    blade_y_bot = blade_y_top + blade_height_px

    bow_x1 = 80
    shoulder_x = 220
    bow_y1 = blade_y_top - int(round(4.0 / k))
    bow_y2 = blade_y_bot + int(round(4.0 / k))

    cv2.rectangle(canvas, (bow_x1, bow_y1), (shoulder_x, bow_y2), (20, 20, 20), -1)

    pitch_px = int(round(4.5 / k))
    first_offset_px = int(round(4.0 / k))
    blade_length_px = first_offset_px + len(depths_mm) * pitch_px + int(round(4.0 / k))
    blade_x2 = shoulder_x + blade_length_px
    cv2.rectangle(canvas, (shoulder_x, blade_y_top), (blade_x2, blade_y_bot), (20, 20, 20), -1)

    if dimple_mode:
        center_y = (blade_y_top + blade_y_bot) // 2
        for idx in range(4):
            cx = shoulder_x + first_offset_px + idx * pitch_px
            cv2.circle(canvas, (cx, center_y), max(6, int(round(1.0 / k))), (255, 255, 255), -1)
    else:
        half_notch_w = max(8, pitch_px // 3)
        for idx, d_mm in enumerate(depths_mm):
            valley_cx = shoulder_x + first_offset_px + idx * pitch_px
            depth_px = int(round(d_mm / k))
            valley_y = blade_y_top + depth_px
            notch_pts = np.array(
                [
                    [valley_cx - half_notch_w, blade_y_top - 2],
                    [valley_cx + half_notch_w, blade_y_top - 2],
                    [valley_cx, valley_y],
                ],
                dtype=np.int32,
            )
            cv2.fillPoly(canvas, [notch_pts], (255, 255, 255))

    success, encoded = cv2.imencode(".png", canvas)
    if not success:
        raise RuntimeError("Sentetik görüntü PNG olarak kodlanamadı.")
    return encoded.tobytes()
