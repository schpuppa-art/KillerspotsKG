#!/usr/bin/env python3
"""
killerspots_tuner.py — интерактивная подгонка параметров KillerSpots
(keepgrain-ветка, v8 argmin temporal patcher).

Модель работы
-------------
Монтажный стол уже приготовил индекс источника в папке проекта: либо
DGIndexNV `.dgi`, либо L-SMASH `.lwi` (рядом с исходным видео). Тюнер
берёт этот индекс по DnD (или из argv), строит source-строку и кормит
её во временный AVS, который вызывает KillerSpots ТРИЖДЫ с разными
флагами визуализации и стекает результат горизонтально:

    src = <source>
    a = src.KillerSpots(..., show_clean=true)   # clean (argmin-источник)
    b = src.KillerSpots(..., show_mask=true)     # detection mask (Y 255/0)
    c = src.KillerSpots(...)                      # merged (итог)
    StackHorizontal(a, b, c)

MVTools-поддерево (MSuper/MAnalyse×4/MCompensate×4) идентично во всех
трёх ветках, поэтому AviSynth+ считает его ОДИН раз и переиспользует —
тройной вызов почти бесплатен относительно одиночного. Три панели
режутся из одного широкого кадра в Python.

`KillerSpots` лежит в plugins64+ (autoload) — Import .avsi не нужен.

Все 7 тюнящихся параметров keepgrain-ветки (t_temporal, t_spatial,
t_temporal_c, t_spatial_c, dilate, bbox_x, bbox_y) — пост-MV: смена
ползунка не трогает MV-граф. Дисковый кэш источника (dgi/lwi) мгновенен,
MV на одном кадре терпим, поэтому пересборка по ползунку = новый Import
в ТОМ ЖЕ env + один GetFrame, с дебаунсом.

Зависимости:
    pip install Pillow numpy
    pip install windnd          (опц. — Windows drag-and-drop)
    AviSynth+ (avisynth.dll), MVTools/RGTools/RemoveDirt/MaskTools2,
    KillerSpots в plugins64+, DGDecodeNV (для .dgi) / LSMASHSource (.lwi)
"""

import os
import sys
import ctypes as _ct
import faulthandler
import queue as _queue
from fractions import Fraction
from collections import OrderedDict

# При access violation в нативной DLL (DGSource/MVTools/avisynth) Python
# иначе умирает молча. faulthandler печатает нативный стек в stderr —
# запусти из консоли (python killerspots_tuner.py), чтобы его увидеть.
faulthandler.enable()

import tkinter as tk
from tkinter import ttk, filedialog, messagebox, scrolledtext

try:
    from PIL import Image, ImageTk
except ImportError:
    sys.exit("Pillow required:  pip install Pillow")

try:
    import numpy as np
except ImportError:
    sys.exit("numpy required:  pip install numpy")

HAS_WINDND = False
try:
    import windnd
    HAS_WINDND = True
except ImportError:
    pass


