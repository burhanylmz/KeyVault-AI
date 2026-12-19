"""
FAZ 2: 2D Vektör Çizim ve PDF Kesim Kartı Üretici (report_generator.py)
- Matplotlib ile gerçek anahtarın birebir milimetrik silüetini, yatay (X, ΔX, Namlu Boyu, Toplam Boy)
  ve dikey (Kesim Derinliği, Kalan Et Kalınlığı, Namlu Yüksekliği) kumpas ölçüleriyle çizen
  güvenli 2D vektör çizimini (Base64 PNG) üretir.
- ReportLab ile içinde 2D çizim, tam kumpas/geometri tablosu, MACS DFA durumu ve G-Code satırları bulunan
  indirilebilir PDF Kesim Kartı üretir.
"""

from __future__ import annotations

import base64
import io
import os
from typing import Any, Dict, List, Optional, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.patches as mpatches
import matplotlib.pyplot as plt
import numpy as np
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

_PDF_FONTS_REGISTERED = False
_PDF_FONT_REGULAR = "Helvetica"
_PDF_FONT_BOLD = "Helvetica-Bold"
_PDF_FONT_MONO = "Courier"


def _ensure_pdf_unicode_fonts() -> Tuple[str, str, str]:
    """
    ReportLab için Türkçe karakterleri (ç, ğ, ı, İ, ö, ş, ü, Δ, →) eksiksiz destekleyen
    TrueType (DejaVuSans / DejaVuSansMono) yazı tiplerini bir kez kaydeder.
    """
    global _PDF_FONTS_REGISTERED, _PDF_FONT_REGULAR, _PDF_FONT_BOLD, _PDF_FONT_MONO
    if _PDF_FONTS_REGISTERED:
        return _PDF_FONT_REGULAR, _PDF_FONT_BOLD, _PDF_FONT_MONO

    ttf_dir = os.path.join(matplotlib.get_data_path(), "fonts", "ttf")
    candidates = [
        ("KeyVaultSans", os.path.join(ttf_dir, "DejaVuSans.ttf")),
        ("KeyVaultSans-Bold", os.path.join(ttf_dir, "DejaVuSans-Bold.ttf")),
        ("KeyVaultMono", os.path.join(ttf_dir, "DejaVuSansMono.ttf")),
    ]
    registered: Dict[str, bool] = {}
    for font_name, font_path in candidates:
        if os.path.isfile(font_path):
            try:
                pdfmetrics.registerFont(TTFont(font_name, font_path))
                registered[font_name] = True
            except Exception:
                registered[font_name] = False

    if registered.get("KeyVaultSans"):
        _PDF_FONT_REGULAR = "KeyVaultSans"
    if registered.get("KeyVaultSans-Bold"):
        _PDF_FONT_BOLD = "KeyVaultSans-Bold"
    elif registered.get("KeyVaultSans"):
        _PDF_FONT_BOLD = "KeyVaultSans"
    if registered.get("KeyVaultMono"):
        _PDF_FONT_MONO = "KeyVaultMono"

    _PDF_FONTS_REGISTERED = True
    return _PDF_FONT_REGULAR, _PDF_FONT_BOLD, _PDF_FONT_MONO


