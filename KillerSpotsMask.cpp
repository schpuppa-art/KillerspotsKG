// KillerSpotsMask.cpp — детектор маски точечной грязи (dropout-vs-neighbors).
//
// Назначение: отдать маску (Y=0/255), помечающую ТОЛЬКО грязь (выпадения,
// пыль, точки), и НЕ помечающую зерно, движение и стабильный контент.
// Патч НЕ делается — маска применяется в avsi через mt_merge, где вне
// маски пиксель бит-в-бит равен оригиналу (зерно не страдает).
//
// Критерий (ядро): грязь — пиксель, которого нет НИ в предыдущем, НИ в
// следующем кадре после компенсации движения. Он отличается от ОБОИХ
// MC-соседей в ОДНУ сторону (систематический выброс).
//
//   df = cur - fwd ;  db = cur - bwd
//   DIRTY = |df| > t_temporal  AND  |db| > t_temporal  AND  sign(df)==sign(db)
//
// Зерно: независимый межкадровый шум — cur отличается от fwd и bwd
// случайно; вероятность что ОБА отличия велики И в одну сторону падает
// квадратично → зерно давится. Порог t_temporal ставится выше пика зерна
// (≈4-5σ) и ниже контраста грязи; для σ≈8-10 старт ~40.
// Движение: скомпенсировано MVTools (fwd/bwd = MC-соседи) → cur ≈ оба → 0.
// Fade: глобальный яркостный сдвиг компенсируется вычитанием среднего
// сдвига по кадру (см. compute_dropout) → fade не даёт ложных срабатываний.
//
// fwd/bwd — MC-компенсированные соседи (fc1, bc1) строятся в avsi-обёртке.
//
// Доп. фильтр размера (spot_max/scratch_w): connected-components убирает
// компоненты "огня/движения" — толстые по ОБЕИМ осям и крупные; оставляет
// мелкие точки (≤ spot_max) и тонкие царапины (узкая ось ≤ scratch_w).
//
// Вход: YV12. Маска по плоскости Y; U/V выхода = 128 (нейтраль).
//
// Сборка (x64 Native Tools Command Prompt for VS 2022):
//   cl /LD /EHsc /O2 KillerSpotsMask.cpp
// Старый DLL из plugins64 удалить перед заменой.

#define NOMINMAX
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include "avisynth.h"

#include <vector>
#include <cstdint>
#include <climits>
#include <cstdio>
#include <cstdlib>
#include <algorithm>

// ─────────────────────────────────────────────────────────────────────────
//  Чтение scuts.txt (формат SCDetectEOD): число + опциональный #-комментарий.
//  Парсер как во всех плагинах: strtol на начале строки, остаток отбрасываем.
//  Кадр 0 в файле не ожидается. Cyrillic-пути на ru-Windows: fopen_utf8 через
//  MultiByteToWideChar + _wfopen.
// ─────────────────────────────────────────────────────────────────────────
static FILE* fopen_utf8(const char* path) {
    int wlen = MultiByteToWideChar(CP_UTF8, 0, path, -1, nullptr, 0);
    if (wlen <= 0) {
        // путь не UTF-8 (ANSI/cp1251) — пробуем как есть
        return fopen(path, "rb");
    }
    std::vector<wchar_t> wpath(wlen);
    MultiByteToWideChar(CP_UTF8, 0, path, -1, wpath.data(), wlen);
    FILE* f = _wfopen(wpath.data(), L"rb");
    if (!f) f = fopen(path, "rb");   // fallback на ANSI
    return f;
}

// Загрузить границы сцен из файла в отсортированный вектор.
// Возвращает false, если файл не открылся.
static bool load_scenes(const char* path, std::vector<int>& out) {
    FILE* f = fopen_utf8(path);
    if (!f) return false;
    char line[512];
    while (fgets(line, sizeof(line), f)) {
        char* end = nullptr;
        long v = strtol(line, &end, 10);
        if (end != line && v > 0)        // кадр 0 не берём
            out.push_back((int)v);
    }
    fclose(f);
    std::sort(out.begin(), out.end());
    out.erase(std::unique(out.begin(), out.end()), out.end());
    return true;
}

// ─────────────────────────────────────────────────────────────────────────
// ─────────────────────────────────────────────────────────────────────────

