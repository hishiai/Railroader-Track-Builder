# データの出典と利用条件

Railroader Track Builder のソフトウェアには GPL-2.0-or-later が適用されます。入力データの再利用や生成したマップ MOD の配布には、利用したデータごとの条件が適用されます。MOD の作者は、使用したデータの提供元と利用条件を確認し、公開用の出典文書を別途作成して配布物に添付してください。 [ソフトウェアのライセンス](LICENSE)

## 国土数値情報 鉄道データ（N02）

国土交通省の鉄道区間データを QGIS のラインレイヤーとして読み込みます。公開用の出典文書には、使用したデータの年度、該当するデータページの URL、加工した旨など、提供元が求める情報を記載してください。 [国土交通省の整備データ一覧](https://nlftp.mlit.go.jp/ksj/gml/gml_datalist.html) · [国土数値情報の利用条件 FAQ](https://nlftp.mlit.go.jp/ksj/other/faq.html)

## Mapterhorn Terrarium DEM

実地形の標高データです。Builder は対象タイルの標高を取得し、再投影、補間、量子化して Railroader の地形に変換します。標高データの原典とライセンスは地域によって異なります。Mapterhorn の出典ページと原典カタログで対象地域の原典を確認し、必要なクレジットとライセンスを公開用の出典文書に記載してください。 [Mapterhorn の出典と利用条件](https://mapterhorn.com/attribution/) · [原典カタログ](https://download.mapterhorn.com/attribution.json)

## ESA WorldCover 2021 v200

実地形の土地被覆分類に使用する 10 m データです。CC BY 4.0 に従い、出典、ライセンスへのリンク、再投影と Railroader 用の土地被覆分類への変換を明示してください。以下は提供元の出典表記です。 [データセット](https://doi.org/10.5281/zenodo.7254221) · [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)

> © ESA WorldCover project 2021 / Contains modified Copernicus Sentinel data (2021) processed by ESA WorldCover consortium

## その他の入力データ

利用者が指定するラインレイヤーには、その提供元の利用条件が適用されます。再配布と加工物の公開に関する条件を確認し、必要な情報を公開用の出典文書に記載してください。平面地形を新規生成する場合の標高と土地被覆には設定値を使用します。既存地形へタイルを追加した場合は、既存タイルに使ったデータの出典も引き継いでください。

プラグインの配布物にはソースコードと文書を収録しています。取得済みデータ、地形キャッシュ、生成した個別の MOD は各利用者の環境で管理されます。
