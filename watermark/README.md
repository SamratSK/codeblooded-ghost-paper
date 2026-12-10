# Watermark engine

Gives each student's copy of exam content a hidden ID, and reads it back from a leak.
Student ID `0..65535`, exam ID `0..255`.

## Setup
```powershell
$env:PYTHONUTF8 = "1"        # TrustMark fails to build on Windows without this
uv sync
$env:WATERMARK_KEY = "a-long-random-secret"   # keep on the server; needed to embed and detect
```
Model files (~65 MB) download on first image use.

## Demo UI
`uv run python ui.py`, then open http://127.0.0.1:8000 (this machine only). Without
`WATERMARK_KEY` it makes a key in `.demo-key`.

## Command line
```powershell
uv run python -m watermark embed image page.png --student 4211 --exam 7 -o marked.png
uv run python -m watermark detect image leaked.jpg

# phone photos need nothing extra. If one fails, give the page corners
# (clockwise from top-left); the original size is optional but lets the dots read too
uv run python -m watermark detect image photo.jpg --corners "90,70 1180,40 1230,880 60,830" --size 1280x900

uv run python -m watermark embed text q.txt --student 4211 --exam 7 --wording -o marked.txt
uv run python -m watermark detect text leaked.txt
# retyped leak: needs the unmarked original and the IDs you issued
uv run python -m watermark detect text leaked.txt --original q.txt --candidates "4210:7,4211:7,4212:7"
```
`detect` exits 0 only when it names someone.

## From Python (inside this folder, or with it on `PYTHONPATH`)
```python
from watermark import image, text

marked = image.embed(pil_image, 4211, 7, key)
image.detect(leaked_image, key)        # Result(status, student, exam, marks)

text.embed(question, 4211, 7, key, pairs=text.load_pairs())   # omit pairs to keep wording
text.detect(leaked, key)               # (student, exam) or None
text.detect_wording(leaked, question, issued_ids, key)        # dict with "status"
```

## What was measured
12 synthetic text pages (1000 to 1920 px wide), JPEG-compressed. No wrong names, and
0 false hits on 24 unmarked images.

| Leaked copy | Correct |
|---|---|
| 720, 480, 400, 320 px wide, quality 40 | 12/12 each |
| 480 px, quality 20 | 12/12 |
| Cropped to half (also then shrunk) | 12/12 |
| Small crop (640x450) | 6/12 |
| Phone photo, **simulated** | 10/10 |

Two real phone photos of a laptop screen (a picture and a question) were read with no
corners given. Photographs (not text pages) get no grain
and a weaker invisible mark.

Not tested: other phones or screens, printed paper, dark mode, deliberate removal.

## Limits
- Marked images get a thin grey frame so photos can be located. Every page gets faint paper grain, light smudging and visible dots
  (`image.GRAIN`, `neural.STRENGTH`, `dots.STRENGTH`). Re-run the tests after changing them.
- In phone photos the page is found automatically and read by the invisible mark only.
  A page running off one side of the photo is handled by estimating the missing part
  (a phone photo missing roughly a quarter of the page was read). Much more than that,
  two or more sides cut off, or no visible page edge may fail.
- The invisible mark alone does not survive cropping; the dots do, in screenshots.
- Close-ups (`watermark.informed.match`): needs the unmarked original and the list of issued IDs;
  it compares the photo with each copy. Read a real phone photo showing about a fifth of a
  question. Its thresholds have had only a few false-accusation checks, and 500 IDs take
  under a minute.
- Hidden text characters are removed by retyping, OCR and some chat apps.
- Review `watermark/words.json`: every pair must be interchangeable in your questions.
  Wording detection needs at least `log2(candidates) + 10` of those words.

## Test
`uv run python test_watermark.py`