// Per-pixel детектор выпадения относительно двух MC-соседей,
// с компенсацией глобального яркостного сдвига (fade).
// На fade весь кадр сдвигается по яркости согласованно → cur отличается
// от обоих соседей в одну сторону ПО ВСЕМУ КАДРУ → ложные срабатывания.
// Вычитаем средний сдвиг (cur-fwd) и (cur-bwd) по кадру: fade обнуляется,
// локальная грязь (выбивается сильнее глобального дрейфа) остаётся.
//   mdf = mean(cur-fwd) ;  mdb = mean(cur-bwd)        — глобальный fade-сдвиг
//   df = (cur-fwd) - mdf ;  db = (cur-bwd) - mdb       — после компенсации
//   DIRTY = |df| > t  AND  |db| > t  AND  sign(df)==sign(db)
// out — width*height байт 0/1.
static void compute_dropout(
    const uint8_t* cur, int cp,
    const uint8_t* fwd, int fp,
    const uint8_t* bwd, int bp,
    int w, int h, int t, uint8_t* out)
{
    // предпроход: средний сдвиг яркости по всему кадру (fade-компенсация)
    long long sum_df = 0, sum_db = 0;
    for (int y = 0; y < h; ++y) {
        const uint8_t* c = cur + (size_t)y * cp;
        const uint8_t* f = fwd + (size_t)y * fp;
        const uint8_t* b = bwd + (size_t)y * bp;
        for (int x = 0; x < w; ++x) {
            sum_df += (int)c[x] - (int)f[x];
            sum_db += (int)c[x] - (int)b[x];
        }
    }
    const long long npix = (long long)w * h;
    const int mdf = (int)(sum_df / npix);
    const int mdb = (int)(sum_db / npix);

    for (int y = 0; y < h; ++y) {
        const uint8_t* c = cur + (size_t)y * cp;
        const uint8_t* f = fwd + (size_t)y * fp;
        const uint8_t* b = bwd + (size_t)y * bp;
        uint8_t* o = out + (size_t)y * w;
        for (int x = 0; x < w; ++x) {
            int df = ((int)c[x] - (int)f[x]) - mdf;   // компенсированный сдвиг
            int db = ((int)c[x] - (int)b[x]) - mdb;
            int adf = df < 0 ? -df : df;
            int adb = db < 0 ? -db : db;
            bool same_sign = (df > 0 && db > 0) || (df < 0 && db < 0);
            o[x] = (adf > t && adb > t && same_sign) ? 1 : 0;
        }
    }
}

