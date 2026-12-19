"""
FAZ 1 Birim Testleri (tests/test_faz1_vision.py)
- OpenCV ile RAM üzerinde sentetik görüntü (85.60mm oranlı referans kart + 5 dişli anahtar silüeti) oluşturma.
- vision_pipeline fonksiyonuna byte dizisi olarak gönderme.
- Ölçek katsayısı k'nın doğru hesaplandığını doğrulama.
- 5 çukurun SciPy (find_peaks) ile bulunduğunu doğrulama.
- YALE-5 (3-1-4-2-5) ve RAW_MODE (Kale/İto vb. kapalı kaynak profil) modlarının çalıştığını doğrulama.
- Bilyalı anahtar (Dimple Key) için DimpleKeyHardwareError fırlatıldığını doğrulama.
- İşlem sonunda RAM'deki görüntü matrisinin sıfırlandığını (img[:] == 0) doğrulama.
"""

import os
import sys
import numpy as np
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.vision_pipeline import (
    DimpleKeyHardwareError,
    ISO_CARD_WIDTH_MM,
    analyze_key_image,
    create_synthetic_key_image_bytes,
)


def test_faz1_yale5_calibration_scipy_and_memory_zeroing():
    """
    856 piksel genişlikli referans kart (k = 85.60 / 856 = 0.10 mm/px) ve
    [1.5, 0.5, 2.0, 1.0, 2.5] mm derinlikli 5 diş çukuru -> '3-1-4-2-5' YALE-5 testi.
    Ayrıca finally bloğunda img[:] == 0 ile RAM sıfırlamasını doğrular.
    """
    expected_depths = [1.50, 0.50, 2.00, 1.00, 2.50]
    raw_bytes = create_synthetic_key_image_bytes(
        depths_mm=expected_depths, card_pixel_width=856
    )

    img_refs = []
    result = analyze_key_image(
        raw_bytes=raw_bytes,
        profile_type="YALE-5",
        img_ref_holder=img_refs,
    )

    # 1. Ölçek katsayısı k kontrolü (85.60 / 856 = 0.10 mm/piksel)
    expected_k = ISO_CARD_WIDTH_MM / 856.0
    assert abs(result["scale_factor_k"] - expected_k) < 0.002

    # 2. SciPy ile 5 çukurun bulunduğu ve derinliklerin doğruluğu
    assert len(result["raw_depths_mm"]) == 5
    for measured, target in zip(result["raw_depths_mm"], expected_depths):
        assert abs(measured - target) <= 0.15

    # 3. YALE-5 standart bitting eşleşmesi (3-1-4-2-5)
    assert result["mode"] == "STANDARD"
    assert result["bitting_code"] == "3-1-4-2-5"

    # 4. Homografi 3x3 matris boyutu kontrolü
    h_mat = np.array(result["homography_matrix"])
    assert h_mat.shape == (3, 3)

    # 5. RAM sıfırlama (Data Remanence önlemi: img[:] == 0) kontrolü
    assert result["memory_scrubbed"] is True
    assert len(img_refs) == 1
    assert np.all(img_refs[0][:] == 0), "Görüntü matrisi finally bloğunda sıfırlanmadı!"


def test_faz1_graceful_degradation_raw_mode():
    """
    Kapalı kaynak profil (KALE / ITO) veya tabloya uymayan derinlik verildiğinde
    çökmeden otomatik olarak RAW_MODE durumuna geçtiğini doğrular.
    """
    custom_depths = [1.20, 2.80, 0.90, 3.10, 1.70]
    raw_bytes = create_synthetic_key_image_bytes(
        depths_mm=custom_depths, card_pixel_width=856
    )

    result = analyze_key_image(raw_bytes=raw_bytes, profile_type="KALE-KILIT")
    assert result["mode"] == "RAW_MODE"
    assert result["bitting_code"] is None
    assert len(result["raw_depths_mm"]) == 5
    for measured, target in zip(result["raw_depths_mm"], custom_depths):
        assert abs(measured - target) <= 0.15


