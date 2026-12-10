"""Faint tiled dot grid. Survives crops, resizing and heavy compression."""
import numpy as np
import torch
import torch.nn.functional as F
from PIL import Image

from .payload import unpack

CELL = 12            # px per cell on a 1280 px wide page; scales with page width
GRID = 16            # cells per tile side
TILE = CELL * GRID
REF_WIDTH = 1280
SUB = 4              # fold bins per cell when reading
BINS = GRID * SUB
STRENGTH = 10.0      # grey levels a dot darkens by (visibility vs robustness knob)
MIN_Z = 5.0          # sync peak needed before the data is even looked at
MIN_SYNC = 0.80      # fraction of sync cells that must read correctly

_rng = np.random.default_rng(7)   # fixed layout shared by embed and detect
_order = _rng.permutation(GRID * GRID)
SYNC_CELLS, DATA_CELLS = _order[:96], _order[96:]          # 160 data = 40 bits x 4
SYNC_VALUES = _rng.permutation([1, -1] * 48)
WHITEN = _rng.integers(0, 2, 160) * 2 - 1

DEVICE = "cuda" if torch.cuda.is_available() else "cpu"


def _dot(size: int) -> np.ndarray:
    """Soft round dot filling most of a size x size cell."""
    r = (np.arange(size) + 0.5) / size - 0.5
    d = np.hypot(r[:, None], r[None, :])
    return np.clip((0.40 - d) / 0.15, 0, 1)


def tile_size(width: int) -> int:
    """Tile side for a page this wide (floor keeps dots visible to the detector)."""
    return max(128, round(TILE * width / REF_WIDTH))


def embed(img: Image.Image, bits: list[int], strength: float | None = None) -> Image.Image:
    cells = np.zeros(GRID * GRID)
    cells[SYNC_CELLS] = SYNC_VALUES
    cells[DATA_CELLS] = (np.tile(bits, 4) * 2 - 1) * WHITEN
    tile = np.kron((cells > 0).reshape(GRID, GRID), _dot(CELL))   # dot = +1, blank = -1
    w, h = img.size
    side = tile_size(w)
    tile = np.asarray(Image.fromarray(tile.astype(np.float32)).resize((side, side), Image.BILINEAR))
    mask = np.tile(tile, (h // side + 1, w // side + 1))[:h, :w]
    out = np.asarray(img.convert("RGB"), np.float32)
    # the eye notices the same step far more on dark areas, so dots fade there
    luma = out @ np.array([0.299, 0.587, 0.114], np.float32) / 255
    out = out - (strength or STRENGTH) * (mask * np.clip(0.4 + 2 * luma, 0, 1))[..., None]
    return Image.fromarray(np.clip(out, 0, 255).round().astype(np.uint8))


def _residual(img: Image.Image):
    """High-passed luma, plus a mask that ignores text and edges."""
    y = torch.from_numpy(np.array(img.convert("L"), np.float32)).to(DEVICE)[None, None]
    k = 15
    bg = F.avg_pool2d(F.pad(y, (k // 2,) * 4, mode="replicate"), k, stride=1)
    r = (y - bg)[0, 0]
    keep = (r.abs() < 3 * STRENGTH).float()
    # text pixels and the halo around them carry no dot information
    keep = 1 - F.max_pool2d(1 - keep[None, None], 3, stride=1, padding=1)[0, 0]
    return r * keep, keep


def _fold_matrix(length: int, periods: torch.Tensor) -> torch.Tensor:
    """One BINS x length matrix per period, adding pixels into their position in the tile."""
    x = torch.arange(length, device=DEVICE) + 0.5
    pos = (x / periods[:, None] % 1) * BINS - 0.5
    low = pos.floor()
    frac = pos - low
    low = low.long()
    m = torch.zeros(len(periods), BINS, length, device=DEVICE)
    m.scatter_add_(1, (low % BINS)[:, None], (1 - frac)[:, None])
    m.scatter_add_(1, ((low + 1) % BINS)[:, None], frac[:, None])
    return m


def _kernel_fft(values: np.ndarray) -> torch.Tensor:
    k = np.kron(values.reshape(GRID, GRID), _dot(SUB))
    return torch.fft.rfft2(torch.tensor(k, dtype=torch.float32, device=DEVICE)).conj()


def detect(img: Image.Image, key: str, scales=(0.3, 3.1)) -> tuple[int, int] | None:
    """Return (student, exam), or None. scales = tile size in this image / TILE."""
    w, h = img.size
    if min(w, h) < 32:
        return None
    r, keep = _residual(img)
    sync = np.zeros(GRID * GRID)
    sync[SYNC_CELLS] = SYNC_VALUES
    sync_fft = _kernel_fft(sync)
    one = np.zeros(GRID * GRID)
    one[0] = 1
    dot_fft = _kernel_fft(one)

    lo, hi = scales
    found = []
    steps = np.exp(np.arange(np.log(lo), np.log(hi) + 1e-9, 0.002))
    for chunk in np.array_split(steps, max(1, len(steps) // 64)):
        periods = torch.tensor(TILE * chunk, dtype=torch.float32, device=DEVICE)
        mx, my = _fold_matrix(w, periods), _fold_matrix(h, periods)
        folded = (my @ r @ mx.mT) / (my @ keep @ mx.mT).clamp(min=1e-3)
        spec = torch.fft.rfft2(folded - folded.mean((1, 2), keepdim=True))
        corr = -torch.fft.irfft2(spec * sync_fft, s=(BINS, BINS)).flatten(1)   # dots darken
        peak, where = corr.max(1)
        z = (peak - corr.mean(1)) / (corr.std(1) + 1e-9)
        for i in (z >= MIN_Z).nonzero().flatten().tolist():
            found.append((z[i].item(), where[i].item(), spec[i]))

    answers = set()
    for _, peak, spec in sorted(found, key=lambda f: -f[0])[:5]:
        dy, dx = divmod(peak, BINS)
        resp = -torch.fft.irfft2(spec * dot_fft, s=(BINS, BINS))
        cells = resp.roll((-dy, -dx), (0, 1))[::SUB, ::SUB].flatten().cpu().numpy()
        cells = cells - np.median(cells)
        if np.mean(np.sign(cells[SYNC_CELLS]) == SYNC_VALUES) < MIN_SYNC:
            continue
        soft = (cells[DATA_CELLS] * WHITEN).reshape(4, 40).sum(0)
        hit = unpack((soft > 0).astype(int).tolist(), key)
        if hit:
            answers.add(hit)
    return answers.pop() if len(answers) == 1 else None