# ───────────────────────────────────────────────────────────────────────────
#  ru-Windows: путь из windnd — bytes в системной кодировке; cp1251 с
#  fallback-цепочкой (см. python-tkinter-cyrillic.md).
# ───────────────────────────────────────────────────────────────────────────
def decode_path(raw):
    if not isinstance(raw, bytes):
        return raw
    for enc in ("cp1251", "utf-8", "mbcs"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("cp1251", errors="replace")


# VK keycodes физических клавиш — одинаковы на любой раскладке.
_CLIP_KEYCODES = {67: 'copy', 86: 'paste', 88: 'cut', 65: 'select_all'}


def bind_clipboard_keycode(widget):
    """Ctrl+C/V/X/A по VK keycode — работает на русской раскладке."""
    def on_key(event):
        if not (event.state & 0x0004):
            return None
        action = _CLIP_KEYCODES.get(event.keycode)
        if action is None:
            return None
        try:
            if action == 'copy':
                widget.event_generate('<<Copy>>')
            elif action == 'paste':
                widget.event_generate('<<Paste>>')
            elif action == 'cut':
                widget.event_generate('<<Cut>>')
            elif action == 'select_all':
                if isinstance(widget, (tk.Text, scrolledtext.ScrolledText)):
                    widget.tag_add('sel', '1.0', 'end-1c')
                else:
                    widget.select_range(0, 'end')
                    widget.icursor('end')
            else:
                return None
        except tk.TclError:
            return None
        return 'break'
    widget.bind('<KeyPress>', on_key, add='+')


# Видео-расширения, рядом с которыми ищем .lwi-источник.
_VIDEO_EXTS = ('.mkv', '.avi', '.mp4', '.mpg', '.mpeg', '.vob', '.ts',
               '.m2ts', '.mov', '.wmv', '.m2v', '.m4v', '.flv')


# DGDecodeNV не в autoload — его DLL грузится явным LoadPlugin в wrapper'е.
# Кандидаты типичных путей; первый существующий — дефолт поля в UI.
def find_dgdecodenv():
    env = os.environ.get('DGDECODENV')
    if env and os.path.isfile(env):
        return env
    cands = [
        r"C:\dgdecnv_251\DGDecodeNV.dll",
        r"C:\dgdecnv\DGDecodeNV.dll",
        r"C:\Program Files\dgdecnv\DGDecodeNV.dll",
        r"C:\DGDecNV\DGDecodeNV.dll",
    ]
    for c in cands:
        if os.path.isfile(c):
            return c
    return r"C:\dgdecnv_251\DGDecodeNV.dll"   # дефолт-подсказка


# ═══════════════════════════════════════════════════════════════════════════
#  AviSynth+ C API — random access. Env переиспользуется между пересборками
#  (MV-кэш на текущем кадре переживает смену параметра); clip/скрипт
#  пересоздаются повторным avs_invoke("Import").
# ═══════════════════════════════════════════════════════════════════════════

_AVS_PLANAR_Y = 1 << 0
_AVS_PLANAR_U = 1 << 1
_AVS_PLANAR_V = 1 << 2


class _AVSValueUnion(_ct.Union):
    _fields_ = [
        ("clip",        _ct.c_void_p),
        ("boolean",     _ct.c_byte),
        ("integer",     _ct.c_int),
        ("floating_pt", _ct.c_float),
        ("string",      _ct.c_char_p),
        ("array_p",     _ct.c_void_p),
    ]


class AVSValue(_ct.Structure):
    _fields_ = [
        ("type",       _ct.c_short),
        ("array_size", _ct.c_short),
        ("d",          _AVSValueUnion),
    ]


class AVSVideoInfo(_ct.Structure):
    _fields_ = [
        ("width",                    _ct.c_int),
        ("height",                   _ct.c_int),
        ("fps_numerator",            _ct.c_uint),
        ("fps_denominator",          _ct.c_uint),
        ("num_frames",               _ct.c_int),
        ("pixel_type",               _ct.c_int),
        ("audio_samples_per_second", _ct.c_int),
        ("sample_type",              _ct.c_int),
        ("num_audio_samples",        _ct.c_int64),
        ("nchannels",                _ct.c_int),
        ("image_type",               _ct.c_int),
    ]


class AvsEngine:
    """Один долгоживущий AviSynth-environment. load(script_text) делает
    Import временного .avs и забирает clip; повторный load в том же env
    пересобирает граф (для смены параметров KillerSpots)."""

    _dll = None

    @classmethod
    def _load_dll(cls):
        if cls._dll is not None:
            return cls._dll
        last = None
        for path in (
            "avisynth",
            r"C:\Windows\System32\avisynth.dll",
            r"C:\Program Files\AviSynth+\avisynth.dll",
            r"C:\Program Files (x86)\AviSynth+\avisynth.dll",
        ):
            try:
                cls._dll = _ct.WinDLL(path)
                break
            except OSError as e:
                last = e
        if cls._dll is None:
            raise RuntimeError(
                f"avisynth.dll не найден ({last}). "
                f"Установи AviSynth+ или положи avisynth.dll в System32.")
        cls._sig(cls._dll)
        return cls._dll

    @staticmethod
    def _sig(d):
        d.avs_create_script_environment.argtypes = [_ct.c_int]
        d.avs_create_script_environment.restype = _ct.c_void_p
        d.avs_delete_script_environment.argtypes = [_ct.c_void_p]
        d.avs_delete_script_environment.restype = None
        d.avs_invoke.argtypes = [_ct.c_void_p, _ct.c_char_p, AVSValue,
                                 _ct.POINTER(_ct.c_char_p)]
        d.avs_invoke.restype = AVSValue
        d.avs_take_clip.argtypes = [AVSValue, _ct.c_void_p]
        d.avs_take_clip.restype = _ct.c_void_p
        d.avs_release_clip.argtypes = [_ct.c_void_p]
        d.avs_release_clip.restype = None
        d.avs_release_value.argtypes = [AVSValue]
        d.avs_release_value.restype = None
        d.avs_get_video_info.argtypes = [_ct.c_void_p]
        d.avs_get_video_info.restype = _ct.POINTER(AVSVideoInfo)
        d.avs_get_frame.argtypes = [_ct.c_void_p, _ct.c_int]
        d.avs_get_frame.restype = _ct.c_void_p
        d.avs_release_video_frame.argtypes = [_ct.c_void_p]
        d.avs_release_video_frame.restype = None
        d.avs_get_read_ptr_p.argtypes = [_ct.c_void_p, _ct.c_int]
        d.avs_get_read_ptr_p.restype = _ct.c_void_p
        d.avs_get_pitch_p.argtypes = [_ct.c_void_p, _ct.c_int]
        d.avs_get_pitch_p.restype = _ct.c_int
        d.avs_get_row_size_p.argtypes = [_ct.c_void_p, _ct.c_int]
        d.avs_get_row_size_p.restype = _ct.c_int
        d.avs_get_height_p.argtypes = [_ct.c_void_p, _ct.c_int]
        d.avs_get_height_p.restype = _ct.c_int

    def __init__(self, work_dir):
        self.dll = self._load_dll()
        self.env = self.dll.avs_create_script_environment(6)
        if not self.env:
            raise RuntimeError("avs_create_script_environment failed")
        self.clip = None
        self.w = self.h = 0
        self.num_frames = 0
        self.fps = 0.0
        self._wrapper = os.path.join(work_dir, "_ks_tuner_wrapper.avs")
        self._wrapper_bytes = None
        self._keep_wrapper = False   # при ошибке Import оставить для разбора

    def load(self, script_text):
        """Записать script_text во временный .avs и (пере)собрать clip.
        Прежний clip освобождается; env остаётся — кэш source переживает."""
        if self.clip:
            try:
                self.dll.avs_release_clip(self.clip)
            except Exception:
                pass
            self.clip = None

        # AVS на ru-Windows читается в cp1251; без BOM, \n.
        with open(self._wrapper, "w", encoding="cp1251",
                  errors="replace") as f:
            f.write(script_text)

        arg = AVSValue()
        arg.type = ord('s')
        arg.array_size = 1
        self._wrapper_bytes = self._wrapper.encode("cp1251")
        arg.d.string = self._wrapper_bytes

        result = self.dll.avs_invoke(self.env, b"Import", arg, None)
        try:
            if result.type != ord('c'):
                # Тип возврата avs_invoke: 'c' clip, 'e' error (текст в
                # d.string!), 's' строка, 'v' void, скаляры. Текст ошибки
                # AviSynth+ кладёт в union-строку при типе 'e' — читаем её
                # и для 'e', и для 's', иначе теряем реальную причину.
                tchar = chr(result.type) if 32 <= result.type < 127 else '?'
                err = (f"Import вернул не клип (тип '{tchar}', "
                       f"код {result.type}).")
                if result.type in (ord('e'), ord('s')) and result.d.string:
                    try:
                        msg = result.d.string.decode("cp1251", "replace")
                        if msg.strip():
                            err = msg
                    except Exception:
                        pass
                err += (f"\n\nВременный скрипт оставлен для проверки:\n"
                        f"{self._wrapper}")
                self._keep_wrapper = True
                raise RuntimeError(err)
            self.clip = self.dll.avs_take_clip(result, self.env)
        finally:
            self.dll.avs_release_value(result)

        if not self.clip:
            raise RuntimeError("avs_take_clip returned NULL")

        vip = self.dll.avs_get_video_info(self.clip)
        if not vip:
            raise RuntimeError("avs_get_video_info returned NULL")
        vi = vip.contents
        self.w = vi.width
        self.h = vi.height
        self.num_frames = vi.num_frames
        self.fps = (vi.fps_numerator / vi.fps_denominator
                    if vi.fps_denominator else 0.0)

    def get_rgb(self, n):
        """Кадр N всего (широкого) клипа → RGB ndarray (h, w, 3) uint8.
        Вход YV12, матрица BT.601 integer (как в scenes_review).

        Размеры берём из САМОГО frame (row_size/height), не из VI: после
        StackHorizontal+ConvertToYV12 реальные размеры плоскостей —
        единственный надёжный источник. Любой NULL-указатель или нулевая
        высота → возвращаем None вместо чтения чужой памяти (access
        violation в нативном string_at иначе кладёт весь процесс)."""
        n = max(0, min(n, self.num_frames - 1))
        frame = self.dll.avs_get_frame(self.clip, n)
        if not frame:
            return None
        try:
            yptr = self.dll.avs_get_read_ptr_p(frame, _AVS_PLANAR_Y)
            uptr = self.dll.avs_get_read_ptr_p(frame, _AVS_PLANAR_U)
            vptr = self.dll.avs_get_read_ptr_p(frame, _AVS_PLANAR_V)
            if not yptr or not uptr or not vptr:
                return None       # не YV12 — нет одной из плоскостей
            yp = self.dll.avs_get_pitch_p(frame, _AVS_PLANAR_Y)
            up = self.dll.avs_get_pitch_p(frame, _AVS_PLANAR_U)
            vp = self.dll.avs_get_pitch_p(frame, _AVS_PLANAR_V)
            yh = self.dll.avs_get_height_p(frame, _AVS_PLANAR_Y)
            uh = self.dll.avs_get_height_p(frame, _AVS_PLANAR_U)
            # реальная ширина строки (без padding) — из самого кадра
            yw = self.dll.avs_get_row_size_p(frame, _AVS_PLANAR_Y)
            uw = self.dll.avs_get_row_size_p(frame, _AVS_PLANAR_U)
            vw = self.dll.avs_get_row_size_p(frame, _AVS_PLANAR_V)
            if (yp <= 0 or up <= 0 or vp <= 0 or yh <= 0 or uh <= 0
                    or yw <= 0 or uw <= 0 or vw <= 0
                    or yw > yp or uw > up or vw > vp):
                return None       # размеры не сходятся — не читаем

            ybuf = _ct.string_at(yptr, yp * yh)
            ubuf = _ct.string_at(uptr, up * uh)
            vbuf = _ct.string_at(vptr, vp * uh)

            Y = np.frombuffer(ybuf, np.uint8).reshape(yh, yp)[:, :yw]
            U = np.frombuffer(ubuf, np.uint8).reshape(uh, up)[:, :uw]
            V = np.frombuffer(vbuf, np.uint8).reshape(uh, vp)[:, :vw]

            Uf = U.repeat(2, 0).repeat(2, 1)
            Vf = V.repeat(2, 0).repeat(2, 1)
            # подгон по размеру Y (на случай нечётной геометрии после Stack)
            h, w = Y.shape
            Uf = Uf[:h, :w]
            Vf = Vf[:h, :w]
            Yi = Y.astype(np.int32)
            Ui = Uf.astype(np.int32) - 128
            Vi = Vf.astype(np.int32) - 128
            R = np.clip(Yi + ((359 * Vi) >> 8), 0, 255).astype(np.uint8)
            G = np.clip(Yi - ((88 * Ui + 183 * Vi) >> 8), 0, 255).astype(np.uint8)
            B = np.clip(Yi + ((454 * Ui) >> 8), 0, 255).astype(np.uint8)
            return np.dstack([R, G, B])
        finally:
            self.dll.avs_release_video_frame(frame)

    def close(self):
        if getattr(self, 'clip', None):
            try:
                self.dll.avs_release_clip(self.clip)
            except Exception:
                pass
            self.clip = None
        if getattr(self, 'env', None):
            try:
                self.dll.avs_delete_script_environment(self.env)
            except Exception:
                pass
            self.env = None
        if not getattr(self, '_keep_wrapper', False):
            try:
                os.remove(self._wrapper)
            except OSError:
                pass


# ═══════════════════════════════════════════════════════════════════════════
#  Source-строка из индекса монтажного стола
# ═══════════════════════════════════════════════════════════════════════════

def build_source_line(index_path):
    """Из дропнутого .dgi/.lwi (или видео рядом с .lwi) → строка AVS-источника.
    Возвращает (source_line, kind, used_path) или бросает RuntimeError."""
    p = os.path.abspath(index_path)
    if not os.path.exists(p):
        raise RuntimeError(f"Не найден: {p}")
    ext = os.path.splitext(p)[1].lower()
    fwd = p.replace("\\", "/")

    if ext == ".dgi":
        return (f'DGSource("{fwd}")', "dgi", p)

    if ext == ".lwi":
        # .lwi — кэш L-SMASH; нужен исходный файл рядом. Имя кэша:
        # "<video.ext>.lwi". Снимаем .lwi, проверяем остаток.
        base = p[:-4]  # отрезаем ".lwi"
        if os.path.isfile(base):
            vid = base.replace("\\", "/")
            return (f'LWLibavVideoSource("{vid}", cachefile="{fwd}")',
                    "lwi", p)
        # иначе ищем по расширениям рядом с тем же стволом
        stem = os.path.splitext(base)[0]
        for ve in _VIDEO_EXTS:
            cand = stem + ve
            if os.path.isfile(cand):
                vid = cand.replace("\\", "/")
                return (f'LWLibavVideoSource("{vid}", cachefile="{fwd}")',
                        "lwi", p)
        raise RuntimeError(
            f".lwi есть, но исходное видео рядом не найдено:\n{base}")

    # дропнули само видео — ищем рядом .lwi или подпапку dgi/
    if ext in _VIDEO_EXTS:
        lwi = p + ".lwi"
        if os.path.isfile(lwi):
            vid = fwd
            return (f'LWLibavVideoSource("{vid}", cachefile="{lwi.replace(chr(92),"/")}")',
                    "lwi", lwi)
        # монтажный стол кладёт dgi в подпапку dgi/. Имя — по стволу
        # видео без расширения (A1_t00.mkv → dgi/A1_t00.dgi). На случай
        # иной схемы проверяем и <video>.dgi с полным именем.
        vdir = os.path.dirname(p)
        vname = os.path.basename(p)
        vstem = os.path.splitext(vname)[0]
        cands = [
            os.path.join(vdir, "dgi", vstem + ".dgi"),
            os.path.join(vdir, "dgi", vname + ".dgi"),
        ]
        for dgi in cands:
            if os.path.isfile(dgi):
                return (f'DGSource("{dgi.replace(chr(92),"/")}")', "dgi", dgi)
        searched = "\n  ".join([lwi] + cands)
        raise RuntimeError(
            "Дропнуто видео, но индекса рядом нет.\n"
            f"Искал:\n  {searched}\n"
            "Монтажный стол должен сделать .lwi или dgi/<stem>.dgi.")

    raise RuntimeError(
        f"Неизвестный источник: {ext}\n"
        "Ожидается .dgi (DGIndexNV) или .lwi (L-SMASH).")


# ═══════════════════════════════════════════════════════════════════════════
#  Параметры KillerSpotsKG — описание для ползунков и кодогенерации
# ═══════════════════════════════════════════════════════════════════════════
#  (имя, подпись, min, max, дефолт)
#  radius — темпоральное окно "чисто до/после" (ось преемственности:
#  грязь мечется → проходит, пламя/звёзды стабильны → отсекаются).
PARAMS = [
    ("t_temporal", "t_temporal (порог выпадения; выше зерна)", 0, 128, 40),
    ("sector",     "sector     (размер сектора движения px)",  0, 128, 32),
    ("motion_thr", "motion_thr (SAD движения; сектор>выкл)",   0,  60, 15),
    ("motion_grow","motion_grow (расширить зону движ. ±сект)", 0,   5,  1),
    ("fade_thr",   "fade_thr   (сдвиг кадра>fade/cut; 0=выкл)", 0,  60, 12),
    ("spot_max",   "spot_max   (точка ≤ px; 0=выкл)",          0,  30,  0),
    ("scratch_w",  "scratch_w  (толщина царапины ≤; 0=выкл)",  0,  10,  0),
    ("dilate",     "dilate     (mt_inflate шагов)",            0,   5,  1),
    ("bbox_x",     "bbox_x     (расширение маски ↔)",          0,  50,  0),
    ("bbox_y",     "bbox_y     (расширение маски ↕)",          0,  50,  0),
]
# Фиксированных параметров нет — все тюнятся ползунками.
FIXED = OrderedDict([])


def ks_call(params, *, show_clean=False, show_mask=False,
            show_motion=False, scenes_file="", frame_offset=0, fixed=True):
    """Строка вызова KillerSpotsKG с заданными значениями параметров."""
    args = []
    if fixed:
        for k, v in FIXED.items():
            args.append(f"{k}={v}")
    for name, *_ in PARAMS:
        args.append(f"{name}={params[name]}")
    if scenes_file:
        # AVS-строка: одинарные обратные слэши, обрамляем кавычками
        sf = scenes_file.replace(chr(92), "/")
        args.append(f'scenes_file="{sf}"')
        if frame_offset:
            args.append(f"frame_offset={frame_offset}")
    if show_clean:
        args.append("show_clean=true")
    if show_mask:
        args.append("show_mask=true")
    if show_motion:
        args.append("show_motion=true")
    return "KillerSpotsKG(" + ", ".join(args) + ")"


def build_preview_script(source_line, params, plugin_lines="",
                         show_motion=False, scenes_file="", frame_offset=0):
    """Тройной вызов KillerSpotsKG + StackHorizontal.
    KillerSpotsKG.avsi и KillerSpotsMask.dll в plugins64+ autoload —
    Import не нужен. MVTools/RGTools/MaskTools2 тоже в autoload.
    plugin_lines — явные LoadPlugin (DGDecodeNV вне autoload).
    show_motion — левая панель показывает карту движения вместо clean.
    scenes_file — границы сцен (scuts.txt) для отключения чистки на cut'ах."""
    kw = dict(scenes_file=scenes_file, frame_offset=frame_offset)
    if show_motion:
        # левая панель = карта движущихся секторов на фоне исходника
        a = "src." + ks_call(params, show_motion=True, **kw)
    else:
        a = "src"   # сырой исходник — честное сравнение с «Итог» справа
    # Маска из C++ уже отдаётся с U/V=128, но mt_inflate/bbox в avsi
    # раздувают хрому → GreyScale() как страховка держит панель серой.
    b = "src." + ks_call(params, show_mask=True, **kw) + ".GreyScale()"
    c = "src." + ks_call(params, **kw)
    prefix = (plugin_lines + "\n") if plugin_lines else ""
    return (
        f"{prefix}"
        f"{source_line}\n"
        f"ConvertToYV12()\n"
        f"src = last\n"
        f"a = {a}\n"
        f"b = {b}\n"
        f"c = {c}\n"
        f"stacked = StackHorizontal(a, b, c)\n"
        # маска/clean могут вернуть не-YV12 — приводим весь результат к YV12,
        # иначе get_rgb читает NULL U/V-плоскость → краш.
        f"stacked.ConvertToYV12()\n"
    )


def build_final_code(params, scenes_file="", frame_offset=0):
    """Код для вставки в production-AVS (одиночный merged-вызов)."""
    return ks_call(params, scenes_file=scenes_file, frame_offset=frame_offset)


# ═══════════════════════════════════════════════════════════════════════════
#  GUI
# ═══════════════════════════════════════════════════════════════════════════

class KillerSpotsTuner(tk.Tk):

    PANEL_LABELS = ("Исходник", "Маска", "Итог")
    DEBOUNCE_MS = 280

    def __init__(self):
        super().__init__()
        self.title("KillerSpotsKG tuner — temporal-continuity dirt mask")
        self.geometry("1320x860")
        self.minsize(900, 620)

        self.work_dir = os.path.abspath(".")
        self.engine = None
        self.source_line = ""
        self.source_kind = ""
        self.source_used = ""
        self.current_frame = 0
        self.num_frames = 0
        self.src_w = 0          # ширина ОДНОЙ панели (= ширина источника)
        self.src_h = 0
        self._rebuild_after = None
        self._photo_refs = [None, None, None]
        self._building = False

        self.params = {n: d for n, _l, _mn, _mx, d in PARAMS}
        self.var = {}        # IntVar для текстового значения справа от бегунка
        self.scale = {}      # ссылки на ttk.Scale — нужны для сброса
        self.dgdll_var = tk.StringVar(value=find_dgdecodenv())
        self.show_motion_var = tk.BooleanVar(value=False)
        self.scenes_var = tk.StringVar(value="")

        # Очередь для путей из DnD. windnd-callback исполняется в контексте
        # message pump с обнулённым Python thread state; прямой WinDLL-вызов
        # AviSynth оттуда (даже через after) роняет процесс на Py3.13.
        # Поэтому drop только КЛАДЁТ путь в очередь (thread-safe, не трогает
        # ни Tk, ни WinDLL), а consumer-поллер на Tk-таймере, заведённый
        # здесь (в чистом Tk-потоке), забирает его и запускает движок.
        self._drop_q = _queue.Queue()

        self._build_toolbar()
        self._build_panels()
        self._build_sliders()
        self._build_codebox()
        self._build_status()
        self._bind_keys()

        # поллер очереди — крутится в Tk-потоке, его стек не наследует
        # windnd-callback → thread state живой при вызове avs_invoke
        self._poll_after = self.after(100, self._poll_drop_queue)

        if HAS_WINDND:
            windnd.hook_dropfiles(self, func=self._on_drop)

        for a in sys.argv[1:]:
            if os.path.exists(a):
                self.after(200, lambda p=a: self._open_source(p))
                break

        self._refresh_code()

    # ── toolbar ────────────────────────────────────────────────────────────
    def _build_toolbar(self):
        bar = ttk.Frame(self, padding=(6, 4))
        bar.pack(side=tk.TOP, fill=tk.X)
        ttk.Button(bar, text="Открыть индекс…",
                   command=self._pick_source).pack(side=tk.LEFT)
        ttk.Separator(bar, orient=tk.VERTICAL).pack(
            side=tk.LEFT, fill=tk.Y, padx=8)
        ttk.Button(bar, text="◀ −25", width=6,
                   command=lambda: self._step(-25)).pack(side=tk.LEFT)
        ttk.Button(bar, text="◀ −1", width=6,
                   command=lambda: self._step(-1)).pack(side=tk.LEFT)
        self.frame_var = tk.StringVar(value="0")
        e = ttk.Entry(bar, textvariable=self.frame_var, width=8,
                      justify=tk.CENTER)
        e.pack(side=tk.LEFT, padx=4)
        e.bind("<Return>", self._on_frame_entry)
        bind_clipboard_keycode(e)
        ttk.Button(bar, text="+1 ▶", width=6,
                   command=lambda: self._step(1)).pack(side=tk.LEFT)
        ttk.Button(bar, text="+25 ▶", width=6,
                   command=lambda: self._step(25)).pack(side=tk.LEFT)
        ttk.Separator(bar, orient=tk.VERTICAL).pack(
            side=tk.LEFT, fill=tk.Y, padx=8)
        ttk.Button(bar, text="Сброс параметров",
                   command=self._reset_params).pack(side=tk.LEFT)
        ttk.Checkbutton(bar, text="карта движения (лев. панель)",
                        variable=self.show_motion_var,
                        command=self._toggle_motion).pack(side=tk.LEFT, padx=8)
        self.src_lbl = ttk.Label(bar, text="источник не загружен",
                                 foreground="#777")
        self.src_lbl.pack(side=tk.LEFT, padx=12)

        # Вторая строка: путь к DGDecodeNV.dll (вне autoload → нужен
        # явный LoadPlugin в preview-скрипте для dgi-источника).
        bar2 = ttk.Frame(self, padding=(6, 0))
        bar2.pack(side=tk.TOP, fill=tk.X)
        ttk.Label(bar2, text="DGDecodeNV.dll:").pack(side=tk.LEFT)
        ed = ttk.Entry(bar2, textvariable=self.dgdll_var)
        ed.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=6)
        bind_clipboard_keycode(ed)
        ttk.Button(bar2, text="…", width=3,
                   command=self._pick_dgdll).pack(side=tk.LEFT)

        # Третья строка: путь к scuts.txt (границы сцен). Пусто = не
        # использовать. Автозаполняется, если scuts.txt лежит рядом с источником.
        bar3 = ttk.Frame(self, padding=(6, 0))
        bar3.pack(side=tk.TOP, fill=tk.X)
        ttk.Label(bar3, text="scuts.avs.scenes.txt:").pack(side=tk.LEFT)
        es = ttk.Entry(bar3, textvariable=self.scenes_var)
        es.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=6)
        bind_clipboard_keycode(es)
        ttk.Button(bar3, text="…", width=3,
                   command=self._pick_scenes).pack(side=tk.LEFT)
        ttk.Button(bar3, text="✕", width=3,
                   command=self._clear_scenes).pack(side=tk.LEFT)

    def _pick_dgdll(self):
        path = filedialog.askopenfilename(
            title="DGDecodeNV.dll",
            filetypes=[("DLL", "*.dll"), ("Все файлы", "*.*")])
        if path:
            self.dgdll_var.set(path)
            if self.engine and self.source_kind == "dgi":
                self._rebuild_now()

    def _pick_scenes(self):
        path = filedialog.askopenfilename(
            title="scuts.avs.scenes.txt",
            initialfile="scuts.avs.scenes.txt",
            filetypes=[("Scenes", "*.scenes.txt"), ("Текст", "*.txt"),
                       ("Все файлы", "*.*")])
        if path:
            self.scenes_var.set(path)
            self._refresh_code()
            if self.engine:
                self._rebuild_now()

    def _clear_scenes(self):
        self.scenes_var.set("")
        self._refresh_code()
        if self.engine:
            self._rebuild_now()
    def _build_panels(self):
        outer = ttk.Frame(self)
        outer.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

        # Заголовки панелей
        head = ttk.Frame(outer)
        head.pack(side=tk.TOP, fill=tk.X)
        self._head_lbls = []
        for i, t in enumerate(self.PANEL_LABELS):
            lbl = ttk.Label(head, text=t, anchor=tk.CENTER,
                            font=("", 10, "bold"))
            lbl.grid(row=0, column=i, sticky="ew")
            head.columnconfigure(i, weight=1)
            self._head_lbls.append(lbl)

        # Canvas + 2 scrollbar для нативного разрешения
        cwrap = ttk.Frame(outer)
        cwrap.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        self.canvas = tk.Canvas(cwrap, background="#1e1e1e",
                                highlightthickness=0)
        hbar = ttk.Scrollbar(cwrap, orient=tk.HORIZONTAL,
                             command=self.canvas.xview)
        vbar = ttk.Scrollbar(cwrap, orient=tk.VERTICAL,
                             command=self.canvas.yview)
        self.canvas.configure(xscrollcommand=hbar.set,
                              yscrollcommand=vbar.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        vbar.grid(row=0, column=1, sticky="ns")
        hbar.grid(row=1, column=0, sticky="ew")
        cwrap.rowconfigure(0, weight=1)
        cwrap.columnconfigure(0, weight=1)

        # колесо мыши — вертикальный скролл, Shift+колесо — горизонтальный
        self.canvas.bind("<MouseWheel>",
                         lambda e: self.canvas.yview_scroll(
                             int(-e.delta / 120), "units"))
        self.canvas.bind("<Shift-MouseWheel>",
                         lambda e: self.canvas.xview_scroll(
                             int(-e.delta / 120), "units"))
        self._canvas_imgs = [None, None, None]

    # ── sliders ──────────────────────────────────────────────────────────────
    def _build_sliders(self):
        box = ttk.LabelFrame(self, text="Параметры (keepgrain)",
                             padding=(8, 4))
        box.pack(side=tk.TOP, fill=tk.X, padx=6, pady=(2, 0))
        for r, (name, label, mn, mx, dflt) in enumerate(PARAMS):
            ttk.Label(box, text=label, width=34, anchor=tk.W).grid(
                row=r, column=0, sticky="w", pady=1)
            v = tk.IntVar(value=self.params[name])
            self.var[name] = v
            s = ttk.Scale(box, from_=mn, to=mx, orient=tk.HORIZONTAL,
                          command=lambda val, nm=name: self._on_slide(nm, val))
            s.set(self.params[name])
            s.grid(row=r, column=1, sticky="ew", padx=8)
            self.scale[name] = s
            val_lbl = ttk.Label(box, textvariable=v, width=4,
                                anchor=tk.E)
            val_lbl.grid(row=r, column=2, sticky="e")
            box.columnconfigure(1, weight=1)

    # ── final-code box ────────────────────────────────────────────────────────
    def _build_codebox(self):
        box = ttk.LabelFrame(self, text="Код для AVS", padding=(8, 4))
        box.pack(side=tk.TOP, fill=tk.X, padx=6, pady=(4, 2))
        self.code = tk.Text(box, height=2, wrap=tk.NONE, undo=True,
                            font=("Consolas", 10))
        self.code.pack(side=tk.LEFT, fill=tk.X, expand=True)
        bind_clipboard_keycode(self.code)
        btns = ttk.Frame(box)
        btns.pack(side=tk.LEFT, fill=tk.Y, padx=(8, 0))
        ttk.Button(btns, text="Копировать",
                   command=self._copy_code).pack(side=tk.TOP, fill=tk.X)

    def _build_status(self):
        self.status = ttk.Label(self, text="готов", anchor=tk.W,
                                relief=tk.SUNKEN, padding=(6, 2))
        self.status.pack(side=tk.BOTTOM, fill=tk.X)

    # ── keybinds ──────────────────────────────────────────────────────────────
    def _bind_keys(self):
        self.bind("<Left>",  lambda e: self._step(-1))
        self.bind("<Right>", lambda e: self._step(1))
        self.bind("<Up>",    lambda e: self._step(25))
        self.bind("<Down>",  lambda e: self._step(-25))
        self.bind("<Shift-Left>",  lambda e: self._step(-10))
        self.bind("<Shift-Right>", lambda e: self._step(10))
        self.bind("<Control-Left>",  lambda e: self._step(-100))
        self.bind("<Control-Right>", lambda e: self._step(100))
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ── source open ───────────────────────────────────────────────────────────
    def _pick_source(self):
        path = filedialog.askopenfilename(
            title="Индекс источника (.dgi / .lwi)",
            filetypes=[("Индексы", "*.dgi *.lwi"),
                       ("DGIndexNV", "*.dgi"),
                       ("L-SMASH", "*.lwi"),
                       ("Все файлы", "*.*")])
        if path:
            self._open_source(path)

    def _on_drop(self, files):
        # Исполняется в контексте windnd message pump (битый thread state).
        # НИЧЕГО, кроме постановки в очередь: ни Tk, ни WinDLL, ни after.
        # Queue.put — единственное, что здесь безопасно.
        if not files:
            return
        try:
            self._drop_q.put_nowait(files[0])
        except Exception:
            pass

    def _poll_drop_queue(self):
        # Крутится в Tk-потоке (заведён из __init__). Здесь thread state
        # живой — можно трогать движок и виджеты.
        try:
            while True:
                raw = self._drop_q.get_nowait()
                path = decode_path(raw)
                self._open_source(path)
        except _queue.Empty:
            pass
        finally:
            self._poll_after = self.after(120, self._poll_drop_queue)

    def _open_source(self, path):
        try:
            src_line, kind, used = build_source_line(path)
        except RuntimeError as e:
            messagebox.showerror("Источник", str(e))
            return

        # Рабочая папка для временного wrapper. Для dgi это КРИТИЧНО:
        # DGIndexNV пишет в .dgi путь к видео относительно того места, где
        # ожидается .avs (по умолчанию — папка видео, на уровень выше
        # подпапки dgi/). Если положить wrapper в саму dgi/, относительный
        # путь не разрешится → "Could not open one of the input files".
        # Поэтому для dgi поднимаемся к родителю папки индекса.
        idx_dir = os.path.dirname(os.path.abspath(used)) or "."
        if kind == "dgi" and os.path.basename(idx_dir).lower() == "dgi":
            self.work_dir = os.path.dirname(idx_dir) or "."
        else:
            self.work_dir = idx_dir

        # пересоздаём engine (новый источник → новый env с нуля)
        if self.engine:
            self.engine.close()
            self.engine = None
        try:
            self.engine = AvsEngine(self.work_dir)
        except RuntimeError as e:
            messagebox.showerror("AviSynth", str(e))
            return

        self.source_line = src_line
        self.source_kind = kind
        self.source_used = used
        self.current_frame = 0
        # автопоиск scuts.avs.scenes.txt рядом с источником (если поле пустое)
        if not self.scenes_var.get().strip():
            cand = os.path.join(os.path.dirname(used), "scuts.avs.scenes.txt")
            if os.path.isfile(cand):
                self.scenes_var.set(cand)
        self.src_lbl.configure(
            text=f"{kind.upper()}: {os.path.basename(used)}",
            foreground="#080")
        self._status(f"источник: {src_line}")
        self._refresh_code()   # код-строка с найденным scenes_file
        self._rebuild_now()    # синхронно — первый прогон MV тяжёлый

    # ── slider / frame handlers ────────────────────────────────────────────────
    def _on_slide(self, name, val):
        iv = int(round(float(val)))
        if self.params.get(name) == iv:
            return
        self.params[name] = iv
        self.var[name].set(iv)
        self._refresh_code()
        self._schedule_rebuild()

    def _reset_params(self):
        for name, _l, _mn, _mx, dflt in PARAMS:
            self.params[name] = dflt
            self.var[name].set(dflt)
            self.scale[name].set(dflt)   # двигаем сам бегунок
        self._refresh_code()
        self._schedule_rebuild()

    def _toggle_motion(self):
        # переключение карты движения — пересобрать граф (меняется левая панель)
        # и обновить заголовок панели
        on = self.show_motion_var.get()
        if hasattr(self, '_head_lbls') and self._head_lbls:
            self._head_lbls[0].configure(
                text="Карта движения" if on else "Исходник")
        if self.engine:
            self._rebuild_now()

    def _step(self, d):
        if not self.engine:
            return
        self.current_frame = max(0, min(self.current_frame + d,
                                        self.num_frames - 1))
        self.frame_var.set(str(self.current_frame))
        self._render_current()

    def _on_frame_entry(self, _e):
        try:
            n = int(self.frame_var.get())
        except ValueError:
            return
        if not self.engine:
            return
        self.current_frame = max(0, min(n, self.num_frames - 1))
        self.frame_var.set(str(self.current_frame))
        self._render_current()

    # ── rebuild (graph) + render (frame) ───────────────────────────────────────
    def _schedule_rebuild(self):
        if self._rebuild_after is not None:
            self.after_cancel(self._rebuild_after)
        self._rebuild_after = self.after(self.DEBOUNCE_MS, self._rebuild_now)

    def _rebuild_now(self):
        self._rebuild_after = None
        if not self.engine or not self.source_line:
            return
        if self._building:
            # перепланируем — предыдущая сборка ещё идёт
            self._schedule_rebuild()
            return
        self._building = True
        self._status("сборка графа…")
        self.update_idletasks()
        # DGDecodeNV вне autoload — LoadPlugin только для dgi-источника
        plugin_lines = ""
        if self.source_kind == "dgi":
            dll = self.dgdll_var.get().strip()
            if not dll or not os.path.isfile(dll):
                self._building = False
                self._status("нет DGDecodeNV.dll")
                messagebox.showerror(
                    "DGDecodeNV",
                    "DGSource не в autoload — укажи путь к DGDecodeNV.dll "
                    "в поле под тулбаром.\n\n"
                    f"Сейчас: {dll or '(пусто)'}")
                return
            plugin_lines = f'LoadPlugin("{dll.replace(chr(92), "/")}")'

        script = build_preview_script(self.source_line, self.params,
                                      plugin_lines,
                                      show_motion=self.show_motion_var.get(),
                                      scenes_file=self.scenes_var.get().strip(),
                                      frame_offset=0)
        try:
            self.engine.load(script)
        except RuntimeError as e:
            self._building = False
            self._status("ошибка сборки")
            messagebox.showerror("AVS", _short_err(e))
            return
        # ширина одной панели = 1/3 общей (три StackHorizontal)
        self.num_frames = self.engine.num_frames
        self.src_w = self.engine.w // 3
        self.src_h = self.engine.h
        self.current_frame = max(0, min(self.current_frame,
                                        self.num_frames - 1))
        self.frame_var.set(str(self.current_frame))
        self._building = False
        self._render_current()

    def _render_current(self):
        if not self.engine or not self.engine.clip:
            return
        rgb = self.engine.get_rgb(self.current_frame)
        if rgb is None:
            self._status("кадр не получен")
            return
        w1 = self.src_w
        # три среза по ширине
        panels = [rgb[:, 0:w1], rgb[:, w1:2 * w1], rgb[:, 2 * w1:3 * w1]]

        gap = 6
        total_w = w1 * 3 + gap * 2
        total_h = self.src_h
        self.canvas.delete("all")
        self._canvas_imgs = []
        x = 0
        for i, arr in enumerate(panels):
            img = Image.fromarray(np.ascontiguousarray(arr))
            photo = ImageTk.PhotoImage(img)
            self._canvas_imgs.append(photo)   # держим ссылку
            self.canvas.create_image(x, 0, anchor=tk.NW, image=photo)
            x += w1 + gap
        self.canvas.configure(scrollregion=(0, 0, total_w, total_h))
        self._status(
            f"кадр {self.current_frame}/{self.num_frames - 1}  "
            f"панель {w1}×{total_h}  fps={self.engine.fps:.3f}")

    # ── final code ────────────────────────────────────────────────────────────
    def _refresh_code(self):
        code = build_final_code(self.params,
                                scenes_file=self.scenes_var.get().strip(),
                                frame_offset=0)
        self.code.delete("1.0", tk.END)
        self.code.insert("1.0", code)

    def _copy_code(self):
        code = self.code.get("1.0", "end-1c")
        self.clipboard_clear()
        self.clipboard_append(code)
        self._status("код скопирован в буфер")

    # ── misc ──────────────────────────────────────────────────────────────────
    def _status(self, msg):
        self.status.configure(text=msg)

    def _on_close(self):
        for attr in ('_rebuild_after', '_poll_after'):
            aid = getattr(self, attr, None)
            if aid is not None:
                try:
                    self.after_cancel(aid)
                except Exception:
                    pass
        if self.engine:
            self.engine.close()
        self.destroy()


def _short_err(e):
    s = str(e)
    return s if len(s) < 1200 else s[:1200] + "…"


if __name__ == "__main__":
    app = KillerSpotsTuner()
    app.mainloop()