def generate_2d_key_vector_base64(
    raw_depths_mm: List[float],
    bitting_code: Optional[str] = None,
    profile_type: str = "YALE-5",
    valley_positions_mm: Optional[List[float]] = None,
    profile_outline_mm: Optional[Dict[str, List[float]]] = None,
    blade_width_mm: Optional[float] = None,
    blade_length_mm: Optional[float] = None,
    total_length_mm: Optional[float] = None,
    bow_height_mm: Optional[float] = None,
) -> str:
    """
    Gerçek anahtar fotoğrafı yerine kasada (KeyVault) saklanacak ve gösterilecek,
    anahtarın gerçek 2D silüetini ve tüm yatay/dikey milimetrik kumpas ölçülerini
    içeren teknik vektör çizimini oluşturur (Base64 PNG).
    """
    if not raw_depths_mm:
        raw_depths_mm = [1.5, 0.5, 2.0, 1.0, 2.5]

    n_cuts = len(raw_depths_mm)
    if valley_positions_mm and len(valley_positions_mm) == n_cuts:
        x_cuts = [float(x) for x in valley_positions_mm]
    else:
        x_cuts = [4.0 + i * 4.5 for i in range(n_cuts)]

    eff_blade_w = float(blade_width_mm) if blade_width_mm and blade_width_mm > 2.5 else 6.2
    if max(raw_depths_mm) + 1.5 > eff_blade_w:
        eff_blade_w = round(max(raw_depths_mm) + 3.2, 2)

    eff_blade_len = (
        float(blade_length_mm)
        if blade_length_mm and blade_length_mm > x_cuts[-1]
        else round(max(x_cuts[-1] + 3.5, 21.0), 2)
    )
    eff_bow_h = float(bow_height_mm) if bow_height_mm and bow_height_mm > eff_blade_w else round(eff_blade_w * 2.7, 2)

    fig, ax = plt.subplots(figsize=(8.6, 4.0), dpi=130)

    if (
        profile_outline_mm
        and "x_mm" in profile_outline_mm
        and len(profile_outline_mm["x_mm"]) >= 10
    ):
        # Hibrit CAD 2D Teknik Çizim:
        # - Namlu diş profili (X >= 0): Gerçek fotoğraftan çıkarılan birebir milimetrik optik profil
        # - Düz sırt (Y = 0), yuvarlak baş (bow), omuz yakası (collar) ve uç pahı:
        #   Masa gölgesi ve kırpma bozulmalarından arındırılmış temiz endüstriyel CAD silüeti.
        x_raw = np.array(profile_outline_mm["x_mm"], dtype=float)
        y_up_raw = np.array(profile_outline_mm["y_upper_mm"], dtype=float)

        # Namlu diş bölgesini (X=0 .. uç pahı başlangıcı) gerçek ölçümlerden al
        tip_bevel_start = max(
            x_cuts[-1] + 1.0,
            eff_blade_len - max(1.6, min(2.6, eff_blade_len * 0.11)),
        )
        blade_mask = (x_raw >= 0.0) & (x_raw <= tip_bevel_start)

        if int(np.sum(blade_mask)) >= 5:
            b_xs = x_raw[blade_mask].copy()
            b_ys = y_up_raw[blade_mask].copy()
            # Yalnızca tek piksellik gürültü/sıçramaları temizle, diş derinliklerini koru
            if len(b_ys) >= 3:
                b_ys_med = b_ys.copy()
                for idx_m in range(1, len(b_ys) - 1):
                    b_ys_med[idx_m] = float(np.median(b_ys[idx_m - 1 : idx_m + 2]))
                b_ys = b_ys_med
            b_ys = np.clip(b_ys, 0.55, eff_blade_w + 0.30)
            # Başlangıç noktasını X=0 omuz inişine temiz bağla
            if b_xs[0] > 0.15:
                b_xs = np.concatenate([[0.0], b_xs])
                b_ys = np.concatenate([[min(eff_blade_w, max(b_ys[0], eff_blade_w * 0.90))], b_ys])
            else:
                b_xs[0] = 0.0
        else:
            # Yedek: ölçülen diş konumları ve derinliklerinden sürekli profil
            b_xs_list: List[float] = [0.0]
            b_ys_list: List[float] = [eff_blade_w]
            for x_c, d_mm in zip(x_cuts, raw_depths_mm):
                b_xs_list.extend([max(0.2, x_c - 1.1), x_c - 0.35, x_c + 0.35, min(tip_bevel_start, x_c + 1.1)])
                cut_y = max(0.8, eff_blade_w - float(d_mm))
                b_ys_list.extend([eff_blade_w, cut_y, cut_y, eff_blade_w])
            b_xs = np.array(b_xs_list, dtype=float)
            b_ys = np.array(b_ys_list, dtype=float)

        # Ölçülen baş (bow) geometrisini pürüzsüz ve simetrik CAD dairesine oturt
        raw_bow_min_x = float(np.min(x_raw))
        measured_bow_len = abs(raw_bow_min_x) if raw_bow_min_x < -8.0 else max(15.0, eff_bow_h * 1.05)
        if total_length_mm and total_length_mm > eff_blade_len + 8.0:
            measured_bow_len = float(total_length_mm) - eff_blade_len
        eff_total_len = float(total_length_mm) if total_length_mm else round(eff_blade_len + measured_bow_len, 2)

        bow_min_x = -measured_bow_len
        bow_cy = eff_blade_w * 0.50
        bow_ry = max(eff_bow_h * 0.50, eff_blade_w * 1.25)
        # Yuvarlak baş (bow) elipsi [bow_min_x .. collar_x] aralığına tam oturur;
        # böylece baş ile yaka (collar) arasında hiçbir geri kıvrılma oluşmaz.
        collar_x = -min(2.8, measured_bow_len * 0.15)
        bow_rx = max(4.5, (measured_bow_len - abs(collar_x)) * 0.50)
        bow_cx = bow_min_x + bow_rx

        # Yaka yüksekliği (omuz çıkıntısı)
        collar_top_y = eff_blade_w + min(1.55, max(0.95, (bow_ry - eff_blade_w * 0.5) * 0.24))
        collar_bot_y = -min(1.35, max(0.85, (bow_ry - eff_blade_w * 0.5) * 0.20))

        # Baş çember yayını yaka üstünden başlayıp saat yönünün tersine yaka altına döndür
        sin_top = float(np.clip((collar_top_y - bow_cy) / max(bow_ry, 1.0), -0.85, 0.85))
        sin_bot = float(np.clip((collar_bot_y - bow_cy) / max(bow_ry, 1.0), -0.85, 0.85))
        theta_top = float(np.arcsin(sin_top))
        theta_bot = float(2.0 * np.pi + np.arcsin(sin_bot))
        angles = np.linspace(theta_top, theta_bot, 72)
        bow_arc_xs = bow_cx + bow_rx * np.cos(angles)
        bow_arc_ys = bow_cy + bow_ry * np.sin(angles)

        # Yaka üstü -> X=0 omuz -> gerçek diş profili -> temiz uç pahı -> düz Y=0 sırt -> yaka altı -> yuvarlak baş
        shoulder_start_y = float(b_ys[0])
        tip_y_start = float(b_ys[-1])
        tip_mid_x = eff_blade_len - max(0.65, (eff_blade_len - float(b_xs[-1])) * 0.42)
        tip_mid_y = max(1.1, min(tip_y_start * 0.72, eff_blade_w * 0.65))
        tip_nose_y = max(0.45, min(tip_mid_y * 0.48, eff_blade_w * 0.28))

        collar_top_xs = np.array([collar_x, -0.35, 0.0])
        collar_top_ys = np.array([collar_top_y, collar_top_y, shoulder_start_y])

        tip_and_spine_xs = np.array([
            tip_mid_x,
            eff_blade_len,
            eff_blade_len - 0.85,
            0.0,
            -0.35,
            collar_x,
        ])
        tip_and_spine_ys = np.array([
            tip_mid_y,
            tip_nose_y,
            0.0,
            0.0,
            collar_bot_y,
            collar_bot_y,
        ])

        poly_x = np.concatenate([collar_top_xs, b_xs, tip_and_spine_xs, bow_arc_xs[::-1]])
        poly_y = np.concatenate([collar_top_ys, b_ys, tip_and_spine_ys, bow_arc_ys[::-1]])
        ax.fill(poly_x, poly_y, color="#334155", alpha=0.92, edgecolor="#0F172A", linewidth=1.8)

        # Temiz merkezlenmiş anahtarlık deliği
        hole_r = min(2.45, max(1.75, bow_ry * 0.27))
        hole_cx = bow_min_x + bow_rx * 0.72
        hole = mpatches.Circle((hole_cx, bow_cy), hole_r, facecolor="#FFFFFF", edgecolor="#0F172A", linewidth=1.4)
        ax.add_patch(hole)
    else:
        # Gerçekçi yuvarlak başlı ve omuz çıkıntılı anahtar silüeti
        bow_len = 18.0
        bow_r = eff_bow_h / 2.0
        bow_cy = eff_blade_w / 2.0
        bow_cx = -bow_len + bow_r

        angles = np.linspace(np.pi * 0.22, np.pi * 1.78, 50)
        bow_xs = bow_cx + bow_r * np.cos(angles)
        bow_ys = bow_cy + bow_r * np.sin(angles)

        # Omuz çıkıntısı (collar) ve X=0 omuz inişi
        collar_xs = [-3.2, -0.4, 0.0]
        collar_top_ys = [eff_blade_w + 1.4, eff_blade_w + 1.4, eff_blade_w]

        # Sürekli (continuous) gerçekçi diş profili
        blade_xs: List[float] = [0.0]
        blade_ys: List[float] = [eff_blade_w]
        half_top = 1.25
        half_bot = 0.42
        for idx, (x_c, d_mm) in enumerate(zip(x_cuts, raw_depths_mm)):
            prev_x = blade_xs[-1]
            next_x = x_cuts[idx + 1] if idx + 1 < len(x_cuts) else eff_blade_len - 1.5
            x_lt = max(prev_x + 0.05, x_c - half_top)
            x_lb = max(x_lt + 0.15, x_c - half_bot)
            x_rb = min(next_x - 0.20, x_c + half_bot)
            x_rt = min(next_x - 0.05, x_c + half_top)
            cut_y = max(1.0, eff_blade_w - float(d_mm))
            if idx == 0:
                blade_xs.append(x_lt)
                blade_ys.append(eff_blade_w)
            blade_xs.extend([x_lb, x_rb])
            blade_ys.extend([cut_y, cut_y])
            if idx == len(x_cuts) - 1:
                blade_xs.append(x_rt)
                blade_ys.append(eff_blade_w)

        # Anahtar ucu pahı ve düz sırt (Y=0)
        tip_xs = [eff_blade_len - 1.4, eff_blade_len, eff_blade_len - 1.0, 0.0, -0.4, -3.2]
        tip_ys = [eff_blade_w * 0.72, eff_blade_w * 0.25, 0.0, 0.0, -1.2, -1.2]

        full_xs = np.concatenate([collar_xs, blade_xs, tip_xs, bow_xs[::-1]])
        full_ys = np.concatenate([collar_top_ys, blade_ys, tip_ys, bow_ys[::-1]])
        ax.fill(full_xs, full_ys, color="#334155", alpha=0.90, edgecolor="#0F172A", linewidth=2.0)

        hole = mpatches.Circle((bow_cx - 1.5, bow_cy), 2.3, facecolor="#FFFFFF", edgecolor="#0F172A", linewidth=1.5)
        ax.add_patch(hole)
        bow_min_x = -bow_len
        eff_total_len = float(total_length_mm) if total_length_mm else round(eff_blade_len + bow_len, 2)

    # Kesilmemiş namlu üst hizası (Uncut Baseline) ve Omuz (X=0) referans çizgisi
    ax.hlines(
        eff_blade_w,
        0.0,
        eff_blade_len,
        colors="#10B981",
        linestyles=":",
        linewidth=1.3,
        label=f"Kesilmemiş Namlu Eni ({eff_blade_w:.2f}mm)",
    )
    ax.axvline(0.0, color="#EF4444", linestyle="--", linewidth=1.4, label="Omuz Referansı (X=0)")

    # Diş noktaları: Yatay konum (X), Kesim Derinliği (-d) ve Sırttan Kalan Kalınlık (K)
    for idx, (x_c, d_mm) in enumerate(zip(x_cuts, raw_depths_mm), start=1):
        rem_h = max(0.5, round(eff_blade_w - float(d_mm), 2))
        y_val = eff_blade_w - float(d_mm)
        ax.plot([x_c, x_c], [0.0, y_val], color="#38BDF8", linestyle="-", linewidth=1.4)
        ax.plot([x_c, x_c], [y_val, eff_blade_w], color="#F59E0B", linestyle="--", linewidth=1.2)
        ax.plot(x_c, y_val, "o", color="#38BDF8", markersize=6)

        stagger_y = eff_blade_w + 1.5 + ((idx - 1) % 2) * 2.5
        ax.annotate(
            f"D{idx} (X:{x_c:.1f})\n-{d_mm:.2f} | K:{rem_h:.2f}",
            xy=(x_c, y_val),
            xytext=(x_c, stagger_y),
            ha="center",
            fontsize=6.3,
            color="#0F172A",
            weight="bold",
            bbox=dict(boxstyle="round,pad=0.18", fc="#E0F2FE", ec="#0284C7", lw=0.8),
            arrowprops=dict(arrowstyle="->", color="#0284C7", lw=0.8),
        )

    # Alt kısımda Omuzdan Uca Namlu Boyu ve Toplam Boy ölçülendirme okları
    ax.annotate(
        "",
        xy=(eff_blade_len, -2.2),
        xytext=(0.0, -2.2),
        arrowprops=dict(arrowstyle="<->", color="#0284C7", lw=1.4),
    )
    ax.text(
        eff_blade_len / 2.0,
        -3.2,
        f"Namlu: {eff_blade_len:.2f} mm  |  Toplam: {eff_total_len:.2f} mm",
        ha="center",
        va="top",
        fontsize=7.6,
        weight="bold",
        color="#0F172A",
    )

    title_code = (
        f"Fabrika Kodu: {bitting_code}"
        if bitting_code
        else "Üretici Kodu Yok — Doğrudan Milimetrik Ölçüm (RAW_MODE)"
    )
    ax.set_title(
        f"KeyVault-AI 2D Ölçüm Planı | {profile_type} | {title_code}",
        fontsize=8.5,
        weight="bold",
    )
    ax.set_xlabel("X Ekseni - Omuzdan (X=0) Yatay Mesafe (mm)", fontsize=8.5)
    ax.set_ylabel("Y Ekseni - Sırttan Yükseklik (mm)", fontsize=8.5)
    ax.set_xlim(bow_min_x - 3.0, eff_blade_len + 4.5)
    y_bot_lim = min(-6.5, (eff_blade_w * 0.5 - max(eff_bow_h * 0.5, eff_blade_w * 1.25)) - 1.8)
    y_top_lim = max(eff_bow_h * 0.85, eff_blade_w + 6.8, eff_blade_w * 0.5 + eff_bow_h * 0.5 + 3.4)
    ax.set_ylim(y_bot_lim, y_top_lim)
    ax.grid(True, linestyle=":", alpha=0.45)
    ax.legend(loc="upper left", fontsize=7.5)
    fig.tight_layout()

    buf = io.BytesIO()
    fig.savefig(buf, format="png")
    plt.close(fig)
    buf.seek(0)
    return base64.b64encode(buf.read()).decode("utf-8")


