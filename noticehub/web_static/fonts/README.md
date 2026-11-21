# Embedded UI fonts

These WOFF2 files are character subsets for the 群务台 web interface. They are loaded as external, relative `@font-face` resources with `font-display: swap`; no font is embedded as base64 and no complete TTF/OTF package is shipped here.

## MiSans

- Source: Xiaomi MiSans, https://hyperos.mi.com/font/ .
- Supplied source file: `MiSans-Regular.ttf`, Version 4.009.
- Copyright © 2020–2025 Beijing Xiaomi Mobile Software Co., Ltd. All rights reserved. Font metadata credits Xiaomi and Hanyi Fonts.
- Governing license: `LICENSE-MiSans.pdf`, preserved from https://hyperos.mi.com/font-download/MiSans%E5%AD%97%E4%BD%93%E7%9F%A5%E8%AF%86%E4%BA%A7%E6%9D%83%E8%AE%B8%E5%8F%AF%E5%8D%8F%E8%AE%AE.pdf .
- MiSans is available royalty-free for personal and commercial use under that license. Its restrictions on modification, standalone font distribution, sale, and transfer continue to apply. This directory supplies an interface embedding subset with the application; it does not grant a separate license to develop or redistribute a font product. Read the original license for the complete terms.

## LXGW WenKai

- Source: https://github.com/lxgw/LxgwWenKai .
- Supplied source file: `LXGWWenKai-Regular.ttf`, Version 1.530, October 18, 2026.
- Copyright 2021–2026 LXGW; copyright 2020 The Klee Project Authors.
- License: SIL Open Font License 1.1, including the upstream additional permission for web-font subsets, preserved in `LICENSE-LXGWWenKai.txt` from https://raw.githubusercontent.com/lxgw/LxgwWenKai/main/OFL.txt .
- The upstream supplement permits subsetting/format conversion without a mandatory family-name change. Other font modifications and reserved-name requirements remain governed by that license.

## Rebuilding

Scan every character in `page.html` and `js/*.js` into one UTF-8 text file. Generate both files with the installed fontTools `pyftsubset` entry point (`python -m fontTools.subset`):

```text
python -m fontTools.subset <source.ttf> --text-file=<all-ui-characters.txt> --output-file=<subset.woff2> --flavor=woff2 --layout-features=* --name-IDs=* --name-legacy --name-languages=*
```

Keep the source copyright/name metadata and both license files. Regenerate the subsets when interface text gains characters. Characters absent from the source font (for example, some arrow symbols) use the declared system-font fallbacks. User-generated text outside the interface subset also falls back normally.

Suggested owner commit note: “Bundle MiSans/LXGW WenKai interface subsets with upstream license notices; fonts are application assets, not a standalone font distribution.”
