#!/usr/bin/env python3
"""从 icon-source.png 生成 FPK 需要的各尺寸图标。

用法：python3 make_icons.py    （需要 Pillow）

生成结果：
    native-template/upsmon-native/ICON.PNG            64x64
    native-template/upsmon-native/ICON_256.PNG        256x256
    native-template/upsmon-native/ui/images/icon_*.png  16/24/32/48/64/72/96/128/256
"""
import os

from PIL import Image

ROOT = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(ROOT, "icon-source.png")
TPL = os.path.join(ROOT, "native-template", "upsmon-native")
SIZES = [16, 24, 32, 48, 64, 72, 96, 128, 256]


def main():
    im = Image.open(SRC).convert("RGBA")
    img_dir = os.path.join(TPL, "ui", "images")
    os.makedirs(img_dir, exist_ok=True)

    im.resize((64, 64), Image.LANCZOS).save(os.path.join(TPL, "ICON.PNG"))
    im.resize((256, 256), Image.LANCZOS).save(os.path.join(TPL, "ICON_256.PNG"))
    for s in SIZES:
        im.resize((s, s), Image.LANCZOS).save(os.path.join(img_dir, "icon_%d.png" % s))

    print("图标已生成：ICON.PNG(64) ICON_256.PNG(256) + ui/images/icon_%s.png" % SIZES)


if __name__ == "__main__":
    main()