def generate_cutting_card_pdf(
    key_name: str,
    profile_type: str,
    bitting_code: Optional[str],
    raw_depths_mm: List[float],
    macs_valid: bool,
    macs_state: str,
    gcode_text: str,
    vector_png_base64: Optional[str] = None,
    valley_positions_mm: Optional[List[float]] = None,
    blade_width_mm: Optional[float] = None,
    blade_length_mm: Optional[float] = None,
    total_length_mm: Optional[float] = None,
) -> bytes:
    """
    İçinde 2D vektör çizim, tam kumpas/milimetrik geometri tablosu (X konumu, diş aralığı ΔX,
    kesim derinliği, sırttan kalan kalınlık), MACS DFA durumu ve G-Code satırları bulunan
    indirilebilir PDF Kesim Kartı (bytes) üretir.
    """
    if not vector_png_base64:
        vector_png_base64 = generate_2d_key_vector_base64(
            raw_depths_mm=raw_depths_mm,
            bitting_code=bitting_code,
            profile_type=profile_type,
            valley_positions_mm=valley_positions_mm,
            blade_width_mm=blade_width_mm,
            blade_length_mm=blade_length_mm,
            total_length_mm=total_length_mm,
        )

    font_reg, font_bold, font_mono = _ensure_pdf_unicode_fonts()

    pdf_buf = io.BytesIO()
    c = canvas.Canvas(pdf_buf, pagesize=A4)
    page_w, page_h = A4

    # Başlık Çubuğu
    c.setFillColor(colors.HexColor("#0F172A"))
    c.rect(0, page_h - 65, page_w, 65, fill=1, stroke=0)
    c.setFillColor(colors.white)
    c.setFont(font_bold, 14)
    c.drawString(35, page_h - 36, "KeyVault-AI — Endüstriyel CNC & Anahtarcı Kesim Kartı")
    c.setFont(font_reg, 8.8)
    c.drawString(
        35,
        page_h - 52,
        "ISO/IEC 7810 Referans Kart Kalibrasyonlu Tam Kumpas Geometrisi & CNC G-Code Raporu",
    )

    # Meta Bilgiler ve MACS DFA Durumu (çakışmasız sağ-sol hizalama)
    y_cursor = page_h - 86
    c.setFillColor(colors.black)
    c.setFont(font_bold, 10.2)
    c.drawString(35, y_cursor, f"Anahtar Adı: {key_name}")
    c.drawRightString(555, y_cursor, f"Marka / Profil: {profile_type}")

    y_cursor -= 15
    mode_str = (
        f"{bitting_code} (Fabrika Tablosu)"
        if bitting_code
        else "Doğrudan Milimetrik CNC (RAW_MODE)"
    )
    c.setFont(font_reg, 8.6)
    c.drawString(35, y_cursor, f"Kesim Modu: {mode_str}")

    macs_label = f"ÜRETİME UYGUN ({macs_state})" if macs_valid else f"KESİM UYARISI ({macs_state})"
    c.setFillColor(colors.HexColor("#15803D") if macs_valid else colors.HexColor("#DC2626"))
    c.setFont(font_bold, 8.6)
    c.drawRightString(555, y_cursor, f"MACS DFA: {macs_label}")

    # 2D Vektör Çizimi Gömme
    y_cursor -= 175
    try:
        img_bytes = base64.b64decode(vector_png_base64)
        img_reader = ImageReader(io.BytesIO(img_bytes))
        c.drawImage(img_reader, 35, y_cursor, width=520, height=165, preserveAspectRatio=True)
    except Exception:
        c.setFillColor(colors.black)
        c.setFont(font_reg, 9)
        c.drawString(35, y_cursor + 80, "[2D Vektör Çizimi]")

    x_positions = (
        valley_positions_mm
        if valley_positions_mm and len(valley_positions_mm) == len(raw_depths_mm)
        else [round(4.0 + i * 4.5, 2) for i in range(len(raw_depths_mm))]
    )
    eff_blade_w = float(blade_width_mm) if blade_width_mm and blade_width_mm > 2.5 else 6.2
    if max(raw_depths_mm) + 1.5 > eff_blade_w:
        eff_blade_w = round(max(raw_depths_mm) + 3.2, 2)
    eff_blade_len = (
        float(blade_length_mm)
        if blade_length_mm
        else round(max(x_positions[-1] + 3.5, 21.0), 2)
    )
    eff_total_len = float(total_length_mm) if total_length_mm else round(eff_blade_len + 18.0, 2)

    # Genel Anahtar Kumpas Ölçüleri (A4 genişliğine tam oturan tek satır)
    y_cursor -= 18
    c.setFillColor(colors.HexColor("#0F172A"))
    c.setFont(font_bold, 8.2)
    c.drawString(
        35,
        y_cursor,
        f"Genel Kumpas Ölçüleri: Toplam Boy: {eff_total_len:.2f} mm  |  Namlu (X=0 → Uç): {eff_blade_len:.2f} mm  |  Namlu Eni: {eff_blade_w:.2f} mm",
    )

    # Diş Çukuru, Yatay Konum, Aralık ve Kalan Kalınlık Tablosu
    y_cursor -= 22
    c.setFont(font_bold, 10.0)
    c.drawString(35, y_cursor, "1. Tam Milimetrik Diş ve Kumpas Tablosu (Omuz X=0 ve Sırt Referanslı)")

    y_cursor -= 16
    c.setFont(font_bold, 8.2)
    c.drawString(38, y_cursor, "Diş No")
    c.drawString(95, y_cursor, "Yatay Konum (X)")
    c.drawString(190, y_cursor, "Diş Aralığı (ΔX)")
    c.drawString(285, y_cursor, "Kesim Derinliği")
    c.drawString(385, y_cursor, "Kalan Kalınlık (Kumpas)")
    c.drawString(500, y_cursor, "Fabrika Kodu")
    c.line(35, y_cursor - 4, 555, y_cursor - 4)

    bitting_parts = bitting_code.split("-") if bitting_code else ["-"] * len(raw_depths_mm)

    c.setFont(font_reg, 8.2)
    for idx, (x_mm, d_mm) in enumerate(zip(x_positions, raw_depths_mm), start=1):
        y_cursor -= 14
        b_val = bitting_parts[idx - 1] if idx - 1 < len(bitting_parts) else "-"
        dx_mm = x_mm if idx == 1 else (x_mm - x_positions[idx - 2])
        rem_mm = max(0.5, round(eff_blade_w - float(d_mm), 2))
        c.drawString(38, y_cursor, f"Diş #{idx} (D{idx})")
        c.drawString(95, y_cursor, f"{x_mm:.2f} mm")
        c.drawString(190, y_cursor, f"{dx_mm:.2f} mm")
        c.drawString(285, y_cursor, f"-{d_mm:.2f} mm")
        c.drawString(385, y_cursor, f"{rem_mm:.2f} mm")
        c.drawString(500, y_cursor, str(b_val))

    # CNC G-Code Komut Satırları (Kutudan asla taşmayan dinamik 1 veya 2 sütunlu tasarım)
    y_cursor -= 20
    c.setFillColor(colors.HexColor("#0F172A"))
    c.setFont(font_bold, 10.0)
    c.drawString(35, y_cursor, "2. Derlenen ISO 6983 CNC G-Code Komutları (.gcode)")

    y_cursor -= 8
    bottom_margin = 28
    box_height = max(120, y_cursor - bottom_margin)
    box_bottom = y_cursor - box_height

    c.setFillColor(colors.HexColor("#F8FAFC"))
    c.setStrokeColor(colors.HexColor("#CBD5E1"))
    c.setLineWidth(1.0)
    c.roundRect(35, box_bottom, 520, box_height, radius=6, fill=1, stroke=1)

    gcode_lines = [ln for ln in gcode_text.strip().splitlines() if ln.strip()]
    pad_top = 12
    pad_bot = 8
    usable_h = max(40, box_height - pad_top - pad_bot)

    # Satır sayısına göre tek sütun veya 2 sütunlu estetik yerleştirme
    line_step = 8.4
    max_rows_per_col = max(1, int(usable_h // line_step))
    use_two_cols = len(gcode_lines) > max_rows_per_col

    if use_two_cols:
        # 2 sütuna dengeli (yarı yarıya) böl; hem 5 hem 6 pimli programlar simetrik ve taşmadan sığsın
        split_idx = (len(gcode_lines) + 1) // 2
        if split_idx > max_rows_per_col:
            line_step = max(6.6, usable_h / float(split_idx))
        font_sz = 6.5 if line_step < 7.8 else 7.0
        # Orta ayırıcı çizgi
        c.setStrokeColor(colors.HexColor("#E2E8F0"))
        c.setLineWidth(0.8)
        c.line(295, box_bottom + 8, 295, y_cursor - 8)
        c.setFillColor(colors.HexColor("#0F172A"))
        c.setFont(font_mono, font_sz)

        col1 = gcode_lines[:split_idx]
        col2 = gcode_lines[split_idx:]

        ty = y_cursor - pad_top
        for ln in col1:
            txt_fit = ln if len(ln) <= 58 else ln[:55] + "..."
            c.drawString(43, ty, txt_fit)
            ty -= line_step

        ty = y_cursor - pad_top
        for ln in col2:
            txt_fit = ln if len(ln) <= 58 else ln[:55] + "..."
            c.drawString(303, ty, txt_fit)
            ty -= line_step
    else:
        c.setFillColor(colors.HexColor("#0F172A"))
        c.setFont(font_mono, 7.6)
        ty = y_cursor - pad_top
        for ln in gcode_lines:
            if ty < box_bottom + pad_bot:
                break
            c.drawString(45, ty, ln)
            ty -= line_step

    c.showPage()
    c.save()
    pdf_buf.seek(0)
    return pdf_buf.read()
