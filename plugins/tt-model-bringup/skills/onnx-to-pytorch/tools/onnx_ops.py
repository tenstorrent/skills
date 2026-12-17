"""Helper ops used by generated plain-PyTorch models (ONNX semantics that torch lacks).

Everything here is plain PyTorch built from elementwise ops, gather, reshape
and concat, so each helper can be lowered piece by piece. `GRID_SAMPLE_IMPL`
switches grid_sample between the decomposed version and F.grid_sample.
"""
import torch
import torch.nn.functional as F

GRID_SAMPLE_IMPL = "decomposed"  # or "torch" for F.grid_sample


def grid_sample(x: torch.Tensor, grid: torch.Tensor, align_corners: bool = False) -> torch.Tensor:
    """Bilinear grid_sample with zero padding (ONNX GridSample, mode=bilinear, padding_mode=zeros).

    x: [N, C, H, W], grid: [N, Ho, Wo, 2] with (x, y) in [-1, 1] -> [N, C, Ho, Wo].
    The decomposed form is four gathers from the flattened feature map, each
    weighted by its bilinear coefficient and an in-bounds mask.
    """
    if GRID_SAMPLE_IMPL == "torch":
        return F.grid_sample(x, grid, mode="bilinear", padding_mode="zeros", align_corners=align_corners)
    n, c, h, w = x.shape
    _, ho, wo, _ = grid.shape
    gx, gy = grid[..., 0], grid[..., 1]
    if align_corners:
        ix = (gx + 1) * (0.5 * (w - 1))
        iy = (gy + 1) * (0.5 * (h - 1))
    else:
        ix = ((gx + 1) * w - 1) * 0.5
        iy = ((gy + 1) * h - 1) * 0.5
    x0 = torch.floor(ix)
    y0 = torch.floor(iy)
    wx1 = ix - x0
    wy1 = iy - y0
    wx0 = 1 - wx1
    wy0 = 1 - wy1
    flat = x.reshape(n, c, h * w)
    out = None
    for xi, yi, wt in ((x0, y0, wx0 * wy0), (x0 + 1, y0, wx1 * wy0),
                       (x0, y0 + 1, wx0 * wy1), (x0 + 1, y0 + 1, wx1 * wy1)):
        valid = (xi >= 0) & (xi <= w - 1) & (yi >= 0) & (yi <= h - 1)
        idx = yi.clamp(0, h - 1) * w + xi.clamp(0, w - 1)
        idx = idx.to(torch.int64).reshape(n, 1, ho * wo).expand(n, c, ho * wo)
        v = torch.gather(flat, 2, idx).reshape(n, c, ho, wo)
        term = v * (wt * valid.to(x.dtype)).unsqueeze(1)
        out = term if out is None else out + term
    return out


# ---- ONNX-semantics helpers (Reshape-0, empty Concat, NonZero, GatherND, ScatterND) ----

def onnx_reshape(x: torch.Tensor, shape, allowzero: bool = False) -> torch.Tensor:
    """ONNX Reshape semantics: with allowzero=0 a 0 in `shape` copies the input dim; with allowzero=1 it is a literal 0."""
    shape = shape.tolist() if isinstance(shape, torch.Tensor) else list(shape)
    if not allowzero:
        shape = [x.shape[i] if s == 0 else s for i, s in enumerate(shape)]
    return x.reshape(shape)


def cat_skip_empty(xs, dim: int) -> torch.Tensor:
    """torch.cat that ignores zero-sized inputs, as onnxruntime does."""
    nonempty = [x for x in xs if x.numel() > 0]
    return torch.cat(nonempty if nonempty else list(xs), dim)


def nonzero(x: torch.Tensor) -> torch.Tensor:
    """ONNX NonZero: indices as [rank, N]."""
    return torch.nonzero(x).T


def gather_nd(x: torch.Tensor, idx: torch.Tensor) -> torch.Tensor:
    """ONNX GatherND with batch_dims=0."""
    return x[tuple(idx.long().unbind(-1))]


