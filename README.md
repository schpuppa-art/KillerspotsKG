# KillerSpots

[#killerspots](#killerspots)

**A dropout-based point-dirt detector and repairer for AviSynth+, built for film restoration.**

KillerSpots marks single-frame film dirt — dropouts, dust, scratches — and replaces only the marked pixels with a clean temporal neighbour. By construction it leaves **grain, motion, fire, fades and scene cuts untouched**, so the cleaned picture keeps its original grain structure everywhere except on the dirt itself.

It was developed for restoring Soviet archival cinema (SD PAL 720×576) but works on any grainy film source.

## Contents

[#contents](#contents)

- [Installation](#installation)
- [Quick start](#quick-start)
- [How it works](#how-it-works)
- [Parameters](#parameters)
- [Usage examples](#usage-examples)
- [scuts.txt format](#scutstxt-format)
- [GUI tuner](#gui-tuner)
- [Build from source](#build-from-source)
- [Credits and license](#credits-and-license)

---

## Installation

[#installation](#installation)

1. Build `KillerSpotsMask.dll` (see [Build from source](#build-from-source)), or download it from Releases.
2. Put `KillerSpotsMask.dll` and `KillerSpotsKG.avsi` in your AviSynth+ plugins64 directory (usually `C:\Program Files (x86)\AviSynth+\plugins64`).

Requirements: AviSynth+ (64-bit), and the following plugins in autoload:

- [MVTools](http://avisynth.nl/index.php/MVTools) — motion compensation
- [RgTools](http://avisynth.nl/index.php/RgTools) — `RemoveGrain`, `Clense`
- [MaskTools2](http://avisynth.nl/index.php/MaskTools2) — `mt_merge`, `mt_inflate`, `mt_expand_multi`

## Quick start

[#quick-start](#quick-start)

```
LWLibavVideoSource("clip.mkv")
ConvertToYV12()
KillerSpotsKG(t_temporal=40)
```

With scene cuts from a `scuts.txt` (recommended — disables cleaning on splices):

```
LWLibavVideoSource("clip.mkv")
ConvertToYV12()
KillerSpotsKG(t_temporal=40, sector=32, motion_thr=15, motion_grow=1, \
    fade_thr=12, scenes_file="scuts.avs.scenes.txt")
```

Input must be **YV12**. Place KillerSpots early in the chain, on the source — it needs the raw neighbouring frames for motion detection and the MC repair.

## How it works

[#how-it-works](#how-it-works)

Dirt is a pixel that is **present in neither the previous nor the next frame** (after motion compensation): it differs from both MC neighbours in the same direction. Grain is independent noise — it rarely deviates from both neighbours at once in the same direction, so it is rejected by construction.

Pipeline per frame:

1. **MVTools** builds motion-compensated neighbours `fc1` (forward) and `bc1` (backward).
2. **Scene boundary** from `scuts.txt` (if given) — on cut frames cleaning is disabled entirely (the frame sits on a scene join; the repairer would pull a frame from the wrong scene).
3. **Fade / transition** by luma — if the frame's mean shift to its neighbours exceeds `fade_thr`, cleaning is disabled (on a fade the whole frame "drops out").
4. **Dropout detection**: `DIRTY = |cur−fc1| > t AND |cur−bc1| > t AND sign(cur−fc1) == sign(cur−bc1)`, with global luma-drift compensation so gentle fades do not trigger it.
5. **Size filter** (connected components, 8-connectivity): removes large blobs (fire, motion), keeps small dots (`spot_max`) and thin scratches of any length (`scratch_w`).
6. **Block-motion gating**: the frame is split into sectors; a sector whose SAD to the raw neighbours is high is excluded from cleaning (`motion_thr`). The moving region is dilated by `motion_grow` sectors to cover the edge of moving objects.
7. **Repair**: `clean = median(fc1, o, bc1)` (a temporal median discards the dirt, which exists only in the current frame), then `merged = mt_merge(o, clean, mask)` — outside the mask the pixel is **bit-for-bit** the original, so grain is never touched.

The three gates (size, motion, scene/fade) all narrow *where* the repair is allowed to act. Everything they exclude passes through unchanged.

## Parameters

[#parameters](#parameters)

`KillerSpotsKG` is the wrapper you call. It builds the MC neighbours, runs the detector, and applies the repair.

| Parameter | Type | Default | Description |
| --- | --- | --- | --- |
| `t_temporal` | int | 40 | Dropout threshold. Set above the grain peak (≈4–5σ) and below dirt contrast |
| `sector` | int | 32 | Motion-detector sector side, px. 0 = motion detector off |
| `motion_thr` | int | 15 | SAD-per-pixel threshold: sector above this → moving → not cleaned |
| `motion_grow` | int | 1 | Dilate the moving region by N sectors (cover moving-object edges) |
| `fade_thr` | int | 12 | Mean frame shift above this → fade/transition → not cleaned. 0 = off |
| `scenes_file` | string | `""` | Path to a `scuts.txt` of scene boundaries. Cleaning is off on cut frames |
| `frame_offset` | int | 0 | `n_scuts = n − frame_offset` (for AVS2 / QTGMC bob; 0 in AVS1) |
| `spot_max` | int | 0 | A component ≤ spot_max px on both axes = dirt. 0 = size filter off |
| `scratch_w` | int | 0 | A component whose narrow axis ≤ scratch_w = scratch (any length). 0 = off |
| `dilate` | int | 1 | Number of `mt_inflate` steps on the mask before the repair |
| `bbox_x` | int | 0 | Mask expansion, horizontal |
| `bbox_y` | int | `bbox_x` | Mask expansion, vertical |
| `show_mask` | bool | false | Output the mask instead of the result (diagnostic) |
| `show_clean` | bool | false | Output the clean source (diagnostic) |
| `show_motion` | bool | false | Output the moving-sector map over the source (diagnostic) |

### Tuning order

[#tuning-order](#tuning-order)

1. `t_temporal` first — raise it until a clean grainy frame gives an empty mask, then check that real dirt still shows. The threshold lives between the grain peak and the dirt contrast.
2. `scenes_file` + `fade_thr` — kill false positives on cuts and fades. With a verified `scuts.txt`, cuts are exact; `fade_thr` catches the gradual fades that the file does not list.
3. `motion_thr` / `motion_grow` — exclude moving content (fire, pans). Watch the `show_motion` map.
4. `spot_max` / `scratch_w` — only if large blobs still leak through the motion gate.

## Usage examples

[#usage-examples](#usage-examples)

### Minimal, grain-safe

[#minimal-grain-safe](#minimal-grain-safe)

```
KillerSpotsKG(t_temporal=40)
```

### Full pipeline with scene cuts

[#full-pipeline-with-scene-cuts](#full-pipeline-with-scene-cuts)

```
KillerSpotsKG(t_temporal=40, sector=32, motion_thr=15, motion_grow=1, \
    fade_thr=12, scenes_file="O:\project\scuts.avs.scenes.txt")
```

### With size filter (material with strong fire/flares)

[#with-size-filter](#with-size-filter)

```
KillerSpotsKG(t_temporal=40, spot_max=6, scratch_w=3, \
    scenes_file="O:\project\scuts.avs.scenes.txt")
```

`spot_max=6` keeps dots up to 6×6 px, `scratch_w=3` keeps scratches up to 3 px wide of any length; thicker, larger components (fire) are dropped.

### In AVS2 after a QTGMC bob

[#in-avs2-after-qtgmc-bob](#in-avs2-after-qtgmc-bob)

```
# QTGMC bob shifts the stream +1 frame relative to scuts.txt
KillerSpotsKG(t_temporal=40, scenes_file="scuts.avs.scenes.txt", frame_offset=1)
```

## scuts.txt format

[#scutstxt-format](#scutstxt-format)

Plain text, one integer (scene-boundary frame number) per line, optional `#` comment after the number. Frame 0 is not listed. Compatible with the SCDetectEOD format. Cyrillic paths are supported.

```
2685  # dHistY=542 ssim=489 t_ratio=823
3120
```

A frame is treated as a boundary if it is in the list (first frame of a new scene) or if `n+1` is in the list (last frame of the outgoing scene) — the same semantics as SpliceDetect.

## GUI tuner

[#gui-tuner](#gui-tuner)

```
python killerspots_tuner.py
```

Drag-and-drop a source index (`.dgi` / `.lwi` / video) into the window. Three panels — Source / Mask / Result; parameter sliders with live preview; auto-detection of `scuts.avs.scenes.txt` next to the source; a button to copy the ready AVS line. The "motion map" checkbox shows the motion detector's per-sector decision.

Requires Python 3, Pillow, numpy, windnd, and the AviSynth+ DLL for preview rendering.

## Build from source

[#build-from-source](#build-from-source)

Requires MSVC (not MinGW — AviSynth+ has a vtable layout incompatibility with GCC).

From the **x64 Native Tools Command Prompt for VS 2022**:

```
cl /LD /EHsc /O2 KillerSpotsMask.cpp
```

Put `KillerSpotsMask.dll` and `KillerSpotsKG.avsi` in the AviSynth+ plugins64 directory. Delete the old DLL before replacing it.

## Contributors

[#contributors](#contributors)

- **Shurik Pronkin** — `shurik_pronkin` ([@schpuppa-art](https://github.com/schpuppa-art)) — author and maintainer

See [`CONTRIBUTORS.md`](CONTRIBUTORS.md).

## Credits and license

[#credits-and-license](#credits-and-license)

KillerSpots © 2026 Shurik Pronkin.
Released under the MIT License. See `LICENSE`.

Built on MVTools, RgTools and MaskTools2. Feedback and patches welcome via GitHub issues or the doom9 thread.
