# Third Party Notices

このプロジェクトに含まれる第三者のコードと、その著作権表示を記載します。

## noVNC 1.7.0

- 場所: `src/vm_portal/static/novnc/`（改変なし。ハッシュは `sbom/vendored.json` に記録）
- 入手元: https://github.com/novnc/noVNC
- 著作権: Copyright (C) 2022 The noVNC authors（同じ場所の `AUTHORS` を参照）
- ライセンス: MPL-2.0。一部のファイルは BSD 系（`LICENSE.txt` を参照）。本文は `docs/LICENSE.MPL-2.0`、`docs/LICENSE.BSD-2-Clause`、`docs/LICENSE.BSD-3-Clause` にあります

## pako（noVNC に同梱）

- 場所: `src/vm_portal/static/novnc/vendor/pako/`
- 入手元: https://github.com/nodeca/pako
- 著作権: Copyright (C) 2014-2016 by Vitaly Puzrin
- ライセンス: MIT。本文は同じ場所の `LICENSE` にあります

## 参考にした設計

コードは含みませんが、次のプロジェクトの設計を参考にしました。詳細は [docs/references.md](docs/references.md) にあります。

- ConvoyPanel/coterm（MIT）: 中継が VNC 認証を代行し、ブラウザには認証なしと見せる方式
