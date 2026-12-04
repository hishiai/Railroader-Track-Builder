# Railroader Track Builder

QGIS で鉄道のラインを取り込み、線路と地形を含む Railroader 用マップ MOD を作るプラグインです。

本プラグインのソースコードは OpenAI Codex で生成しました。

## インストール

対象環境は Windows 11、QGIS 3.44.16 Solothurn LTR、Railroader 0.6.3 です。

1. GitHub のリリースから `railroader_track_builder-1.0.0.zip` をダウンロードします。 [リリース一覧](https://github.com/hishiai/Railroader-Track-Builder/releases)
2. QGIS の［プラグイン → プラグインの管理とインストール → ZIPからインストール］で ZIP を指定します。旧版からの更新も同じ手順です。
3. プラグインを有効にし、［Railroader Track Builder］またはツールバーのアイコンからパネルを開きます。

## 最初のマップを作る

1. QGIS に国土数値情報の鉄道データ（N02）か任意のラインレイヤーを追加し、Builder の **［入力ラインレイヤー］** で選びます。必要なら［抽出対象］と［取り込み範囲］を絞ります。

   N02 は配布 ZIP を展開してから、鉄道区間（`RailroadSection`）を QGIS に追加します。 [国土交通省の鉄道データ案内](https://nlftp.mlit.go.jp/ksj/gml/datalist/KsjTmplt-N02-2025.html)

   - **シェープファイル**は `*_RailroadSection.shp` を開きます。同名の `.dbf`、`.shx`、`.prj` を同じフォルダーに置きます。
   - **GeoJSON** は `*_RailroadSection.geojson` を開きます。2016年版以降に含まれます。
   - **GML（`.xml`）** は、QGIS で鉄道区間をラインレイヤーとして開ける場合に使えます。読み込めない場合は同梱のシェープファイルか GeoJSON を使います。

2. **［Nodeプレビュー］** で位置を確認し、［プレビューを確認して取り込む］を押して編集用 GeoPackage の保存先を指定します。プレビューが更新された場合は、確認して取り込みボタンをもう一度押します。
3. ［マップ出力］で［新規MOD］を選び、マップ名、**MOD識別子**（例 `example/my-map`）、MODバージョンを入力します。作者・説明・ライセンスは任意です。**［MOD出力先フォルダ］** には未作成または空のフォルダーを指定します。
4. ［実地形］か［平面地形］を選び、［地形・線路一括］で **［MODを生成］** を押します。先に範囲を見たい場合は［地形計画を確認］を使います。
5. Railroader で使うには、生成した MOD フォルダーを `Documents\Railroader\ModDev` の直下にコピーします。 [Railroader のマップ MOD ガイド](https://docs.railroadergame.com/modding/map-modding/)

## 線路の編集と再出力

- 編集を再開するには **［開く…］** で Builder の GeoPackage を指定します。手描きで始める場合は［新規GeoPackage…］を選びます。確定した編集は GeoPackage に自動保存されます。
- **［線路追加］** で点を順にクリックし、Enter または右クリックで確定します。［分岐追加］では既存の接続点（Node）や線路区間（Segment）から描き始めます。
- クリック、矩形ドラッグ、始点と終点の指定で選択できます。Shift で追加、Ctrl で反転、Esc で解除します。選んだ線路は **Delete キー** か［削除］で削除できます。
- 既存 MOD を更新するには、対象フォルダーを指定し、**［既存MODに追加］** か［既存MODの線路を全置換］を選びます。バックアップや分岐地点 CSV の保存先は出力結果に表示されます。

## 制限

- 構内配線、分岐器の精密調整、地形の仕上げは Railroader のマップエディタで行います。平面上で交差する線路の接続は地図上で確認してください。
- 実地形の取得にはインターネット接続が必要で、地形データの提供範囲に依存します。地形計画で線路上の不足区間が残る場合は、該当する Segment を分割してから計画を見直してください。
- 線路を追加出力しても既存 MOD の線路と自動接続されません。同じ線路を再度追加すると重なります。

## ライセンスと出典

ソフトウェア本体は GPL-2.0-or-later です。生成した MOD を配布する場合は、使用データの利用条件に従って `DataAttribution.txt` に出典を記載してください。 [ライセンス本文](LICENSE) · [データの出典と利用条件](DATA_SOURCES.md) · [変更履歴](CHANGELOG.md)
