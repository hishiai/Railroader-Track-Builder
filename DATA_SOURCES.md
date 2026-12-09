# データの出典と利用条件

Railroader Track Builder のソフトウェアには GPL-2.0-or-later が適用されます。入力データの再利用や生成したマップ MOD の配布には、利用したデータごとの条件が適用されます。 [ソフトウェアのライセンス](LICENSE)

## 国土数値情報 鉄道データ（N02）

国土交通省の鉄道区間データを QGIS のラインレイヤーとして読み込みます。Builder は `DataAttribution.txt` に基本出典と加工した旨を記録し、使用年度とデータページの URL を特定できた場合は併記します。取り込み画面に補足が必要と表示されたら、使ったデータの年度（西暦の「○○年度」）、該当ページの URL、必要な表記を［出典の補足］に入力してください。既存 GeoPackage などで出典が不足している場合は、出力結果の案内に従い、公開前に `DataAttribution.txt` を補足します。 [国土交通省の整備データ一覧](https://nlftp.mlit.go.jp/ksj/gml/gml_datalist.html) · [国土数値情報の利用条件 FAQ](https://nlftp.mlit.go.jp/ksj/other/faq.html)

## Mapterhorn Terrarium DEM

実地形の標高データです。Builder は対象タイルの標高を取得し、再投影、補間、量子化して Railroader の地形に変換します。標高データの原典とライセンスは地域によって異なります。制作作業用フォルダーに記録された `Terrain.sources.json` と Mapterhorn の原典カタログで対象地域の原典を確認し、公開 MOD の `DataAttribution.txt` に必要なクレジットとライセンスを記載してください。 [Mapterhorn の出典と利用条件](https://mapterhorn.com/attribution/) · [原典カタログ](https://download.mapterhorn.com/attribution.json)

## ESA WorldCover 2021 v200

実地形の土地被覆分類に使用する 10 m データです。CC BY 4.0 に従い、出典、ライセンスへのリンク、再投影と Railroader 用の土地被覆分類への変換を明示してください。Builder は次の出典表記を記録します。 [データセット](https://doi.org/10.5281/zenodo.7254221) · [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)

> © ESA WorldCover project 2021 / Contains modified Copernicus Sentinel data (2021) processed by ESA WorldCover consortium

## その他の入力データ

利用者が指定するラインレイヤーには、その提供元の利用条件が適用されます。再配布と加工物の公開に関する条件を確認し、［出典の補足］に必要な情報を入力してください。平面地形を新規生成する場合の標高と土地被覆には設定値を使用します。既存地形へタイルを追加した場合は、既存タイルに使ったデータの出典も引き継いでください。

プラグインの配布物にはソースコードと文書を収録しています。取得済みデータ、地形キャッシュ、生成した個別の MOD は各利用者の環境で管理されます。
