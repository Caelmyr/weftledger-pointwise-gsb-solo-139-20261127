#!/usr/bin/env python3
"""Rebuild synthetic camera-style textile specimens with a deterministic seed."""
from pathlib import Path
import json

import numpy as np
from PIL import Image, ImageDraw
from scipy.ndimage import gaussian_filter

DESTINATION = Path(__file__).resolve().parent.parent / 'demo'
RNG = np.random.default_rng(1931)


def layered_cloth(width, height):
    y, x = np.indices((height, width))
    shift = np.sin(y / 160) * 4 + np.cos(y / 74) * 1.5
    center = x - shift
    cloth = (center > 30) & (center < width - 35)
    radial = np.exp(-(((x - width * 0.40) / width) ** 2 + ((y - height * 0.28) / height) ** 2))
    warp = np.cos(center * np.pi * 2 / 5.2) * 5.6
    weft = np.cos(y * np.pi * 2 / 6.8) * 4.6
    twill = np.cos((x * 1.3 - y) * np.pi * 2 / 8) * 2.9
    faded = gaussian_filter(RNG.normal(0, 1.0, (height, width)), sigma=5) * 21
    smooth_y = (y + np.sin(x / 180) * 1.75) % 80
    fill = np.cos((smooth_y - 20) * np.pi * 2 / 80)
    major = np.exp(-((smooth_y - 22) / 7.0) ** 2)
    minor = np.exp(-((smooth_y - 47) / 2.6) ** 2)
    vine = np.abs(np.sin((x - y * 0.22) * np.pi / 36)) ** 9 * np.sin(np.pi * smooth_y / 80) ** 2
    selvedge = (np.abs(center - 43) < 7) | (np.abs(center - (width - 48)) < 7)
    shadow = (1 - radial) * 45
    rgb = []
    for index, baseline in enumerate((142, 165, 138)):
        band = major * (33 - index * 2) + minor * (12 + index * 2)
        pigment = 7 * fill - band - vine * (31 if index == 1 else 21)
        ink = baseline + warp + weft + twill + faded + pigment - shadow
        ink += RNG.normal(0, 1.9, (height, width))
        ink += selvedge * nudge(index)
        margin = 34 - index * 2 + radial * 12 + RNG.normal(0, 1.8, (height, width))
        rgb.append(np.where(cloth, ink, margin))
    raster = np.uint8(np.clip(np.stack(rgb, axis=-1), 0, 255))
    return Image.fromarray(raster)


def nudge(index):
    return (15, 2, -15)[index]


def roll_photographs():
    picture = layered_cloth(800, 940)
    draw = ImageDraw.Draw(picture)
    draw.line([(217, 286), (241, 281), (285, 282), (308, 277), (355, 278), (369, 272)],
              fill='#3d4e40', width=5)
    draw.line([(218, 284), (246, 279), (290, 280), (307, 275), (352, 276)],
              fill='#c4c4a1', width=2)
    draw.polygon([(575, 147), (584, 145), (597, 155), (598, 164), (593, 173), (583, 163)],
                 fill='#5e5449')
    draw.arc([(494, 602), (536, 626)], 10, 325, fill='#4e644a', width=3)
    for x in range(42, 759):
        y = round(725 + 10 * np.sin((x - 42) * np.pi / 717))
        if 550 < x < 622:
            continue
        thickness = 9 + round(3 * np.cos(x / 80))
        fill = (46, 55, 45) if x % 7 else (48, 56, 46)
        draw.line([(x, y), (x, y + thickness)], fill=fill)
    draw.line([(65, 779), (742, 780)], fill='#909376', width=2)
    picture.crop((0, 0, 780, 550)).save(DESTINATION / 'roll-a.png', optimize=True)
    picture.crop((12, 350, 792, 900)).save(DESTINATION / 'roll-b.png', optimize=True)