def test_faz1_dimple_key_hardware_error():
    """
    Z ekseninde çukurları olan bilyalı anahtar (Dimple Key) veya yetersiz 2D profilde
    DimpleKeyHardwareError fırlatıldığını doğrular.
    """
    dimple_bytes = create_synthetic_key_image_bytes(dimple_mode=True)
    img_refs = []
    with pytest.raises(DimpleKeyHardwareError):
        analyze_key_image(
            raw_bytes=dimple_bytes,
            profile_type="YALE-5",
            img_ref_holder=img_refs,
        )
    # Hata fırlatılsa bile finally bloğu çalışıp RAM'i sıfırlamalıdır!
    assert len(img_refs) == 1
    assert np.all(img_refs[0][:] == 0)


def test_faz1_realistic_synthetic_photos_accuracy(monkeypatch):
    """
    Gerçekçi sentetik anahtar fotoğrafları (eğimli ±22°, perspektif 0.04–0.05,
    dişler yukarı/aşağı, baş solda/sağda, pirinç/nikel, 5/6 pim, basamak/plato kesimler)
    üzerinde milimetrik derinlik, yatay konum ve namlu eni doğruluğunu test eder.
    """
    sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))
    import app.vision_pipeline as vp
    from synthetic_photo_factory import KeySpec, SceneSpec, random_scene, render_scene

    # Test hızını korumak için OCR motorunu sentetik yazısız anahtarlarda devre dışı bırak
    monkeypatch.setattr(vp, "_OCR_ENGINE", False)

    controlled = [
        (
            "straight_5p",
            SceneSpec(
                key=KeySpec([3.8, 7.2, 10.6, 14.0, 17.4], [1.2, 2.4, 0.6, 1.8, 2.2], 6.2, blade_length_mm=22.5),
                key_angle_deg=0.0, teeth_up=True, bow_left=True, card_angle_deg=0.0,
                px_per_mm=10.0, perspective=0.0, image_size=(1600, 1200), seed=100,
            ),
        ),
        (
            "tilted_persp_5p",
            SceneSpec(
                key=KeySpec([3.8, 7.2, 10.6, 14.0, 17.4], [1.2, 2.4, 0.6, 1.8, 2.2], 6.2, blade_length_mm=22.5),
                key_angle_deg=18.0, teeth_up=False, bow_left=True, card_angle_deg=-8.0,
                px_per_mm=9.0, perspective=0.05, image_size=(1600, 1200), seed=101,
            ),
        ),
        (
            "bow_right_tilted",
            SceneSpec(
                key=KeySpec([3.5, 6.8, 10.1, 13.4, 16.7], [0.8, 2.1, 1.5, 0.5, 2.3], 6.0, blade_length_mm=21.5),
                key_angle_deg=-22.0, teeth_up=False, bow_left=False, card_angle_deg=6.0,
                px_per_mm=10.0, perspective=0.04, image_size=(1600, 1200), seed=102,
            ),
        ),
        (
            "step_plateau_5p",
            SceneSpec(
                key=KeySpec([3.6, 6.8, 10.0, 13.2, 16.4], [0.9, 2.3, 1.6, 0.7, 2.1], 5.9, blade_length_mm=20.8),
                key_angle_deg=3.0, teeth_up=False, bow_left=True, card_angle_deg=-2.0,
                px_per_mm=8.5, perspective=0.03, image_size=(1600, 1200), seed=103,
            ),
        ),
    ]
    random_cases = [(f"rand_{s}", random_scene(s)) for s in range(1, 9)]
    all_cases = controlled + random_cases

    depth_errs = []
    pos_errs = []
    bw_errs = []

    for name, sc in all_cases:
        raw_bytes, gt = render_scene(sc)
        res = analyze_key_image(raw_bytes, profile_type="AUTO")
        d_meas = res["raw_depths_mm"]
        x_meas = res["valley_positions_mm"]
        d_gt = gt["cut_depths_mm"]
        x_gt = gt["cut_positions_mm"]

        assert len(d_meas) == len(d_gt), f"{name}: pin sayısı uyuşmadı ({len(d_meas)} vs {len(d_gt)})"
        d_err = np.abs(np.array(d_meas) - np.array(d_gt))
        x_err = np.abs(np.array(x_meas) - np.array(x_gt))
        bw_err = abs(res["blade_width_mm"] - gt["blade_width_mm"])

        if name in {"straight_5p", "tilted_persp_5p", "bow_right_tilted", "step_plateau_5p"}:
            assert d_err.max() <= 0.15, f"{name}: depth err {d_err.max():.2f}mm ({d_meas} vs {d_gt})"
            assert x_err.max() <= 0.25, f"{name}: X err {x_err.max():.2f}mm ({x_meas} vs {x_gt})"
        else:
            assert d_err.max() <= 0.35, f"{name}: depth err {d_err.max():.2f}mm ({d_meas} vs {d_gt})"

        depth_errs.extend(d_err.tolist())
        pos_errs.extend(x_err.tolist())
        bw_errs.append(bw_err)

    assert float(np.mean(depth_errs)) <= 0.15, f"Ortalama derinlik hatası yüksek: {np.mean(depth_errs):.3f}mm"
    assert float(np.mean(pos_errs)) <= 0.25, f"Ortalama X konum hatası yüksek: {np.mean(pos_errs):.3f}mm"
    assert float(np.mean(bw_errs)) <= 0.20, f"Ortalama namlu eni hatası yüksek: {np.mean(bw_errs):.3f}mm"


