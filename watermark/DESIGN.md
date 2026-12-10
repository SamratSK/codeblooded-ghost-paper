# Watermark engine: design

## Why
Exam monitoring. Each student gets their own copy of the question content. If a
question leaks, the engine reads the leaked text or image and names the copy it
came from. Leaks may be screenshots, forwarded images, or phone photos.

## Goals
- Mark an image or a text with a student ID and exam ID.
- Recover them from a leaked copy. **Low-resolution images must work.**
- Handle screenshots first, then phone photos.

## Not doing
- No production server, database or screenshot blocking. This is a module the exam
  app calls. `ui.py` is a local demo only (added on request).
- No claim of surviving a deliberate, skilled removal attempt.

## Must never happen
- Naming the wrong student. If a check fails, the answer is "no mark found".
- A mark that makes a question hard to read or changes its meaning.

## Approaches considered (images)
| Approach | Trade-off |
|---|---|
| A. Faint dot grid only | Simple and survives crops, but visible and filterable |
| **B. Dot grid + TrustMark (chosen)** | Two independent marks, but needs PyTorch |
| C. Hand-built frequency mark | Invisible, but weak at low res and with phone photos |

## How it works
**Images**
1. Dot grid: a faint tile encoding the ID plus a checksum, repeated over the page.
   Built first.
2. TrustMark (variant Q): invisible neural mark, added under the dots. Faint
   paper grain is applied first, because on plain white it did not survive the
   dots at 480 px (0/8). Grain beat a page gradient .
3. Reading tries both. If they disagree, report both and name nobody.

4. Marked images get a thin frame so the page can be found in a photo. A page running
   off one side is rebuilt by estimating the missing part.
5. Close-ups: given the original and the issued IDs, compare the photo with each copy.

**Text**
1. Hidden zero-width characters, repeated through the text, for copy-paste leaks.
2. Wording variants for retyped leaks. Only word pairs from a list you approve.
   Needs a long enough passage; short ones report "not enough text".

**Interface:** a Python package plus a small command line: `embed` and `detect`,
for `image` and `text`.

## Pass marks (my proposal)
| Leak | Required |
|---|---|
| Screenshot resized to 480 px wide, JPEG quality 40 | ID recovered |
| Screenshot cropped to half | ID recovered (dot grid) |
| Unmarked image or text | "no mark found" |
| Phone photo of a screen | Measured and reported, no promise |

## Constraints
- TrustMark Q models: about 17 MB (embed) + 48 MB (detect). Detection alone needs
  only the 48 MB file. Downloaded on first use.
- Managed with uv (no pip), Python 3.12, PyTorch CUDA 13.0 build (1.9 GB
  download), tested on the RTX 5060.
- On a fresh machine, set `PYTHONUTF8=1` before `uv sync`, or TrustMark fails to
  build on Windows.

## Left to the builder
Dot layout and strength, bit sizes, error correction, and how a cropped or
tilted image is realigned. If automatic realignment of phone photos fails,
the fallback is passing in the page's four corners.