def scatter_nd(data: torch.Tensor, idx: torch.Tensor, updates: torch.Tensor) -> torch.Tensor:
    """ONNX ScatterND (reduction=none) for non-rectangular index sets."""
    out = data.clone()
    k = idx.shape[-1]
    flat = idx.reshape(-1, k).long()
    out[tuple(flat[:, j] for j in range(k))] = updates.reshape(-1, *updates.shape[idx.dim() - 1:])
    return out


# ---- ONNX Resize mode=linear (from the SegFormer test copy; bit-identical to onnxruntime on every case tested) ----

def _linear_axis_coords(n_in: int, n_out: int, scale: float, coord: str):
    """Per-output-position (lo index, hi index, weight_lo, weight_hi), float32 maths in onnxruntime's operation order.

    source coordinate (scale is the float32 out/in ratio):
      half_pixel          (i + 0.5) / scale - 0.5
      pytorch_half_pixel  same, but 0 when the output size is 1
      align_corners       i * (n_in - 1) / (n_out - 1)   (0 when the output size is 1)
      asymmetric          i / scale
    clamped to [0, n_in - 1]; lo = floor, hi = min(lo + 1, n_in - 1); weight_hi = coord - lo, weight_lo = hi - coord;
    when lo == hi (last row/column) both weights are 0.5, as in onnxruntime (0.5*a + 0.5*a == a exactly).
    """
    i = torch.arange(n_out, dtype=torch.float32)
    s = torch.tensor(scale, dtype=torch.float32)
    if coord == "half_pixel" or (coord == "pytorch_half_pixel" and n_out > 1):
        c = (i + 0.5) / s - 0.5
    elif coord == "pytorch_half_pixel":
        c = torch.zeros_like(i)
    elif coord == "align_corners":
        c = i * float(n_in - 1) / float(n_out - 1) if n_out > 1 else torch.zeros_like(i)
    elif coord == "asymmetric":
        c = i / s
    else:
        raise NotImplementedError(coord)
    c = c.clamp(0.0, float(n_in - 1))
    lo = torch.floor(c)
    hi = torch.clamp(lo + 1.0, max=float(n_in - 1))
    w_hi, w_lo = c - lo, hi - c
    same = lo == hi
    half = torch.full_like(c, 0.5)
    return lo.to(torch.int64), hi.to(torch.int64), torch.where(same, half, w_lo), torch.where(same, half, w_hi)


def resize_linear(x: torch.Tensor, axes, out_sizes, scales, coord: str = "half_pixel") -> torch.Tensor:
    """ONNX Resize(mode=linear, antialias=0, exclude_outside=0).

    Two resized axes (bilinear, what the SegFormer decoder uses): four index_select gathers, each weighted by the product of the two
    per-axis weights, summed in onnxruntime's order -> bit-identical to onnxruntime on every case tested. Any other number of resized
    axes: one two-tap linear interpolation per axis (equal to ORT to ~1 ulp). Built from arange / floor / clamp / index_select / mul / add.
    """
    cs = [_linear_axis_coords(x.shape[ax], n, sc, coord) for ax, n, sc in zip(axes, out_sizes, scales)]

    def bc(v, ax):
        shape = [1] * x.dim()
        shape[ax] = v.numel()
        return v.reshape(shape)

    if len(axes) == 2:
        (a0, a1), ((lo0, hi0, wl0, wh0), (lo1, hi1, wl1, wh1)) = axes, cs
        out = None
        for i0, w0 in ((lo0, wl0), (hi0, wh0)):
            for i1, w1 in ((lo1, wl1), (hi1, wh1)):
                g = torch.index_select(torch.index_select(x, a0, i0), a1, i1)
                term = (bc(w0, a0) * bc(w1, a1)) * g
                out = term if out is None else out + term
        return out
    for ax, (lo, hi, wl, wh) in zip(axes, cs):
        x = torch.index_select(x, ax, lo) * bc(wl, ax) + torch.index_select(x, ax, hi) * bc(wh, ax)
    return x
