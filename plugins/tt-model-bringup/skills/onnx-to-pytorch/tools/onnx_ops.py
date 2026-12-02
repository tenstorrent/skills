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

def onnx_reshape(x: torch.Tensor, shape) -> torch.Tensor:
    """ONNX Reshape semantics: a 0 in `shape` copies the input dim."""
    shape = shape.tolist() if isinstance(shape, torch.Tensor) else list(shape)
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
