# アプリの使い方

アプリだけで練習は完結する（ChatGPT は不要）。

```sh
uv run python gui.py      # http://127.0.0.1:8792/ が開く（PRON_GUI_PORT で変更可）
```

録音はブラウザのマイクで行い、停止すると音声を送って解析する（Chrome は WebM、Safari は MP4。読み込みに ffmpeg を使う）。ブラウザの雑音除去・自動音量調整は切って録る。

## スマホで使う（Tailscale）

スマホのブラウザでマイクを使うには HTTPS が要る。Tailscale の `tailscale serve` で、tailnet の中だけで使える HTTPS の入口を作る（インターネットには公開されない）。

```sh
tailscale serve --bg --https=8792 http://127.0.0.1:8792   # 一度だけ。やめるときは --https=8792 off
uv run python gui.py
```

スマホ（同じ tailnet に参加）で `https://<この PC の名前>.<tailnet>.ts.net:8792/` を開く。URL は起動時に表示される。録音中は画面が消えないようにしている（対応ブラウザのみ）。この PC の Tailscale 名は自動で受け付ける。別名で開く場合は `PRON_GUI_HOSTS=名前:ポート` を足す。

## 流れ

1. 「＋ 原稿」で原稿を登録する（お手本の生成が始まる）。
2. 録音ボタンで発表を録る。停止すると自動で解析される。
3. 「分析を見る」で、赤い印のある語をクリックしてお手本と聴き比べる。
4. 気になる文は「この文を録り直す」で、良くなるまでその場で確かめる。

## 原稿の登録と修正

- **「＋ 原稿」**：英文を貼るか .txt / .md をドロップすると、1 行 1 文に自動で分ける（e.g. や et al. では切らない。Markdown の記号や日本語のメモは除く）。`#` 見出しがあれば見出しごとに別の原稿（`01-cover` など）にする。プレビューで確認・選択してから保存する。
- **原稿カード**：選んだ原稿の全文を表示する。A− / A+ で文字の大きさを変えられる（発表モードにも効き、ブラウザごとに記憶する）。「修正」で本文を直し、「確定」で保存、「取消」で元に戻す。確定したとき内容が変わっていれば 1 行 1 文に分け直し、変わった文のお手本だけ作り直す。
- 前の版は `slides/.history/` に残り、`#` のメモ行は消えない。
- 録音は開始時点の原稿を保存しているので、録音中に直しても採点はずれない。

原稿のファイルは `slides/<名前>.txt`（1 行 1 文、`#` で始まる行はメモ）。`slides/` は git の管理対象外。

## お手本

`uv sync --extra reference` を入れると、原稿の 1 文ずつをローカルの TTS（Kokoro-82M）が読み上げ、同じ方法で解析しておく。2 回目以降はキャッシュを使う。声は環境変数 `PRON_TTS_VOICE`（既定 `af_heart`、アメリカ英語）で変えられる。

`uv sync --extra reference --extra qwen3` で **Qwen3-TTS** も入れると、原稿カードの選択欄で「お手本: Qwen3」に切り替えられる（設定は `data/settings.json`）。

| | Kokoro（既定） | Qwen3-TTS 1.7B |
|---|---|---|
| 速さ | CPU で 1 文 1 秒未満 | RTX 4060 で音声の長さの約 0.9 倍。初回はモデル（約 4 GB）の取得と読み込みに数分 |
| Yes/No 疑問文の文末 | ほとんど上がらない | はっきり上がる（Is it ready? で +11 半音） |
| 必要なもの | CPU | GPU 推奨（VRAM 約 4 GB）。CPU でも動くが遅い |

- 切り替えると、その声のお手本を作り直す（声ごとに別にキャッシュする）。
- 録音の分析画面のお手本は、その録音を解析したときの声を使う。
- Qwen3 のモデルは、GUI・CLI・MCP サーバーで共有する。最初に必要になったとき専用のワーカー（`tts_server.py`、127.0.0.1:8796、`PRON_TTS_PORT` で変更可）が自動で起動して 1 回だけ読み込み、合成を 1 件ずつ受け付ける。10 分間依頼がなければ終了して GPU のメモリを返す（`PRON_TTS_IDLE` 秒で変更可）。ログは `~/.cache/pronunciation-practice/tts-worker.log`。
- モデルと話者は環境変数 `PRON_QWEN3_MODEL`（既定 `Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice`。軽い `…-0.6B-CustomVoice` も可）と `PRON_QWEN3_SPEAKER`（既定 `Aiden`。英語の話者は `Aiden`、`Ryan`）で変えられる。

## 分析画面

履歴の「分析」、または録り終えた直後の「分析を見る」から開く。