// ─────────────────────────────────────────────────────────────────────────
//  Connected-components фильтр по габаритам bbox (8-связность, union-find).
//  Удаляет из маски компоненты "огня/движения" — толстые по ОБЕИМ осям и
//  крупные. Сохраняет: мелкие точки (max_dim <= spot_max) и тонкие царапины
//  (min_dim <= scratch_w, любой длины).
//
//  mask: width*height байт 0/1, модифицируется на месте (огонь → 0).
//  spot_max==0 и scratch_w==0 → фильтр выключен (ничего не трогаем).
// ─────────────────────────────────────────────────────────────────────────
static void filter_components_by_bbox(
    uint8_t* mask, int w, int h, int spot_max, int scratch_w)
{
    if (spot_max <= 0 && scratch_w <= 0) return;   // фильтр выключен

    const int N = w * h;
    std::vector<int> label((size_t)N, 0);          // 0 = фон
    std::vector<int> parent;                       // union-find, 1-indexed
    parent.reserve(1024);
    parent.push_back(0);                           // [0] не используется

    auto find = [&](int a) -> int {
        while (parent[a] != a) { parent[a] = parent[parent[a]]; a = parent[a]; }
        return a;
    };
    auto unite = [&](int a, int b) {
        a = find(a); b = find(b);
        if (a != b) { if (a < b) parent[b] = a; else parent[a] = b; }
    };

    // Проход 1: разметка с union соседей (слева, сверху, верх-лево, верх-право).
    for (int y = 0; y < h; ++y) {
        for (int x = 0; x < w; ++x) {
            int idx = y * w + x;
            if (!mask[idx]) continue;
            int best = 0;
            auto consider = [&](int nx, int ny) {
                if (nx < 0 || nx >= w || ny < 0 || ny >= h) return;
                int nl = label[ny * w + nx];
                if (nl == 0) return;
                if (best == 0) best = nl;
                else unite(best, nl);
            };
            consider(x - 1, y);       // слева
            consider(x - 1, y - 1);   // верх-лево
            consider(x,     y - 1);   // сверху
            consider(x + 1, y - 1);   // верх-право
            if (best == 0) {
                int nl = (int)parent.size();
                parent.push_back(nl);
                label[idx] = nl;
            } else {
                label[idx] = best;
            }
        }
    }

    // Проход 2: bbox каждого корневого лейбла.
    const int M = (int)parent.size();
    std::vector<int> minx((size_t)M, INT32_MAX), miny((size_t)M, INT32_MAX);
    std::vector<int> maxx((size_t)M, -1),        maxy((size_t)M, -1);
    for (int y = 0; y < h; ++y) {
        for (int x = 0; x < w; ++x) {
            int idx = y * w + x;
            if (!mask[idx]) continue;
            int r = find(label[idx]);
            if (x < minx[r]) minx[r] = x;
            if (x > maxx[r]) maxx[r] = x;
            if (y < miny[r]) miny[r] = y;
            if (y > maxy[r]) maxy[r] = y;
        }
    }

    // keep-решение по каждому корню.
    std::vector<uint8_t> keep((size_t)M, 0);
    for (int r = 1; r < M; ++r) {
        if (maxx[r] < 0) continue;                 // не корень / пусто
        int bw = maxx[r] - minx[r] + 1;
        int bh = maxy[r] - miny[r] + 1;
        int mn = bw < bh ? bw : bh;
        int mx = bw > bh ? bw : bh;
        bool is_dirt = false;
        if (spot_max  > 0 && mx <= spot_max)  is_dirt = true;  // точка
        if (scratch_w > 0 && mn <= scratch_w) is_dirt = true;  // царапина
        keep[r] = is_dirt ? 1 : 0;
    }

    // Проход 3: занулить пиксели не-keep компонент (огонь/движение).
    for (int i = 0; i < N; ++i) {
        if (!mask[i]) continue;
        int r = find(label[i]);
        if (!keep[r]) mask[i] = 0;
    }
}

// ─────────────────────────────────────────────────────────────────────────
class KillerSpotsMask : public GenericVideoFilter {
    PClip fwd_;          // MC-сосед вперёд (fc1 из avsi)
    PClip bwd_;          // MC-сосед назад  (bc1 из avsi)
    int t_temporal_;     // порог выпадения относительно обоих соседей
    int spot_max_;       // фильтр размера: точка <= spot_max по обеим осям
    int scratch_w_;      // фильтр размера: узкая ось <= scratch_w (царапина)
    int sector_;         // сторона сектора движения, px (0 = детектор движения выкл)
    int motion_thr_;     // порог SAD/пиксель: сектор выше → движется → не чистить
    int motion_grow_;    // расширение зоны движения на N секторов (накрыть кромку)
    int fade_thr_;       // порог среднего сдвига кадра: выше → fade/cut → не чистить (0=выкл)
    bool show_motion_;   // диагностика: вывести карту движения вместо маски
    std::vector<int> scenes_;  // границы сцен из scuts.txt (отсортированы)
    int frame_offset_;   // n_scuts = n - frame_offset (для AVS2/QTGMC bob)

public:
    KillerSpotsMask(PClip _child, PClip _fwd, PClip _bwd,
                    int t_temporal, int spot_max, int scratch_w,
                    int sector, int motion_thr, int motion_grow,
                    int fade_thr, const char* scenes_file, int frame_offset,
                    bool show_motion, IScriptEnvironment* env)
        : GenericVideoFilter(_child), fwd_(_fwd), bwd_(_bwd),
          t_temporal_(t_temporal),
          spot_max_(spot_max), scratch_w_(scratch_w),
          sector_(sector), motion_thr_(motion_thr), motion_grow_(motion_grow),
          fade_thr_(fade_thr), show_motion_(show_motion),
          frame_offset_(frame_offset)
    {
        if (!vi.IsYV12())
            env->ThrowError("KillerSpotsMask: input must be YV12");
        if (!fwd_ || !bwd_)
            env->ThrowError("KillerSpotsMask: fwd and bwd clips required "
                            "(pass MC-compensated neighbors fc1, bc1)");
        const VideoInfo& vf = fwd_->GetVideoInfo();
        const VideoInfo& vb = bwd_->GetVideoInfo();
        if (!vf.IsYV12() || vf.width != vi.width || vf.height != vi.height ||
            !vb.IsYV12() || vb.width != vi.width || vb.height != vi.height)
            env->ThrowError("KillerSpotsMask: fwd/bwd must be YV12 same size");
        // scenes_file задан и непуст → загрузить границы (по протоколу)
        if (scenes_file && scenes_file[0]) {
            if (!load_scenes(scenes_file, scenes_))
                env->ThrowError("KillerSpotsMask: cannot open scenes_file");
        }
    }

