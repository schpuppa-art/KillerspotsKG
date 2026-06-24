# KillerSpotsKG.avsi — обёртка для KillerSpotsMask (C++ детектор маски).
#
# Детектор: выпадение относительно двух MC-компенсированных соседей.
# Грязь — пиксель, которого нет НИ в предыдущем, НИ в следующем кадре
# (после компенсации движения): отличается от обоих в одну сторону.
# Зерно — независимый шум, редко выбивается из обоих сразу → давится.
# Движение скомпенсировано MVTools → не ложит маску.
#
# Гарантия зерна: финал = mt_merge(o, clean, mask) — вне маски пиксель
# бит-в-бит равен оригиналу.
#
# Параметры:
#   t_temporal — порог выпадения (главный). Выше пика зерна (≈4-5σ),
#                ниже контраста грязи. Для σ≈8-10 зерна старт ~40.
#   spot_max   — фильтр размера: компонента ≤ spot_max по обеим осям = грязь
#                (режет крупное: огонь/движение). 0 = выкл.
#   scratch_w  — узкая ось компоненты ≤ этого = царапина (любой длины). 0 = выкл.
#   dilate/bbox_x/bbox_y — расширение маски перед патчем.
#
# Требования: MVTools, RGTools, MaskTools2, KillerSpotsMask.dll, AviSynth+.

Function KillerSpotsKG(clip o, \
                       int "t_temporal", \
                       int "spot_max", int "scratch_w", \
                       int "sector", int "motion_thr", int "motion_grow", \
                       int "fade_thr", \
                       string "scenes_file", int "frame_offset", \
                       int "dilate", int "bbox_x", int "bbox_y", \
                       bool "show_mask", bool "show_clean", bool "show_motion")
{
    t_temporal = Default(t_temporal, 40)
    spot_max   = Default(spot_max,    0)
    scratch_w  = Default(scratch_w,   0)
    sector     = Default(sector,     32)
    motion_thr = Default(motion_thr, 15)
    motion_grow = Default(motion_grow, 1)
    fade_thr   = Default(fade_thr,   12)
    scenes_file = Default(scenes_file, "")
    frame_offset = Default(frame_offset, 0)
    dilate     = Default(dilate,      1)
    bbox_x     = Default(bbox_x,      0)
    bbox_y     = Default(bbox_y, bbox_x)
    show_mask  = Default(show_mask,  false)
    show_clean = Default(show_clean, false)
    show_motion = Default(show_motion, false)

    Assert(dilate >= 0 && dilate <= 5, "dilate must be 0..5")
    Assert(bbox_x >= 0 && bbox_x <= 50, "bbox_x must be 0..50")
    Assert(bbox_y >= 0 && bbox_y <= 50, "bbox_y must be 0..50")

    # ---- MVTools: MC-соседи delta=1 (для детектора и median-clean) ----
    osup = o.MSuper(pel=2, sharp=2)
    bv1  = osup.MAnalyse(isb=true,  delta=1, blksize=8, overlap=4, search=4)
    fv1  = osup.MAnalyse(isb=false, delta=1, blksize=8, overlap=4, search=4)
    bc1  = o.MCompensate(osup, bv1)
    fc1  = o.MCompensate(osup, fv1)

    # ---- маска: выпадение o относительно fc1 (вперёд) и bc1 (назад) ----
    # + блочный детектор движения: сектор с движением не чистится совсем.
    mask_raw = o.KillerSpotsMask(fc1, bc1, t_temporal=t_temporal, \
                                 spot_max=spot_max, scratch_w=scratch_w, \
                                 sector=sector, motion_thr=motion_thr, \
                                 motion_grow=motion_grow, fade_thr=fade_thr, \
                                 scenes_file=scenes_file, frame_offset=frame_offset, \
                                 show_motion=show_motion)

    # show_motion: детектор вернул карту движения на фоне исходника —
    # отдаём напрямую, без dilate/bbox/merge (это диагностика, не маска).
    return show_motion ? mask_raw : KillerSpotsKG_finish( \
        o, mask_raw, fc1, bc1, dilate, bbox_x, bbox_y, \
        show_mask, show_clean)
}

Function KillerSpotsKG_finish(clip o, clip mask_raw, \
        clip fc1, clip bc1, \
        int dilate, int bbox_x, int bbox_y, \
        bool show_mask, bool show_clean)
{
    # ---- clean: temporal median трёх кадров median(fc1, o, bc1) ----
    # В точке грязи: грязь только в o, в fc1/bc1 на этом месте чистый фон →
    # median выбрасывает грязь, берёт фон. argmin-к-ref НЕ годится: ref
    # сделан из грязного o, argmin тянулся бы к самой грязи.
    clean = Interleave(fc1, o, bc1).Clense().SelectEvery(3, 1)

    # ---- dilate + bbox ----
    m1 = (dilate >= 1) ? mask_raw.mt_inflate() : mask_raw
    m2 = (dilate >= 2) ? m1.mt_inflate() : m1
    m3 = (dilate >= 3) ? m2.mt_inflate() : m2
    m4 = (dilate >= 4) ? m3.mt_inflate() : m3
    md = (dilate >= 5) ? m4.mt_inflate() : m4
    mask = ((bbox_x > 0) || (bbox_y > 0)) \
        ? md.mt_expand_multi(sw=bbox_x, sh=bbox_y) : md

    # ---- патч: вне маски бит-в-бит o (зерно нетронуто) ----
    merged = mt_merge(o, clean, mask, luma=true)

    return show_clean ? clean : (show_mask ? mask : merged)
}