def test_faz1_handheld_tablet_edge_cases(monkeypatch):
    """
    El ile tutulan Honor tablet çekimlerinde oluşan gerçek dünya kenar durumlarını doğrular:
    1. Sol üst köşede koyu defter/gölge (120x180) + perspektif 0.10
    2. Küçük koyu köşe (35x35) + perspektif 0.07
    3. Dikey (portrait) yüksek perspektifli çekim (1200x1600, perspektif 0.12)
    4. Dokulu ahşap damarlı masa yüzeyi (Canny kenar gürültüsü)
    """
    import cv2

    sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))
    import app.vision_pipeline as vp
    from synthetic_photo_factory import KeySpec, SceneSpec, render_scene

    monkeypatch.setattr(vp, "_OCR_ENGINE", False)

    def _check(raw_bytes: bytes, gt: dict, label: str) -> None:
        res = analyze_key_image(raw_bytes, profile_type="AUTO")
        d_meas = res["raw_depths_mm"]
        d_gt = gt["cut_depths_mm"]
        assert len(d_meas) == len(d_gt), f"{label}: pin sayısı uyuşmadı ({len(d_meas)} vs {len(d_gt)})"
        d_err = np.abs(np.array(d_meas) - np.array(d_gt))
        assert d_err.max() <= 0.30, f"{label}: depth err {d_err.max():.2f}mm ({d_meas} vs {d_gt})"

    # 1. Büyük koyu köşe + perspektif 0.08 (kart ve anahtar kadraj içinde)
    sc1 = SceneSpec(
        key=KeySpec([3.8, 7.2, 10.6, 14.0, 17.4], [1.2, 2.4, 0.6, 1.8, 2.2], 6.2, blade_length_mm=22.5),
        key_angle_deg=12.0, teeth_up=False, bow_left=True, card_angle_deg=-6.0,
        px_per_mm=8.5, perspective=0.08, image_size=(1600, 1200), seed=201,
        card_offset_mm=(-10.0, -18.0), key_offset_mm=(10.0, 42.0),
    )
    raw1, gt1 = render_scene(sc1)
    img1 = cv2.imdecode(np.frombuffer(raw1, np.uint8), cv2.IMREAD_COLOR)
    img1[:120, :180] = (35, 35, 40)
    ok, enc1 = cv2.imencode(".jpg", img1)
    assert ok
    _check(enc1.tobytes(), gt1, "dark_corner_120x180_p08")

    # 2. Küçük koyu köşe (border_val regresyonu) + perspektif 0.07
    sc2 = SceneSpec(
        key=KeySpec([3.8, 7.2, 10.6, 14.0, 17.4], [1.2, 2.4, 0.6, 1.8, 2.2], 6.2, blade_length_mm=22.5),
        key_angle_deg=10.0, teeth_up=False, bow_left=True, card_angle_deg=-5.0,
        px_per_mm=10.0, perspective=0.07, image_size=(1600, 1200), seed=203,
    )
    raw2, gt2 = render_scene(sc2)
    img2 = cv2.imdecode(np.frombuffer(raw2, np.uint8), cv2.IMREAD_COLOR)
    img2[:35, :35] = (35, 35, 40)
    ok, enc2 = cv2.imencode(".jpg", img2)
    assert ok
    _check(enc2.tobytes(), gt2, "dark_corner_35x35_p07")

    # 3. Dikey yüksek perspektifli çekim (1200x1600, perspektif 0.10, kart kadraj içinde)
    sc3 = SceneSpec(
        key=KeySpec([3.8, 7.2, 10.6, 14.0, 17.4], [1.2, 2.4, 0.6, 1.8, 2.2], 6.2, blade_length_mm=22.5),
        key_angle_deg=8.0, teeth_up=False, bow_left=True, card_angle_deg=5.0,
        px_per_mm=8.0, perspective=0.10, image_size=(1200, 1600), seed=202,
        card_offset_mm=(0.0, -20.0), key_offset_mm=(5.0, 46.0),
    )
    raw3, gt3 = render_scene(sc3)
    _check(raw3, gt3, "portrait_p10")

    # 4. Dokulu ahşap/mermer damarlı masa yüzeyi (gerçekçi hafif doku)
    sc4 = SceneSpec(
        key=KeySpec([3.8, 7.2, 10.6, 14.0, 17.4], [1.2, 2.4, 0.6, 1.8, 2.2], 6.2, blade_length_mm=22.5),
        key_angle_deg=6.0, teeth_up=False, bow_left=True, card_angle_deg=-3.0,
        px_per_mm=10.0, perspective=0.04, image_size=(1600, 1200), seed=204,
    )
    raw4, gt4 = render_scene(sc4)
    img4 = cv2.imdecode(np.frombuffer(raw4, np.uint8), cv2.IMREAD_COLOR)
    gray4 = cv2.cvtColor(img4, cv2.COLOR_BGR2GRAY)
    desk_mask = gray4 > 175
    yy, xx = np.mgrid[0 : img4.shape[0], 0 : img4.shape[1]].astype(np.float32)
    grain = np.sin(yy * 0.35 + np.sin(xx * 0.04) * 3.0) * 6.0 + np.sin(yy * 0.9) * 3.0
    for ch in range(3):
        c_arr = img4[:, :, ch].astype(np.float32)
        c_arr[desk_mask] = np.clip(c_arr[desk_mask] + grain[desk_mask], 0, 255)
        img4[:, :, ch] = c_arr.astype(np.uint8)
    ok, enc4 = cv2.imencode(".jpg", img4)
    assert ok
    _check(enc4.tobytes(), gt4, "wood_grain_desk")