    // Кадр n граничный, если n есть в списке (is_first) ИЛИ n+1 есть (is_last).
    // Семантика SpliceDetect. Применяется frame_offset для AVS2.
    bool is_scene_boundary(int n) const {
        if (scenes_.empty()) return false;
        int ns = n - frame_offset_;
        bool is_first = std::binary_search(scenes_.begin(), scenes_.end(), ns);
        bool is_last  = std::binary_search(scenes_.begin(), scenes_.end(), ns + 1);
        return is_first || is_last;
    }

    // Пустая маска (кадр не чистится): Y=0, U/V=128.
    PVideoFrame make_empty_mask(IScriptEnvironment* env) {
        PVideoFrame dst = env->NewVideoFrame(vi);
        uint8_t* dy = dst->GetWritePtr(PLANAR_Y);
        int dyp = dst->GetPitch(PLANAR_Y);
        for (int y = 0; y < vi.height; ++y)
            memset(dy + (size_t)y * dyp, 0, vi.width);
        const int cw = vi.width >> 1, ch = vi.height >> 1;
        for (int pl = 0; pl < 2; ++pl) {
            uint8_t* pp = dst->GetWritePtr(pl == 0 ? PLANAR_U : PLANAR_V);
            int ppp = dst->GetPitch(pl == 0 ? PLANAR_U : PLANAR_V);
            for (int y = 0; y < ch; ++y)
                memset(pp + (size_t)y * ppp, 128, cw);
        }
        return dst;
    }

