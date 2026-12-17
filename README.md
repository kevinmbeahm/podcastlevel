# Taiwan podcasts by HSK level

Ranks Taiwan's top Apple Podcasts shows by how hard their everyday conversation is for a Mandarin learner.
Language-teaching shows are filtered out, so what's left is native conversation.

```
pip install faster-whisper jieba opencc-python-reimplemented feedparser   # plus ffmpeg on PATH
python pipeline.py all --top 50          # or run stages one by one: charts, fetch, transcribe, score, report
```

Outputs: `report.html` (ranked table with a word-level bar per show) and `results.csv`.

## How a show is scored
1. **charts**: reads the Apple Podcasts Taiwan top chart and looks up each show's RSS feed. Shows are dropped if their genre is Education, Language Learning, Kids & Family or similar, or if their title looks like a lesson (學英文, 華語教學, HSK, …). `work/shows.json` lists what was dropped and why.
2. **fetch**: takes the latest `--episodes` full episodes (default 2), skips the first `--skip` seconds (intros and ads, default 120) and keeps `--minutes` (default 6) of audio.
3. **transcribe**: faster-whisper (`--model small` by default; `medium` or `large-v3` are more accurate but slower).
4. **score**: converts the transcript to Simplified Chinese (the HSK lists are in Simplified), splits it into words with jieba, and gives each word its HSK level. Names, places and numbers are left out. An unlisted compound gets the level of its hardest listed part. Anything else counts as "beyond HSK".
   - **Suggested level**: the lowest HSK level whose vocabulary covers 95% of the words in the sample. 98% coverage is the usual threshold for comfortable listening, so it's reported too.
   - **Chars/min**: speech speed. Under 200 is relaxed, over 300 is rapid.
   - **Flags**: mostly non-Chinese text, low ASR confidence (often Taiwanese Hokkien or Hakka), or very little speech.
5. **report**: writes the HTML and CSV.

HSK word lists come from [drkameleon/complete-hsk-vocabulary](https://github.com/drkameleon/complete-hsk-vocabulary) (MIT), in `data/`.
`--scheme newest` (default) uses the 2025 HSK 3.0 lists; `new` uses the 2021 lists; `old` uses HSK 2.0.

## Known limits
- Transcripts are converted with OpenCC `tw2sp`, which also maps Taiwan terms to mainland ones (軟體 → 软件), so they get the HSK level of their mainland equivalent. Taiwan words with no equivalent (酸民, 夯) still count as "beyond HSK".
- The 2025 lists in this dataset leave out some basic words (没, 妈, 有时候); those fall back to their 2021 or HSK 2.0 level. Particles and interjections (喔, 欸, 啦) are not counted.
- Whisper output is not perfect, especially with overlapping speech, code-switching into English, or Taiwanese.
- A few minutes from 2 episodes is a sample, not the whole show. Raise `--episodes` and `--minutes` for steadier numbers.

## What's in the repo
- `report.html`, `results.csv`: results of the run of 2026-12-16 (top 50 shows on Apple Podcasts Taiwan, 2 × 6-minute samples each, Whisper `small`, beam 1).
- `work/shows.json`: the chart used and the shows dropped, with reasons. `work/scores.json`: per-show scores.
- `data/descriptions.json`: a short English description of each show, written from its sampled transcripts.
- `work/feeds.json`: each show's own description from its RSS feed (`feeds` stage), with links and contact details removed; `data/feed_overrides.json` holds verbatim excerpts used where automatic cleaning fell short. `data/feed_translations.json` holds an English translation of each, stored with the Chinese it translates; if a feed's text changes on a later run, the report shows the Chinese until it is translated again.
- Audio and transcripts are not committed (`work/audio/`). Re-run `fetch` and `transcribe` to recreate them.
- `data/hsk_complete.json` is from drkameleon/complete-hsk-vocabulary (MIT licence).