def twill():
    height, width = 530, 780
    y, x = np.indices((height, width))
    phase_x = x + y * 0.043 + np.sin(y / 70) * 2
    phase_y = y - x * 0.056 + np.sin(x / 125) * 6
    weave_a = np.cos(phase_x * 2 * np.pi / 7) * 18
    weave_b = np.cos(phase_y * 2 * np.pi / 9) * 16
    filaments = np.cos((x * 0.7 + y) * 2 * np.pi / 2.7) * 2.5
    broad = gaussian_filter(RNG.normal(0, 1, (height, width)), 4) * 38
    glow = 15 * np.exp(-((x - 350) / 400) ** 2 - ((y - 285) / 285) ** 2)
    shadows = 1.5 * RNG.normal(0, 1, (height, width))
    planes = [
        channel + weave_a + weave_b + filaments + broad + glow + shadows
        for channel in (165, 148, 119)
    ]
    picture = Image.fromarray(np.uint8(np.clip(np.stack(planes, axis=-1), 0, 255)))
    draw = ImageDraw.Draw(picture)
    for number in range(58):
        r = int(RNG.integers(2, 6))
        X = int(RNG.integers(74, 690))
        Y = int(RNG.integers(72, 486))
        fill = '#e2d1a8' if number % 3 else '#6b5843'
        if number % 5 == 0:
            draw.line([(X - r * 2, Y - r), (X, Y), (X + r * 2, Y + r // 2)], fill=fill, width=2)
        else:
            draw.ellipse([X, Y, X + r * 2, Y + r], fill=fill)
    draw.line([(105, 246), (221, 239), (345, 223), (474, 226), (585, 234), (720, 248)],
              fill='#5e5944', width=5)
    draw.rectangle((570, 29, 748, 142), fill='#b1ab99')
    for x_coord in range(574, 746):
        level = int(165 + (x_coord - 574) * 0.17)
        draw.line([(x_coord, 33), (x_coord, 138)], fill=(level + 4, level + 1, level - 4), width=2)
    picture.save(DESTINATION / 'twill.png', optimize=True)
    return picture


def wear(source):
    sample = source.crop((178, 140, 628, 460))
    sample.save(DESTINATION / 'wear-before.png', optimize=True)
    array = np.asarray(sample).astype(float)
    # The rubbing specimen shifts slightly between exposures. Rebuild the
    # after-treatment photo from the same cloth displaced by a few pixels so
    # the cell correspondence has a real offset to recover.
    height, width = array.shape[:2]
    yy, xx = np.indices((height, width))
    source_x = np.clip(xx - 6, 0, width - 1)
    source_y = np.clip(yy - 4, 0, height - 1)
    moved = array[source_y, source_x]
    y, x = np.indices(moved.shape[:2])
    patch = np.clip(1 - ((x - 232) / 121) ** 2 - ((y - 163) / 83) ** 2, 0, 1)
    blur = gaussian_filter(moved, sigma=(2.0, 2.0, 0))
    patch = np.tile(patch[..., None], (1, 1, 3))
    mixed = (1 - patch) * moved + (blur + 24) * patch
    mix = Image.fromarray(np.uint8(np.clip(mixed, 0, 255)))
    mix.save(DESTINATION / 'wear-after.png', optimize=True)


def metadata():
    record = {
        'roll': {'code': 'WL-028 SAMPLE', 'mill': 'Aster Loom', 'fabric': 'Printed cotton twill',
                 'color': 'Juniper / Reed', 'length_mm': 920, 'width_mm': 680,
                 'notes': 'Synthetic training roll with camera-style cloth, printed repeats and a photographed splice.'},
        'photos': [
            {'file':'roll-a.png', 'label':'A · Roll head', 'origin_mm':0, 'lane':'Face', 'capture':'overview',
             'ruler': [{'first':[100,54],'second':[100,254],'length_mm':200}]},
            {'file':'roll-b.png', 'label':'B · Splice approach', 'origin_mm':350, 'lane':'Face', 'capture':'overview',
             'ruler': [{'first':[95,58],'second':[95,258],'length_mm':200}]},
            {'file':'twill.png', 'label':'C · Yarn under raking light', 'origin_mm':110, 'lane':'Centre', 'capture':'detail',
             'ruler': [{'first':[88,60],'second':[88,260],'length_mm':20}]},
            {'file':'wear-before.png', 'label':'D · Swatch before rubbing', 'origin_mm':130, 'lane':'Swatch', 'capture':'before',
             'ruler': [{'first':[48,42],'second':[48,242],'length_mm':20}]},
            {'file':'wear-after.png', 'label':'E · Swatch after rubbing', 'origin_mm':130, 'lane':'Swatch', 'capture':'after',
             'ruler': [{'first':[48,42],'second':[48,242],'length_mm':20.4}]},
        ],
        'preset_by_tool': {
            'density': {'photo':2, 'region':[38,39,554,215], 'min_period_px':4, 'max_period_px':16},
            'skew': {'photo':2, 'region':[38,39,554,490]},
            'width': {'photo':0, 'region':[8,30,778,540], 'minimum_mm':670},
            'splice': {'photo':1, 'region':[60,319,705,429], 'target_px':380},
            'anomaly': {'photo':0, 'region':[193,242,400,323], 'area_px':14, 'contrast':0.1},
            'pattern': {'photo':0, 'region':[90,35,680,530], 'min_period_px':48, 'max_period_px':105, 'bands':5},
            'trace': {'photo':0, 'points':[[213,284],[284,281],[355,277]]},
            'shade': {'photo':0, 'patches':[{'region':[61,78,135,122],'label':'Outer face'}, {'region':[203,78,281,122],'label':'Centre face'}, {'region':[532,82,601,126],'label':'Inner face'}]},
            'shade-groups': {'photo':0, 'patches':[{'region':[61,78,135,122],'label':'Outer face'}, {'region':[203,78,281,122],'label':'Centre face'}, {'region':[532,82,601,126],'label':'Inner face'}]},
            'registration': {'photo':0, 'second':1, 'pairs':[{'first':[174,380],'second':[162,30]},{'first':[410,450],'second':[398,100]},{'first':[621,480],'second':[609,130]}], 'refine_px':8},
            'abrasion': {'photo':3, 'second':4, 'region':[34,34,417,286], 'second_region':[34,34,417,286],
                         'reference_region':[9,11,82,78], 'second_reference':[9,11,82,78],
                         'grid_cols':4, 'grid_rows':4},
            'shrink': {'photo':3, 'second':4, 'method':'evidence-lines',
                       'region':[40,38,408,272], 'second_region':[40,38,408,272],
                       'grid_cols':3, 'grid_rows':3, 'policy':'firm'},
            'motif-match': {'photo':0, 'second':1, 'region':[83,92,470,158],
                            'second_region':[71,60,458,355]},
            'surface': {'photo':2, 'region':[55,278,704,498]},
            'bow': {'photo':2, 'region':[86,191,735,267], 'left_point':[105,246],'right_point':[720,248], 'search_px':35},
            'lighting': {'photo':2, 'region':[576,34,745,137]},
            'rectify': {'photo':0, 'points':[[130,113],[675,101],[698,390],[153,413]], 'width_px':600},
            'profile': {'photo':0, 'points':[[265,104],[273,204],[276,347]], 'half_width_px':4},
        },
    }
    (DESTINATION / 'demo.json').write_text(json.dumps(record, ensure_ascii=False, indent=2) + '\n')


if __name__ == '__main__':
    DESTINATION.mkdir(exist_ok=True)
    roll_photographs()
    wear(twill())
    metadata()