    PVideoFrame __stdcall GetFrame(int n, IScriptEnvironment* env) override {
        const int w = vi.width;
        const int h = vi.height;

        // ─── граница сцены из scuts.txt ───
        // Выверенные оператором cut'ы. На граничном кадре (is_first ИЛИ
        // is_last) замена отключается: кадр на стыке сцен, median/dropout
        // притащил бы мусор из чужой сцены. Проверка до получения соседей.
        if (is_scene_boundary(n))
            return make_empty_mask(env);

        PVideoFrame src = child->GetFrame(n, env);
        PVideoFrame ff  = fwd_->GetFrame(n, env);
        PVideoFrame bf  = bwd_->GetFrame(n, env);

        const uint8_t* sy = src->GetReadPtr(PLANAR_Y);
        const uint8_t* fy = ff->GetReadPtr(PLANAR_Y);
        const uint8_t* by = bf->GetReadPtr(PLANAR_Y);
        const int sp = src->GetPitch(PLANAR_Y);
        const int fp = ff->GetPitch(PLANAR_Y);
        const int bp = bf->GetPitch(PLANAR_Y);

        // ─── детектор fade / перехода сцены ───
        // На fade и cut кадр глобально отличается от соседей по яркости →
        // dropout-детектор ложно срабатывает по всему кадру. Считаем средний
        // АБСОЛЮТНЫЙ сдвиг кадра к СЫРЫМ соседям N-1/N+1; если выше fade_thr —
        // это fade/переход, чистку отключаем целиком (пустая маска → merged=o).
        // Сырые соседи (не MC): fade/cut — глобальное изменение, MC не нужен.
        if (fade_thr_ > 0) {
            const int last = vi.num_frames - 1;
            int pn = n - 1; if (pn < 0)   pn = 0;
            int nx = n + 1; if (nx > last) nx = last;
            PVideoFrame rp = child->GetFrame(pn, env);
            PVideoFrame rn = child->GetFrame(nx, env);
            const uint8_t* rpy = rp->GetReadPtr(PLANAR_Y);
            const uint8_t* rny = rn->GetReadPtr(PLANAR_Y);
            const int rpp = rp->GetPitch(PLANAR_Y);
            const int rnp = rn->GetPitch(PLANAR_Y);
            long long sad_p = 0, sad_n = 0;
            for (int y = 0; y < h; ++y) {
                const uint8_t* c = sy  + (size_t)y * sp;
                const uint8_t* p = rpy + (size_t)y * rpp;
                const uint8_t* nn = rny + (size_t)y * rnp;
                for (int x = 0; x < w; ++x) {
                    int dp = (int)c[x] - (int)p[x];  if (dp<0) dp=-dp;
                    int dn = (int)c[x] - (int)nn[x]; if (dn<0) dn=-dn;
                    sad_p += dp; sad_n += dn;
                }
            }
            const long long npix = (long long)w * h;
            int mean_p = (int)(sad_p / npix);
            int mean_n = (int)(sad_n / npix);
            int worst = mean_p > mean_n ? mean_p : mean_n;
            if (worst > fade_thr_)
                return make_empty_mask(env);   // fade/переход → не чистить
        }

        // сырая маска: выпадение относительно двух MC-соседей.
        // Зерно (независимый шум) давится; грязь (нет в обоих соседях) → 1.
        std::vector<uint8_t> mask((size_t)w * h, 0);
        compute_dropout(sy, sp, fy, fp, by, bp,
                        w, h, t_temporal_, mask.data());

        // фильтр по габаритам: убрать огонь/движение (толстое по обеим осям),
        // оставить точки и царапины. По сырой маске.
        filter_components_by_bbox(mask.data(), w, h, spot_max_, scratch_w_);

        // ─── блочный детектор движения ───
        // Кадр разбивается на сектора sector_×sector_. В каждом считается
        // SAD/пиксель между cur(N) и СЫРЫМ соседом (N-1 и N+1, берётся макс).
        // Сектор с движением (SAD > motion_thr) → вся маска в нём обнуляется:
        // движущийся контент (пламя, проезд) НЕ чистится совсем. Статичные
        // сектора чистятся. SAD по сырым кадрам (не MC) — иначе компенсация
        // спрячет движение.
        int sx = 0, sy_n = 0;
        std::vector<uint8_t> moving;          // 1 = сектор движется (после grow)
        std::vector<int> sad_map;             // SAD/пиксель по сектору (для show)
        if (sector_ > 0) {
            const int last = vi.num_frames - 1;
            int pn = n - 1; if (pn < 0)   pn = 0;
            int nx = n + 1; if (nx > last) nx = last;
            PVideoFrame pf = child->GetFrame(pn, env);
            PVideoFrame nf = child->GetFrame(nx, env);
            const uint8_t* py = pf->GetReadPtr(PLANAR_Y);
            const uint8_t* ny = nf->GetReadPtr(PLANAR_Y);
            const int pp = pf->GetPitch(PLANAR_Y);
            const int np = nf->GetPitch(PLANAR_Y);

            sx   = (w + sector_ - 1) / sector_;
            sy_n = (h + sector_ - 1) / sector_;
            sad_map.assign((size_t)sx * sy_n, 0);
            std::vector<uint8_t> raw_moving((size_t)sx * sy_n, 0);

            // 1) детекция: SAD по сектору → raw_moving
            for (int sj = 0; sj < sy_n; ++sj) {
                int y0 = sj * sector_;
                int y1 = y0 + sector_; if (y1 > h) y1 = h;
                for (int si = 0; si < sx; ++si) {
                    int x0 = si * sector_;
                    int x1 = x0 + sector_; if (x1 > w) x1 = w;
                    long sad_p = 0, sad_n = 0;
                    int cntpx = (x1 - x0) * (y1 - y0);
                    if (cntpx <= 0) continue;
                    for (int y = y0; y < y1; ++y) {
                        const uint8_t* sc = sy + (size_t)y * sp;
                        const uint8_t* sp_ = py + (size_t)y * pp;
                        const uint8_t* sn_ = ny + (size_t)y * np;
                        for (int x = x0; x < x1; ++x) {
                            int dp = (int)sc[x] - (int)sp_[x]; if (dp<0) dp=-dp;
                            int dn = (int)sc[x] - (int)sn_[x]; if (dn<0) dn=-dn;
                            sad_p += dp; sad_n += dn;
                        }
                    }
                    long sad = sad_p > sad_n ? sad_p : sad_n;
                    int sad_pp = (int)(sad / cntpx);
                    sad_map[(size_t)sj * sx + si] = sad_pp;
                    if (sad_pp > motion_thr_)
                        raw_moving[(size_t)sj * sx + si] = 1;
                }
            }

            // 2) дилатация карты движения на motion_grow секторов: движущаяся
            //    зона разрастается, накрывая кромку (где SAD не дотянул).
            //    Чебышёвское расширение (квадрат grow×grow вокруг сектора).
            moving.assign((size_t)sx * sy_n, 0);
            int grow = motion_grow_;
            if (grow < 0) grow = 0;
            for (int sj = 0; sj < sy_n; ++sj) {
                for (int si = 0; si < sx; ++si) {
                    if (!raw_moving[(size_t)sj * sx + si]) continue;
                    int j0 = sj - grow, j1 = sj + grow;
                    int i0 = si - grow, i1 = si + grow;
                    if (j0 < 0) j0 = 0; if (j1 >= sy_n) j1 = sy_n - 1;
                    if (i0 < 0) i0 = 0; if (i1 >= sx)   i1 = sx - 1;
                    for (int jj = j0; jj <= j1; ++jj)
                        for (int ii = i0; ii <= i1; ++ii)
                            moving[(size_t)jj * sx + ii] = 1;
                }
            }

            // 3) применение: обнулить маску во всех движущихся секторах
            //    (включая разросшиеся) — эти зоны НЕ чистятся совсем.
            for (int sj = 0; sj < sy_n; ++sj) {
                int y0 = sj * sector_;
                int y1 = y0 + sector_; if (y1 > h) y1 = h;
                for (int si = 0; si < sx; ++si) {
                    if (!moving[(size_t)sj * sx + si]) continue;
                    int x0 = si * sector_;
                    int x1 = x0 + sector_; if (x1 > w) x1 = w;
                    for (int y = y0; y < y1; ++y) {
                        uint8_t* m = mask.data() + (size_t)y * w;
                        for (int x = x0; x < x1; ++x) m[x] = 0;
                    }
                }
            }
        }

        // ─── диагностика: карта движения на фоне исходника ───
        // Движущиеся (исключённые) сектора — ЯРКИЕ, статичные — затемнённый
        // исходник. Тонкая сетка границ секторов. Возврат сразу, минуя маску.
        if (show_motion_ && sector_ > 0) {
            PVideoFrame dst = env->NewVideoFrame(vi);
            uint8_t* dY = dst->GetWritePtr(PLANAR_Y);
            const int dYp = dst->GetPitch(PLANAR_Y);
            for (int y = 0; y < h; ++y) {
                const uint8_t* sc = sy + (size_t)y * sp;
                uint8_t* o = dY + (size_t)y * dYp;
                int sj = y / sector_;
                bool grid_y = (y % sector_) == 0;
                for (int x = 0; x < w; ++x) {
                    int si = x / sector_;
                    bool mv = moving[(size_t)sj * sx + si] != 0;
                    int base = sc[x];
                    int v;
                    if (mv) v = 180 + (base >> 2);     // движущийся: ярко
                    else    v = base >> 2;             // статичный: затемнён
                    bool grid = grid_y || ((x % sector_) == 0);
                    if (grid) v = 255;                 // сетка
                    o[x] = (uint8_t)(v > 255 ? 255 : v);
                }
            }
            // хрома: движущиеся сектора подкрасить (U<128 → зелёно-голубой),
            // статичные нейтрально. Грубо, по сектору.
            const int cw = vi.width  >> 1;
            const int ch = vi.height >> 1;
            uint8_t* dU = dst->GetWritePtr(PLANAR_U);
            uint8_t* dV = dst->GetWritePtr(PLANAR_V);
            const int dUp = dst->GetPitch(PLANAR_U);
            const int dVp = dst->GetPitch(PLANAR_V);
            for (int y = 0; y < ch; ++y) {
                int sj = (y * 2) / sector_;
                uint8_t* pu = dU + (size_t)y * dUp;
                uint8_t* pv = dV + (size_t)y * dVp;
                for (int x = 0; x < cw; ++x) {
                    int si = (x * 2) / sector_;
                    bool mv = moving[(size_t)sj * sx + si] != 0;
                    pu[x] = mv ? 100 : 128;   // лёгкий цвет на движении
                    pv[x] = mv ? 150 : 128;
                }
            }
            return dst;
        }

        // выход 0/1 → 0/255 в Y
        PVideoFrame dst = env->NewVideoFrame(vi);
        uint8_t* dy = dst->GetWritePtr(PLANAR_Y);
        const int dpitch = dst->GetPitch(PLANAR_Y);
        for (int y = 0; y < h; ++y) {
            const uint8_t* m = mask.data() + (size_t)y * w;
            uint8_t* o = dy + (size_t)y * dpitch;
            for (int x = 0; x < w; ++x)
                o[x] = m[x] ? 255 : 0;
        }

        // U/V = 128 (нейтраль — маска монохромна)
        const int cw = vi.width  >> 1;
        const int ch = vi.height >> 1;
        for (int plane_i = 0; plane_i < 2; ++plane_i) {
            int planeId = (plane_i == 0) ? PLANAR_U : PLANAR_V;
            uint8_t* p = dst->GetWritePtr(planeId);
            int pp = dst->GetPitch(planeId);
            for (int y = 0; y < ch; ++y)
                memset(p + (size_t)y * pp, 128, cw);
        }
        return dst;
    }

