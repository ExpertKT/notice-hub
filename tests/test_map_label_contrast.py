"""地图楼名的可读性下限：dim 标签压在最浅的底图面上也要够 4.5:1。

界面复核 390 暗色截图时报过「部分站点文字与次要说明偏弱」，量下来不是错觉：
暗色主题 --map-label-dim 是 rgba(237,230,210,.62)，压到 --map-top #6E6E58 上只有 1.96:1；
亮色主题 rgba(58,58,40,.55) 压到 --map-b #C2B08D 上只有 2.36:1。两种情况下都在「看不清」那一档。

做法是把 dim 的两处不透明度提到 .72 / .78，并让 trip.js 给楼名垫一圈底图色描边
（paint-order:stroke）——描边之后字身边上的实际底色就是 --map-ground，而不是随楼体明暗漂移。
这条用例锁的就是这两件事，改配色或改回不带描边的写法都会直接红。
"""
import os
import re
import unittest
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PAGE = os.path.join(ROOT, "noticehub", "web_static", "page.html")
TRIP = os.path.join(ROOT, "noticehub", "web_static", "js", "trip.js")

DIM_RE = re.compile(r"--map-label-dim:rgba\((\d+),(\d+),(\d+),([\d.]+)\)")
GROUND_RE = re.compile(r"--map-ground:(#[0-9A-Fa-f]{6})")
# 底图面上最浅的几种（楼顶、楼身 a/b、草地、水面、走道），dim 标签都可能落在上面。
FACE_RE = re.compile(r"--map-(?:top|a|b|green|water|path):(#[0-9A-Fa-f]{6})")


def _channel(value: float) -> float:
    value /= 255.0
    return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4


def relative_luminance(rgb) -> float:
    r, g, b = rgb
    return 0.2126 * _channel(r) + 0.7152 * _channel(g) + 0.0722 * _channel(b)


def contrast(fg, bg) -> float:
    high, low = relative_luminance(fg), relative_luminance(bg)
    if high < low:
        high, low = low, high
    return (high + 0.05) / (low + 0.05)


def composite(fg, bg, alpha: float):
    return tuple(alpha * f + (1 - alpha) * b for f, b in zip(fg, bg))


def hex_rgb(text: str):
    text = text.lstrip("#")
    return tuple(int(text[i:i + 2], 16) for i in (0, 2, 4))


def themes():
    """按页面里每套主题的 --map-ground 划块，取同块里的 dim 与底图面色。

    返回 [(名字, (dim 颜色, 不透明度), 底图色, [该主题的底图面色])]，暗色在前、亮色在后。
    """
    page = Path(PAGE).read_text(encoding="utf-8")
    grounds = list(GROUND_RE.finditer(page))
    if len(grounds) != 2:
        raise AssertionError("page.html 里应当正好两套 --map-ground：%d" % len(grounds))
    found = []
    for index, ground in enumerate(grounds):
        start = ground.start()
        end = grounds[index + 1].start() if index + 1 < len(grounds) else len(page)
        block = page[start:end]
        dim = DIM_RE.search(block)
        if not dim:
            raise AssertionError("这套主题的块里没有 --map-label-dim")
        faces = [hex_rgb(m.group(1)) for m in FACE_RE.finditer(block)]
        if not faces:
            raise AssertionError("这套主题的块里没有底图面色")
        found.append((("dark", "light")[index],
                      (tuple(int(dim.group(i)) for i in (1, 2, 3)), float(dim.group(4))),
                      hex_rgb(ground.group(1)), faces))
    return found


class MapLabelContrastTest(unittest.TestCase):
    def test_dim_label_reaches_45_against_ground(self):
        """描边之后字边上的底色是底图色，dim 标签在它上面必须 ≥4.5:1。"""
        for name, (rgb, alpha), ground, _faces in themes():
            with self.subTest(theme=name):
                ratio = contrast(composite(rgb, ground, alpha), ground)
                self.assertGreaterEqual(
                    round(ratio, 2), 4.5,
                    "%s 主题的 dim 楼名压在底图上只有 %.2f:1" % (name, ratio))

    def test_dim_label_clears_three_to_one_on_its_own_faces(self):
        """就算描边被浏览器忽略，压在本主题最浅的那种面上也不该低于 3:1。"""
        for name, (rgb, alpha), _ground, faces in themes():
            worst = min(contrast(composite(rgb, face, alpha), face) for face in faces)
            with self.subTest(theme=name):
                self.assertGreaterEqual(round(worst, 2), 3.0, "%s 主题最浅处只有 %.2f:1" % (name, worst))

    def test_building_names_carry_a_ground_halo(self):
        """楼名要垫一圈底图色描边（paint-order:stroke），否则压在浅楼顶上读不出。"""
        source = Path(TRIP).read_text(encoding="utf-8")
        halo = [line for line in source.splitlines() if "out.push('<text" in line and 'paint-order="stroke"' in line]
        self.assertTrue(halo, "trip.js 里没有带 paint-order:stroke 的楼名")
        line = halo[0]
        self.assertIn("token('--map-ground')", line)
        self.assertIn('stroke-width="2.6"', line)


if __name__ == "__main__":
    unittest.main()


