# EPUB to Audiobook Converter (Single POV)

A lightweight Python script that converts EPUB e-books into chapter-by-chapter MP3 audiobooks using Microsoft Edge's free neural text-to-speech voices (via `edge-tts`).

## Features

- **Resume-friendly** — Skips already-generated chapters and can start from any chapter number
- **Smart filtering** — Ignores title pages, copyright pages, and TOC; only processes real chapters (>300 chars)
- **Mac-optimized paths** — Automatically checks iCloud Desktop first, falls back to local Desktop
- **Rate-limit safe** — Built-in 5-second pause between chapters to avoid Microsoft TTS blocks

## Requirements

```bash
pip install ebooklib beautifulsoup4 edge-tts
```

## Setup

1. Place your EPUB file on your Desktop and name it **`book.epub`**
2. Run the script:

```bash
python script.py
```

## Output

MP3 files are saved to:
```
~/Desktop/Audiobook_Chapters/
Chapter_01.mp3
Chapter_02.mp3
...
```

## Usage

### Start from Chapter 1 (default)

```python
asyncio.run(resume_conversion(start_chapter=1))
```

### Start from a different chapter
Edit the last line of the script:

```python
asyncio.run(resume_conversion(start_chapter=9))
```

Or run directly in Python:

```python
import asyncio
from audiobook_converter import resume_conversion
asyncio.run(resume_conversion(start_chapter=1))
```

## How It Works

| Step | Action |
|------|--------|
| 1 | Scans `~/Desktop/book.epub` (or iCloud Desktop) |
| 2 | Extracts all HTML documents from the EPUB |
| 3 | Filters out short/non-chapter content (< 300 characters) |
| 4 | Loops from your `start_chapter` to the end |
| 5 | Skips any MP3s that already exist |
| 6 | Generates audio using `en-US-AvaMultilingualNeural` |
| 7 | Pauses 5 seconds between requests |

# Chapter Voice Audiobook (DUO POV)

Turns a book (`.txt` or `.docx`) into an audiobook with **two voices**. No AI is used: the voice for each chapter is chosen by a letter in its heading.

| Heading | Voice |
|---|---|
| `Chapter 2 D` | Male (Andrew) |
| `Chapter 3 H` | Female (Ava) |

Everything under a heading is read in that voice until the next heading.

## Requirements

- Python 3.9+
- [ffmpeg](https://ffmpeg.org/) (with ffprobe) on your PATH
- An internet connection while the audio is made (the voices come from Microsoft via `edge-tts`)

```bash
pip install edge-tts python-docx
```

`python-docx` is only needed for `.docx` files.

## Usage

```bash
python chapter_voice_audiobook.py              # asks for the book file
python chapter_voice_audiobook.py book.txt     # creates book_audiobook/
python chapter_voice_audiobook.py book.txt --dry-run   # check chapters and voices first
```

You get one MP3 per chapter, for example `002 - Chapter 1 D.mp3`.

### Options

| Option | What it does |
|---|---|
| `--dry-run` | Lists the chapters and their voices; makes no audio |
| `--m4b` | Also builds one `.m4b` audiobook with chapter markers |
| `--chapters 1-3,7` | Renders only these chapters |
| `--rate +10%` | Changes the reading speed |
| `--swap` | Swaps the voices (D = female, H = male) |
| `--flat` | Reads dialogue evenly, with no special delivery |
| `--title`, `--author` | Sets the MP3/M4B tags |
| `--overwrite` | Re-renders chapters that already exist |
| `-o FOLDER` | Output folder (default: `<book name>_audiobook`) |

## Heading rules

- Accepted styles: `Chapter 4 - D`, `Chapter 5: H`, `Chapter 6 (D)`, `Chapter 7 H - The Storm`, `Prologue D`, `Epilogue H`.
- A heading with no letter (`Chapter 8`) keeps the previous chapter's voice.
- Text before the first heading is read in the female voice (change `DEFAULT_SIDE` in the script).
- A line such as `* * *` is a scene break (a longer pause).
- Quoted dialogue gets livelier delivery: questions rise, `!` adds energy, and words like "whispered" or "shouted" change the volume.

## Good to know

- Interrupted runs continue where they stopped, because finished clips are saved in the `.cache` folder inside the output folder.
- To change the voices, edit `MALE_VOICE` and `FEMALE_VOICE` at the top of the script.
- The book's text is sent to Microsoft's servers in small pieces to make the speech.


## Troubleshooting

| Issue | Fix |
|-------|-----|
| `book.epub not found` | Ensure the file is named exactly `book.epub` and is on your Desktop |
| Microsoft blocks requests | Increase the `asyncio.sleep(5)` value or run fewer chapters per session |
| Wrong chapter count | Some EPUBs split chapters into multiple HTML files; the 300-char filter usually handles this, but you may need to inspect `all_content` manually |
| Missing chapters in output | Check that the EPUB's chapter documents are of type `ITEM_DOCUMENT` and not images or stylesheets |

## Notes

- **Voice:** Uses `en-US-AvaMultilingualNeural`. To change voices, see [edge-tts voice list](https://github.com/rany2/edge-tts).
- **Speed:** Large chapters can take several minutes each. The script runs synchronously per chapter to respect rate limits.
- **Resume:** If the script stops mid-way, simply re-run it. It will skip completed files and continue where it left off.

## License

MIT / Personal use. `edge-tts` is an unofficial wrapper around Microsoft's Edge Read Aloud service.