    int __stdcall SetCacheHints(int cachehints, int frame_range) override {
        return cachehints == CACHE_GET_MTMODE ? MT_NICE_FILTER : 0;
    }
};

// ─────────────────────────────────────────────────────────────────────────
static AVSValue __cdecl Create_KillerSpotsMask(
    AVSValue args, void* user_data, IScriptEnvironment* env)
{
    PClip clip = args[0].AsClip();
    PClip fwd  = args[1].AsClip();
    PClip bwd  = args[2].AsClip();
    int t_temporal = args[3].AsInt(40);  // выше пика зерна (≈4-5σ)
    int spot_max   = args[4].AsInt(0);   // 0 = фильтр размера выключен
    int scratch_w  = args[5].AsInt(0);
    int sector     = args[6].AsInt(32);  // 0 = детектор движения выключен
    int motion_thr = args[7].AsInt(15);  // SAD/пиксель: выше → сектор движется
    int motion_grow = args[8].AsInt(1);  // расширить зону движения на N секторов
    int fade_thr   = args[9].AsInt(12);  // средний сдвиг кадра выше → fade/cut → не чистить
    const char* scenes_file = args[10].Defined() ? args[10].AsString() : "";
    int frame_offset = args[11].AsInt(0);  // n_scuts = n - frame_offset (AVS2/QTGMC)
    bool show_motion = args[12].AsBool(false);  // диагностика карты движения
    return new KillerSpotsMask(clip, fwd, bwd, t_temporal,
                               spot_max, scratch_w, sector, motion_thr,
                               motion_grow, fade_thr, scenes_file, frame_offset,
                               show_motion, env);
}

const AVS_Linkage* AVS_linkage = nullptr;

extern "C" __declspec(dllexport)
const char* __stdcall AvisynthPluginInit3(
    IScriptEnvironment* env, const AVS_Linkage* const vectors)
{
    AVS_linkage = vectors;
    // KillerSpotsMask(clip, fwd, bwd, t_temporal, spot_max, scratch_w,
    //   sector, motion_thr, motion_grow, fade_thr, scenes_file, frame_offset,
    //   show_motion)
    // fwd/bwd — MC-компенсированные соседи (fc1, bc1) из avsi.
    // scenes_file — границы сцен (scuts.txt), на границах замена off.
    env->AddFunction("KillerSpotsMask",
        "ccc[t_temporal]i[spot_max]i[scratch_w]i[sector]i[motion_thr]i"
        "[motion_grow]i[fade_thr]i[scenes_file]s[frame_offset]i[show_motion]b",
        Create_KillerSpotsMask, nullptr);
    return "KillerSpotsMask: dropout + motion + fade + scene-cut gating";
}