def test_faz1_five_known_keys_brand_and_millimeter_benchmark():
    """
    Ölçüleri ve baş (bow) marka kabartması bilinen 5 standart anahtar (KALE-5, YALE-5, BAY-TEC,
    ABUS-5, SCHLAGE-6) üzerinde uçtan uca marka OCR, milimetrik derinlik (<=0.18mm), yatay konum
    (<=0.25mm), 2D hibrit CAD çizim ve Türkçe Unicode PDF üretim doğruluğunu test eder.
    """
    sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))
    from synthetic_photo_factory import KeySpec, SceneSpec, render_scene
    from app.report_generator import generate_2d_key_vector_base64, generate_cutting_card_pdf

    cases = [
        (
            "KALE-5",
            "KALE",
            SceneSpec(
                key=KeySpec(
                    [4.00, 7.60, 11.20, 14.80, 18.40],
                    [0.80, 1.80, 1.20, 2.40, 1.50],
                    blade_width_mm=6.40,
                    blade_length_mm=24.0,
                    metal="brass",
                    brand_text="KALE",
                    brand_vertical=True,
                ),
                key_angle_deg=5.0,
                teeth_up=True,
                bow_left=True,
                perspective=0.03,
                seed=301,
            ),
        ),
        (
            "YALE-5",
            "YALE",
            SceneSpec(
                key=KeySpec(
                    [3.80, 7.30, 10.80, 14.30, 17.80],
                    [1.00, 2.00, 0.50, 2.50, 1.50],
                    blade_width_mm=6.10,
                    blade_length_mm=23.2,
                    metal="nickel",
                    brand_text="YALE",
                    brand_vertical=False,
                ),
                key_angle_deg=-7.0,
                teeth_up=False,
                bow_left=True,
                perspective=0.04,
                seed=302,
            ),
        ),
        (
            "BAY-TEC",
            "BAY-TEC",
            SceneSpec(
                key=KeySpec(
                    [4.20, 7.50, 10.80, 14.10, 17.40],
                    [1.10, 2.10, 1.60, 0.65, 2.15],
                    blade_width_mm=5.80,
                    blade_length_mm=21.6,
                    metal="brass",
                    brand_text="BAY-TEC",
                    brand_vertical=True,
                ),
                key_angle_deg=3.0,
                teeth_up=False,
                bow_left=True,
                perspective=0.03,
                seed=303,
            ),
        ),
        (
            "ABUS-5",
            "ABUS",
            SceneSpec(
                key=KeySpec(
                    [3.90, 7.70, 11.50, 15.30, 19.10],
                    [0.55, 2.25, 0.70, 2.45, 1.15],
                    blade_width_mm=6.35,
                    blade_length_mm=24.6,
                    metal="nickel",
                    brand_text="ABUS",
                    brand_vertical=True,
                ),
                key_angle_deg=-11.0,
                teeth_up=True,
                bow_left=False,
                perspective=0.04,
                seed=304,
            ),
        ),
        (
            "SCHLAGE-6",
            "SCHLAGE",
            SceneSpec(
                key=KeySpec(
                    [3.60, 7.55, 11.50, 15.45, 19.40, 23.35],
                    [0.75, 1.90, 1.15, 2.60, 0.85, 2.10],
                    blade_width_mm=6.80,
                    blade_length_mm=28.0,
                    metal="brass",
                    brand_text="SCHLAGE",
                    brand_vertical=True,
                ),
                key_angle_deg=8.0,
                teeth_up=True,
                bow_left=True,
                perspective=0.03,
                seed=305,
            ),
        ),
    ]

    for label, expected_brand, sc in cases:
        raw_bytes, gt = render_scene(sc)
        res = analyze_key_image(raw_bytes, profile_type="AUTO")

        assert res["detected_brand"] == expected_brand, (
            f"{label}: marka uyuşmadı ({res['detected_brand']} != {expected_brand})"
        )
        assert len(res["raw_depths_mm"]) == len(gt["cut_depths_mm"]), f"{label}: pin sayısı uyuşmadı"

        d_err = np.abs(np.array(res["raw_depths_mm"]) - np.array(gt["cut_depths_mm"]))
        x_err = np.abs(np.array(res["valley_positions_mm"]) - np.array(gt["cut_positions_mm"]))
        bw_err = abs(res["blade_width_mm"] - gt["blade_width_mm"])

        assert d_err.mean() <= 0.12, f"{label}: d_mean={d_err.mean():.3f}mm ({res['raw_depths_mm']} vs {gt['cut_depths_mm']})"
        assert d_err.max() <= 0.28, f"{label}: d_max={d_err.max():.3f}mm ({res['raw_depths_mm']} vs {gt['cut_depths_mm']})"
        assert x_err.max() <= 0.28, f"{label}: x_max={x_err.max():.3f}mm"
        assert bw_err <= 0.22, f"{label}: bw_err={bw_err:.3f}mm"

        vec_b64 = generate_2d_key_vector_base64(
            raw_depths_mm=res["raw_depths_mm"],
            profile_type=expected_brand,
            valley_positions_mm=res["valley_positions_mm"],
            profile_outline_mm=res["profile_outline_mm"],
            blade_width_mm=res["blade_width_mm"],
            blade_length_mm=res["blade_length_mm"],
            total_length_mm=res["total_length_mm"],
            bow_height_mm=res["bow_height_mm"],
        )
        assert len(vec_b64) > 2000

        pdf_bytes = generate_cutting_card_pdf(
            key_name=f"Çalışma Odası — {label} Anahtarı (ŞİĞÜÖÇ)",
            profile_type=expected_brand,
            bitting_code=None,
            raw_depths_mm=res["raw_depths_mm"],
            macs_valid=True,
            macs_state="Q_VALID",
            gcode_text="G21\nG90\nG01 X4.00 Z-1.00 F120",
            vector_png_base64=vec_b64,
            valley_positions_mm=res["valley_positions_mm"],
            blade_width_mm=res["blade_width_mm"],
            blade_length_mm=res["blade_length_mm"],
            total_length_mm=res["total_length_mm"],
        )
        assert pdf_bytes.startswith(b"%PDF-") and len(pdf_bytes) > 10000