- 文ごと・語ごとに、ピッチ曲線（自分: 実線、お手本: 破線）・単語・正しい IPA・聞こえた IPA を縦に並べ、ずれた音・強勢・抜けを赤で示す。
- 語をクリックするとその語だけを、文の ▶ でその文だけを再生する（自分 / お手本 / 両方を切り替え）。
- 日本語のアドバイスを重要な順に 4 件まで出し、残りは折りたたむ。
- お手本はその録音のときの原稿の版から作るので、あとで原稿を直しても対応はずれない。

## 1 文の録り直し

分析画面の各文の「● この文を録り直す」で 1 文だけ録り直し、その場で採点して元の録音の下に並べる（点数の推移、語ごとの IPA とピッチ、アドバイス）。

録り直しの音声は保存しない。聴き返し用に最新 1 回分だけを一時ファイルに置き、次の録り直しか GUI の終了で消す。履歴にも ChatGPT にも残らない。

## 発表モード

録音カードの「発表モード」から開く。スライドの PDF をめくりながら通しで練習し、パートごとに録音・採点する。

- **PDF**：「PDF を追加」で選ぶと `slides/<名前>.pdf` に保存する。表示は同梱の pdf.js で行い、ネットには出ない。
- **頁と原稿**：n 頁目には番号 n の原稿（`01-cover` など）を自動で出す。原稿のない頁や、1 つのパートに 2 頁使う場合は「頁と原稿」で頁ごとに選び直す（`slides/<名前>.deck.json` に保存）。PDF がなければ原稿の順にめくる。
- **めくる**：スライドの左半分 / 右半分をタップ、‹ › ボタン、← → ↑ ↓、PageUp / PageDown、スペース（プレゼン用のリモコンもこれらのキーを送る）。めくると原稿が切り替わり、お手本の準備も始まる。
- **通し練習**：● で開始。頁をめくって原稿が変わるたびに、それまでのパートを 1 回分の録音として送って解析し、すぐ次のパートの録音を始める。原稿のない頁では録音を止め、2 秒未満で通り過ぎたパートは送らない。■ で終了。
- **時間**：全体とパートごとの経過時間を出す。見出しに「（約0:36）」のような目安があればパートの時間と比べ、超えたら赤くする（見出しごとに保存した原稿は見出しを `#` のメモ行として残す）。
- **終わったあと**：パートごとの時間・目安・点数の一覧を出し、「分析」から各パートの分析画面を開ける。録音は通常の履歴にも残る。

## CLI

```sh
uv run python pron.py record slides/cover.txt             # Enter で録音停止 → そのまま解析
uv run python pron.py analyze talk.flac slides/cover.txt  # 既存の音声を取り込む
uv run python pron.py analyze --id cover-003              # 解析だけやり直す
uv run python pron.py list
```

原稿とお手本の操作（人にも、Claude Code や Codex などシェルを使うエージェントにも）。GUI の貼り付けと同じ規則で 1 行 1 文に分けて `slides/` に保存し、前の版は `slides/.history` に残す。

```sh
cat talk.md | uv run python pron.py script add 03-method -   # 標準入力かファイル。Markdown 可
uv run python pron.py script add --by-headings talk.md      # 見出しごとに 1 原稿（01-cover, 02-outline, 同名は -2）
uv run python pron.py script list --json                    # [{"slide_id", "lines", "reference_ready"}]
uv run python pron.py script show 03-method --json          # {"slide_id", "lines": [{"line", "text", "ready"}]}
uv run python pron.py reference 03-method --wait --json     # お手本を生成（変わった文だけ）。--wait なしは裏で生成
uv run python pron.py stage 03-method --json                # GUI でこの原稿を選ぶ（MCP の prepare_practice と同じ）
```

`--json` を付けると標準出力は JSON だけになる。失敗は常に `{"error": "..."}` を標準出力に出し、終了コードは 1（入力が不正）、2（その原稿がない）、3（`uv sync --extra reference` していない）、4（お手本の生成に失敗）。

## 保存先と安全性

- 結果は `data/pron.db`（SQLite）、音声は `data/audio/`。保存先は `PRON_DATA_DIR`、原稿の置き場は `PRON_SLIDES_DIR` で変えられる。
- GUI は 127.0.0.1 だけで待ち受け（tailnet からは `tailscale serve` 経由）、起動ごとの使い捨てトークンと Host ヘッダーを確かめる。ほかのウェブページから録音を始めたり消したりはできない。
- CLI の録音だけは PipeWire の `pw-record` を使う（Linux）。
- tailnet から開ける人は、このページの操作（録音・削除など）がすべてできる。tailnet に他人の端末を入れている場合は注意する。