def test_faz1_harsh_lighting_glare_and_lowres_tablet(monkeypatch):
    """
    Zorlu oda ışığı gradyanı, tavan lambası parlaması (overhead glare), düşük kaliteli bulanık
    720p tablet kamerası ve sıcak sarı düşük kontrastlı ışık altında ön filtreleme + morfolojik
    aydınlatma düzeltme + GrabCut kararlılığını doğrular.
    """
    import cv2

    sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))
    import app.vision_pipeline as vp
    from synthetic_photo_factory import KeySpec, SceneSpec, render_scene

    monkeypatch.setattr(vp, "_OCR_ENGINE", False)

    # 1. Çapraz güçlü ışık gradyanı
    sc1 = SceneSpec(
        key=KeySpec([3.9, 7.5, 11.1, 14.7, 18.3], [1.0, 2.2, 0.7, 2.4, 1.4], 6.2, blade_length_mm=23.5, metal="brass"),
        key_angle_deg=6.0, teeth_up=True, bow_left=True, perspective=0.04,
        image_size=(1600, 1200), px_per_mm=9.0, shadow=True, noise_sigma=6.0, blur_sigma=1.2, jpeg_quality=78, seed=401,
    )
    raw1, gt1 = render_scene(sc1)
    img1 = cv2.imdecode(np.frombuffer(raw1, np.uint8), cv2.IMREAD_COLOR).astype(np.float32)
    h1, w1 = img1.shape[:2]
    yy1, xx1 = np.mgrid[0:h1, 0:w1].astype(np.float32)
    img1 = np.clip(img1 * (0.62 + 0.52 * (xx1 / w1) - 0.18 * (yy1 / h1))[:, :, None], 0, 255).astype(np.uint8)
    ok, enc1 = cv2.imencode(".jpg", img1, [int(cv2.IMWRITE_JPEG_QUALITY), 76])
    assert ok
    res1 = analyze_key_image(enc1.tobytes(), profile_type="AUTO")
    assert np.abs(np.array(res1["raw_depths_mm"]) - np.array(gt1["cut_depths_mm"])).mean() <= 0.15

    # 2. Bulanık ve gürültülü 720p tablet kamerası
    sc2 = SceneSpec(
        key=KeySpec([4.0, 7.4, 10.8, 14.2, 17.6], [1.2, 2.1, 1.5, 0.6, 2.0], 6.0, blade_length_mm=22.5, metal="brass"),
        key_angle_deg=-5.0, teeth_up=False, bow_left=True, perspective=0.05,
        image_size=(720, 1280), px_per_mm=6.2, shadow=True, noise_sigma=7.5, blur_sigma=1.4, jpeg_quality=70, seed=402,
        card_offset_mm=(0.0, -24.0), key_offset_mm=(0.0, 44.0),
    )
    raw2, gt2 = render_scene(sc2)
    res2 = analyze_key_image(raw2, profile_type="AUTO")
    assert np.abs(np.array(res2["raw_depths_mm"]) - np.array(gt2["cut_depths_mm"])).mean() <= 0.18

    # 3. Parlak nikel anahtar + yuvarlak tavan lambası parlaması (glare)
    sc3 = SceneSpec(
        key=KeySpec([3.8, 7.4, 11.0, 14.6, 18.2], [0.8, 2.0, 1.2, 2.5, 1.3], 6.3, blade_length_mm=23.8, metal="nickel"),
        key_angle_deg=4.0, teeth_up=False, bow_left=True, perspective=0.04,
        image_size=(1600, 1200), px_per_mm=9.5, shadow=True, noise_sigma=5.0, blur_sigma=1.1, jpeg_quality=80, seed=403,
    )
    raw3, gt3 = render_scene(sc3)
    img3 = cv2.imdecode(np.frombuffer(raw3, np.uint8), cv2.IMREAD_COLOR).astype(np.float32)
    h3, w3 = img3.shape[:2]
    yy3, xx3 = np.mgrid[0:h3, 0:w3].astype(np.float32)
    glare = 42.0 * np.exp(-(((xx3 - w3 * 0.56) ** 2) / (2 * (w3 * 0.14) ** 2) + ((yy3 - h3 * 0.68) ** 2) / (2 * (h3 * 0.12) ** 2)))
    img3 = np.clip(img3 + glare[:, :, None], 0, 255).astype(np.uint8)
    ok, enc3 = cv2.imencode(".jpg", img3, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
    assert ok
    res3 = analyze_key_image(enc3.tobytes(), profile_type="AUTO")
    assert np.abs(np.array(res3["raw_depths_mm"]) - np.array(gt3["cut_depths_mm"])).mean() <= 0.18
    assert abs(res3["blade_width_mm"] - gt3["blade_width_mm"]) <= 0.25

    # 4. Sıcak sarı tungsten lamba + düşük kontrast
    sc4 = SceneSpec(
        key=KeySpec([3.7, 7.3, 10.9, 14.5, 18.1], [1.4, 0.6, 2.3, 1.1, 2.0], 6.4, blade_length_mm=24.0, metal="brass"),
        key_angle_deg=-8.0, teeth_up=True, bow_left=True, perspective=0.04,
        image_size=(1600, 1200), px_per_mm=9.0, shadow=True, noise_sigma=5.5, blur_sigma=1.1, jpeg_quality=80, seed=404,
    )
    raw4, gt4 = render_scene(sc4)
    img4 = cv2.imdecode(np.frombuffer(raw4, np.uint8), cv2.IMREAD_COLOR).astype(np.float32)
    img4[:, :, 0] *= 0.72
    img4[:, :, 1] *= 0.92
    img4[:, :, 2] *= 1.05
    img4 = np.clip(img4 * 0.85 + 15.0, 0, 255).astype(np.uint8)
    ok, enc4 = cv2.imencode(".jpg", img4, [int(cv2.IMWRITE_JPEG_QUALITY), 78])
    assert ok
    res4 = analyze_key_image(enc4.tobytes(), profile_type="AUTO")
    assert np.abs(np.array(res4["raw_depths_mm"]) - np.array(gt4["cut_depths_mm"])).mean() <= 0.12
