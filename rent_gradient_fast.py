"""High-performance compiled & vectorized kernels for ``pages/Rent_Gradient.py``.

Design goals
------------
1. **100% identical principles and numerical outputs** — every kernel reproduces
   the exact mathematical definitions, tie-breaking rules, normalization constants
   and edge cases of the pure-Python/NetworkX/SciPy reference implementations
   (including NumPy's exact pairwise float64 summation for bit-identical totals).
2. **Thread-safe stability in Streamlit** — uses ``@njit(cache=True, nogil=True)``
   (never OpenMP/TBB ``parallel=True``, which can crash Streamlit script-runner
   threads) dispatched across a small bounded ``ThreadPoolExecutor`` with
   disjoint per-worker scratch buffers and deterministic ordered reductions.
3. **Exact topological 1-core (tree) peeling** — peels degree-1 dead-end trees
   in O(N) before running exact Closeness or exact Brandes Edge Betweenness on
   the smaller 2-core, yielding an exact ~2–3× extra algorithmic speedup on top
   of compiled machine code.
4. **Process-wide caching** — because this is a regular importable module
   (cached in ``sys.modules``), Streamlit reruns never re-execute or re-JIT any
   kernel, never recreate ``pyproj.Transformer`` contexts, and reuse HTTP
   keep-alive connection pools.
5. **Graceful fallback** — if ``numba`` is unavailable or fails to compile,
   ``HAS_NUMBA`` is ``False`` and callers transparently fall back to the
   existing SciPy/NetworkX paths.
"""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import re
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from html import escape as _html_escape
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np
import requests
from pyproj import CRS, Transformer
from requests.adapters import HTTPAdapter

# ----------------------------------------------------------------------------
# Process-wide singletons (created once per server process, not per rerun)
# ----------------------------------------------------------------------------
WEB_MERCATOR: Transformer = Transformer.from_crs("EPSG:4326", "EPSG:3857", always_xy=True)
WEB_MERCATOR_INV: Transformer = Transformer.from_crs("EPSG:3857", "EPSG:4326", always_xy=True)

_ORIG_REQUESTS_GET = requests.get
_ORIG_REQUESTS_POST = requests.post
_SESSION_LOCAL = threading.local()

_HEX_BYTE: Tuple[str, ...] = tuple(f"{i:02x}" for i in range(256))
_LEGEND_LUT_CACHE: Dict[Tuple[Any, ...], np.ndarray] = {}
_LEGEND_LUT_LOCK = threading.Lock()
_PLASMA_HEX_LUT: Optional[Tuple[str, ...]] = None
_ANCHOR_PROJ_CACHE: "OrderedDict[Tuple[float, float], Transformer]" = OrderedDict()
_ANCHOR_PROJ_LOCK = threading.Lock()

_N_WORKERS: int = max(1, min(os.cpu_count() or 1, 8))
_POOL_LOCK = threading.Lock()
_EXECUTOR: Optional[ThreadPoolExecutor] = None
_JIT_LOCK = threading.Lock()
_WARMED_KERNELS: set[str] = set()


def _get_executor() -> ThreadPoolExecutor:
    global _EXECUTOR
    if _EXECUTOR is None:
        with _POOL_LOCK:
            if _EXECUTOR is None:
                _EXECUTOR = ThreadPoolExecutor(max_workers=_N_WORKERS, thread_name_prefix="rg_fast")
                atexit.register(_shutdown_executor)
    return _EXECUTOR


def _shutdown_executor() -> None:
    global _EXECUTOR
    ex = _EXECUTOR
    _EXECUTOR = None
    if ex is not None:
        ex.shutdown(wait=False, cancel_futures=True)


def get_http_session() -> requests.Session:
    """Thread-local HTTP keep-alive session (avoids repeated TLS handshakes)."""
    sess = getattr(_SESSION_LOCAL, "session", None)
    if sess is None:
        sess = requests.Session()
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
        sess.mount("https://", adapter)
        sess.mount("http://", adapter)
        _SESSION_LOCAL.session = sess
    return sess


def _is_unpatched_requests_fn(requests_module: Any, attr: str, orig: Any) -> bool:
    fn = getattr(requests_module, attr, None)
    if fn is None:
        return False
    return (
        fn is orig
        and getattr(fn, "__module__", None) == "requests.api"
        and getattr(fn, "__name__", None) == attr
    )


def http_get(requests_module: Any, url: str, **kwargs: Any) -> Any:
    """Use the keep-alive session unless ``requests.get`` was monkeypatched."""
    if _is_unpatched_requests_fn(requests_module, "get", _ORIG_REQUESTS_GET):
        return get_http_session().get(url, **kwargs)
    return requests_module.get(url, **kwargs)


def http_post(requests_module: Any, url: str, **kwargs: Any) -> Any:
    """Use the keep-alive session unless ``requests.post`` was monkeypatched."""
    if _is_unpatched_requests_fn(requests_module, "post", _ORIG_REQUESTS_POST):
        return get_http_session().post(url, **kwargs)
    return requests_module.post(url, **kwargs)


def cached_anchor_projection(lat: float, lon: float) -> Transformer:
    """Process-wide bounded LRU cache of local azimuthal equidistant projections."""
    key = (float(lat), float(lon))
    with _ANCHOR_PROJ_LOCK:
        hit = _ANCHOR_PROJ_CACHE.get(key)
        if hit is not None:
            _ANCHOR_PROJ_CACHE.move_to_end(key)
            return hit
    local = CRS.from_proj4(f"+proj=aeqd +lat_0={key[0]} +lon_0={key[1]} +datum=WGS84 +units=m")
    tr = Transformer.from_crs("EPSG:4326", local, always_xy=True)
    with _ANCHOR_PROJ_LOCK:
        _ANCHOR_PROJ_CACHE[key] = tr
        _ANCHOR_PROJ_CACHE.move_to_end(key)
        while len(_ANCHOR_PROJ_CACHE) > 64:
            _ANCHOR_PROJ_CACHE.popitem(last=False)
    return tr


def plasma_hex_lut() -> Tuple[str, ...]:
    """256-entry precomputed hex lookup table matching ``matplotlib.colormaps['plasma'](x)``."""
    global _PLASMA_HEX_LUT
    if _PLASMA_HEX_LUT is None:
        import matplotlib
        import matplotlib.colors as mcolors

        cmap = matplotlib.colormaps["plasma"]
        if hasattr(cmap, "colors") and len(cmap.colors) == 256:
            _PLASMA_HEX_LUT = tuple(mcolors.to_hex(c) for c in cmap.colors)
        else:
            _PLASMA_HEX_LUT = tuple(mcolors.to_hex(cmap(i / 255.0)) for i in range(256))
    return _PLASMA_HEX_LUT


def rgb_float_to_hex_list(rgb: np.ndarray) -> List[str]:
    """Fast vectorized conversion of ``(N, 3)`` float RGB in [0, 1] → ``['#rrggbb', ...]``."""
    n = len(rgb)
    if n == 0:
        return []
    u8 = np.rint(rgb * 255.0).astype(np.int32)
    np.clip(u8, 0, 255, out=u8)
    r = u8[:, 0].tolist()
    g = u8[:, 1].tolist()
    b = u8[:, 2].tolist()
    hb = _HEX_BYTE
    return [f"#{hb[rv]}{hb[gv]}{hb[bv]}" for rv, gv, bv in zip(r, g, b)]


def haversine_km_batch(lat0: float, lon0: float, lats: np.ndarray, lons: np.ndarray) -> np.ndarray:
    """Vectorized Haversine distance in km from ``(lat0, lon0)`` to ``(lats, lons)``."""
    lat1 = np.radians(lat0)
    lon1 = np.radians(lon0)
    lat2 = np.radians(lats)
    lon2 = np.radians(lons)
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    a = np.sin(dlat * 0.5) ** 2 + np.cos(lat1) * np.cos(lat2) * np.sin(dlon * 0.5) ** 2
    return 6371.0 * (2.0 * np.arctan2(np.sqrt(a), np.sqrt(np.maximum(1.0 - a, 0.0))))


def cached_legend_lut(legend: List[Dict[str, Any]], tolerance: float) -> np.ndarray:
    """Memoised 5-bit-per-channel RGB → legend-class lookup table."""
    key = (tuple(tuple(int(v) for v in entry["rgb"][:3]) for entry in legend), float(tolerance))
    cached = _LEGEND_LUT_CACHE.get(key)
    if cached is not None:
        return cached
    idx = np.arange(32768)
    rgb = np.stack(
        [((idx >> 10) & 31) * 8 + 4, ((idx >> 5) & 31) * 8 + 4, (idx & 31) * 8 + 4],
        axis=1,
    ).astype(np.float32)
    best = np.full(idx.shape, np.inf, dtype=np.float32)
    lut = np.full(idx.shape, -1, dtype=np.int8)
    for k, entry in enumerate(legend):
        dist = np.sqrt(((rgb - np.asarray(entry["rgb"], dtype=np.float32)) ** 2).sum(axis=1))
        closer = (dist < best) & (dist <= tolerance)
        best[closer] = dist[closer]
        lut[closer] = k
    with _LEGEND_LUT_LOCK:
        if len(_LEGEND_LUT_CACHE) >= 32:
            _LEGEND_LUT_CACHE.clear()
        _LEGEND_LUT_CACHE[key] = lut
    return lut


def _can_write_numba_cache() -> bool:
    """Return True if Numba's disk cache directory is writable (safe on read-only containers)."""
    try:
        cache_dir = os.environ.get("NUMBA_CACHE_DIR")
        if cache_dir:
            target = cache_dir
        else:
            target = os.path.join(os.path.dirname(os.path.abspath(__file__)), "__pycache__")
        if os.path.isdir(target):
            return os.access(target, os.W_OK)
        parent = os.path.dirname(target) or "."
        return os.access(parent, os.W_OK)
    except Exception:
        return False


# ----------------------------------------------------------------------------
# Numba compiled kernels (cache=_NUMBA_CACHE, nogil=True — NO OpenMP/parallel=True)
# ----------------------------------------------------------------------------
_NUMBA_CACHE: bool = _can_write_numba_cache()
try:
    from numba import njit

    HAS_NUMBA: bool = True
except Exception:  # pragma: no cover
    HAS_NUMBA = False

    def njit(*_args: Any, **_kwargs: Any):  # type: ignore[misc]
        def _wrap(fn: Callable[..., Any]) -> Callable[..., Any]:
            return fn

        return _wrap


if HAS_NUMBA:

    # ------------------------------------------------------------------
    # Exact NumPy DOUBLE_pairwise_sum replica (8-way unrolled + pairwise split).
    # Implemented 100% iteratively (zero recursion) so Numba cache=True reloads
    # cleanly across process restarts without recursive-relocation bugs.
    # Guarantees bit-for-bit np.array_equal agreement with depth[reached].sum().
    # ------------------------------------------------------------------
    @njit(cache=_NUMBA_CACHE, nogil=True)
    def _np_pairwise_sum(a: np.ndarray, start: int, n: int) -> float:
        if n <= 0:
            return 0.0
        if n < 8:
            res = 0.0
            for i in range(start, start + n):
                res += a[i]
            return res
        if n <= 128:
            r0 = a[start]
            r1 = a[start + 1]
            r2 = a[start + 2]
            r3 = a[start + 3]
            r4 = a[start + 4]
            r5 = a[start + 5]
            r6 = a[start + 6]
            r7 = a[start + 7]
            i = start + 8
            end8 = start + n - 8
            while i <= end8:
                r0 += a[i]
                r1 += a[i + 1]
                r2 += a[i + 2]
                r3 += a[i + 3]
                r4 += a[i + 4]
                r5 += a[i + 5]
                r6 += a[i + 6]
                r7 += a[i + 7]
                i += 8
            res = ((r0 + r1) + (r2 + r3)) + ((r4 + r5) + (r6 + r7))
            end = start + n
            while i < end:
                res += a[i]
                i += 1
            return res

        # Iterative post-order evaluation of exact binary split tree (depth <= 60)
        st_start = np.empty(64, dtype=np.int64)
        st_n = np.empty(64, dtype=np.int64)
        st_state = np.empty(64, dtype=np.int8)
        val_stack = np.empty(64, dtype=np.float64)

        st_start[0] = start
        st_n[0] = n
        st_state[0] = 0
        sp = 1
        vsp = 0

        while sp > 0:
            sp -= 1
            if st_state[sp] == 1:
                right = val_stack[vsp - 1]
                left = val_stack[vsp - 2]
                val_stack[vsp - 2] = left + right
                vsp -= 1
                continue

            cur_s = int(st_start[sp])
            cur_n = int(st_n[sp])
            if cur_n <= 128:
                if cur_n < 8:
                    res = 0.0
                    for i in range(cur_s, cur_s + cur_n):
                        res += a[i]
                else:
                    r0 = a[cur_s]
                    r1 = a[cur_s + 1]
                    r2 = a[cur_s + 2]
                    r3 = a[cur_s + 3]
                    r4 = a[cur_s + 4]
                    r5 = a[cur_s + 5]
                    r6 = a[cur_s + 6]
                    r7 = a[cur_s + 7]
                    i = cur_s + 8
                    end8 = cur_s + cur_n - 8
                    while i <= end8:
                        r0 += a[i]
                        r1 += a[i + 1]
                        r2 += a[i + 2]
                        r3 += a[i + 3]
                        r4 += a[i + 4]
                        r5 += a[i + 5]
                        r6 += a[i + 6]
                        r7 += a[i + 7]
                        i += 8
                    res = ((r0 + r1) + (r2 + r3)) + ((r4 + r5) + (r6 + r7))
                    end = cur_s + cur_n
                    while i < end:
                        res += a[i]
                        i += 1
                val_stack[vsp] = res
                vsp += 1
            else:
                n2 = cur_n >> 1
                n2 -= n2 & 7
                # Push combine marker, then right child, then left child (LIFO -> left first)
                st_state[sp] = 1
                sp += 1
                st_start[sp] = cur_s + n2
                st_n[sp] = cur_n - n2
                st_state[sp] = 0
                sp += 1
                st_start[sp] = cur_s
                st_n[sp] = n2
                st_state[sp] = 0
                sp += 1

        return val_stack[0]

    # ------------------------------------------------------------------
    # Lazy 4-ary min-heap helpers (inlined by LLVM)
    # No heap_pos random-write array: ~2x faster on sparse planar road graphs.
    # Safe capacity: caller allocates len(indices) + n + 16 (provably >= max pushes
    # for positive-weight Dijkstra since each vertex is popped at most once).
    # ------------------------------------------------------------------
    @njit(cache=_NUMBA_CACHE, nogil=True)
    def _lheap_push(hv: np.ndarray, hd: np.ndarray, hsize: int, v: int, d: float) -> int:
        p = hsize
        hsize += 1
        while p > 0:
            par = (p - 1) >> 2
            pd = hd[par]
            if d < pd:
                hd[p] = pd
                hv[p] = hv[par]
                p = par
            else:
                break
        hd[p] = d
        hv[p] = v
        return hsize

    @njit(cache=_NUMBA_CACHE, nogil=True)
    def _lheap_pop(hv: np.ndarray, hd: np.ndarray, hsize: int) -> Tuple[int, float, int]:
        top_v = hv[0]
        top_d = hd[0]
        hsize -= 1
        if hsize > 0:
            lv = hv[hsize]
            ld = hd[hsize]
            p = 0
            while True:
                c0 = (p << 2) + 1
                if c0 >= hsize:
                    break
                best = c0
                bd = hd[c0]
                c_end = c0 + 4
                if c_end > hsize:
                    c_end = hsize
                for c in range(c0 + 1, c_end):
                    cd = hd[c]
                    if cd < bd:
                        best = c
                        bd = cd
                if bd < ld:
                    hd[p] = bd
                    hv[p] = hv[best]
                    p = best
                else:
                    break
            hd[p] = ld
            hv[p] = lv
        return top_v, top_d, hsize

    # ------------------------------------------------------------------
    # Exact 1-core (dead-end tree) peeling for undirected weighted CSR graphs
    # ------------------------------------------------------------------
    @njit(cache=_NUMBA_CACHE, nogil=True)
    def _peel_one_core(
        indptr: np.ndarray,
        indices: np.ndarray,
        weights: np.ndarray,
        edge_ids: np.ndarray,
        n_nodes: int,
    ) -> Tuple[
        np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray,
        np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray,
        int,
    ]:
        """Peel degree-1 trees onto their attachment 2-core nodes in O(N + M).

        Returns core CSR ``(c_indptr, c_indices, c_weights, c_eids, core_orig,
        core_weight, core_tree_dist)`` plus peel stack ``(peel_u, peel_p, peel_w,
        peel_eid, peel_sub, n_peel)`` for exact O(N) unpeeling.
        """
        deg = np.empty(n_nodes, dtype=np.int32)
        queue = np.empty(n_nodes, dtype=np.int32)
        q_tail = 0
        for u in range(n_nodes):
            d = int(indptr[u + 1] - indptr[u])
            deg[u] = d
            if d == 1:
                queue[q_tail] = u
                q_tail += 1

        removed = np.zeros(n_nodes, dtype=np.uint8)
        sub_size = np.ones(n_nodes, dtype=np.int64)
        tree_dist = np.zeros(n_nodes, dtype=np.float64)

        peel_u = np.empty(n_nodes, dtype=np.int32)
        peel_p = np.empty(n_nodes, dtype=np.int32)
        peel_w = np.empty(n_nodes, dtype=np.float64)
        peel_eid = np.empty(n_nodes, dtype=np.int32)
        peel_sub = np.empty(n_nodes, dtype=np.int64)
        n_peel = 0

        q_head = 0
        while q_head < q_tail:
            u = int(queue[q_head])
            q_head += 1
            if removed[u] or deg[u] != 1:
                continue
            # Find the unique unremoved neighbour p
            p = -1
            w_up = 0.0
            eid_up = -1
            for k in range(indptr[u], indptr[u + 1]):
                nb = int(indices[k])
                if not removed[nb]:
                    p = nb
                    w_up = weights[k]
                    eid_up = int(edge_ids[k])
                    break
            if p < 0:
                continue
            removed[u] = 1
            deg[u] = 0
            deg[p] -= 1
            su = sub_size[u]
            sub_size[p] += su
            tree_dist[p] += tree_dist[u] + float(su) * w_up

            peel_u[n_peel] = u
            peel_p[n_peel] = p
            peel_w[n_peel] = w_up
            peel_eid[n_peel] = eid_up
            peel_sub[n_peel] = su
            n_peel += 1

            if deg[p] == 1:
                queue[q_tail] = p
                q_tail += 1

        # Build compact 2-core CSR
        orig_to_core = np.full(n_nodes, -1, dtype=np.int32)
        n_core = 0
        for u in range(n_nodes):
            if not removed[u]:
                orig_to_core[u] = n_core
                n_core += 1

        core_orig = np.empty(n_core, dtype=np.int32)
        core_weight = np.empty(n_core, dtype=np.int64)
        core_tree_dist = np.empty(n_core, dtype=np.float64)
        c_indptr = np.empty(n_core + 1, dtype=np.int32)
        c_indptr[0] = 0

        m_core = 0
        for u in range(n_nodes):
            cu = int(orig_to_core[u])
            if cu >= 0:
                core_orig[cu] = u
                core_weight[cu] = sub_size[u]
                core_tree_dist[cu] = tree_dist[u]
                for k in range(indptr[u], indptr[u + 1]):
                    if orig_to_core[indices[k]] >= 0:
                        m_core += 1
                c_indptr[cu + 1] = m_core

        c_indices = np.empty(m_core, dtype=np.int32)
        c_weights = np.empty(m_core, dtype=np.float64)
        c_eids = np.empty(m_core, dtype=np.int32)
        pos = 0
        for cu in range(n_core):
            u = int(core_orig[cu])
            for k in range(indptr[u], indptr[u + 1]):
                cv = int(orig_to_core[indices[k]])
                if cv >= 0:
                    c_indices[pos] = cv
                    c_weights[pos] = weights[k]
                    c_eids[pos] = edge_ids[k]
                    pos += 1

        return (
            c_indptr, c_indices, c_weights, c_eids,
            core_orig, core_weight, core_tree_dist,
            peel_u, peel_p, peel_w, peel_eid, peel_sub, n_peel,
        )

    # ------------------------------------------------------------------
    # KERNEL 1: Weighted Brandes Edge Betweenness (works on full graph OR
    # weighted 2-core where each node carries ``node_weight[v] >= 1``)
    # ------------------------------------------------------------------
    @njit(cache=_NUMBA_CACHE, nogil=True)
    def _brandes_edge_bc_chunk(
        indptr: np.ndarray,
        indices: np.ndarray,
        weights: np.ndarray,
        edge_ids: np.ndarray,
        node_weights: np.ndarray,
        sources: np.ndarray,
        n_nodes: int,
        n_edges: int,
        want_closeness: bool,
    ) -> Tuple[np.ndarray, np.ndarray]:
        m_dir = len(indices)
        bc = np.zeros(n_edges, dtype=np.float64)
        close_sums = np.zeros(len(sources), dtype=np.float64) if want_closeness else np.empty(0, dtype=np.float64)

        dist = np.empty(n_nodes, dtype=np.float64)
        settled = np.zeros(n_nodes, dtype=np.int32)
        sigma = np.empty(n_nodes, dtype=np.float64)
        delta = np.empty(n_nodes, dtype=np.float64)
        stack = np.empty(n_nodes, dtype=np.int32)

        # Linked-list predecessor arena (provably <= m_dir entries per source)
        pred_head = np.empty(n_nodes, dtype=np.int32)
        arena_cap = m_dir + 4
        pred_node = np.empty(arena_cap, dtype=np.int32)
        pred_edge = np.empty(arena_cap, dtype=np.int32)
        pred_next = np.empty(arena_cap, dtype=np.int32)

        hcap = m_dir + n_nodes + 16
        hv = np.empty(hcap, dtype=np.int32)
        hd = np.empty(hcap, dtype=np.float64)

        stamp = np.int32(0)
        inf = np.inf
        for si in range(len(sources)):
            s = int(sources[si])
            ws = float(node_weights[s])
            stamp += np.int32(1)
            dist.fill(inf)
            arena_len = 0
            stack_len = 0

            dist[s] = 0.0
            sigma[s] = 1.0
            pred_head[s] = -1
            hv[0] = s
            hd[0] = 0.0
            hsize = 1

            d_sum = 0.0
            while hsize > 0:
                v, d, hsize = _lheap_pop(hv, hd, hsize)
                if settled[v] == stamp:
                    continue
                settled[v] = stamp
                stack[stack_len] = v
                stack_len += 1
                delta[v] = 0.0
                if want_closeness:
                    d_sum += float(node_weights[v]) * d
                sv = sigma[v]
                start = indptr[v]
                end = indptr[v + 1]
                for k in range(start, end):
                    w = int(indices[k])
                    if settled[w] == stamp:
                        continue
                    vw_dist = d + weights[k]
                    dw = dist[w]
                    if vw_dist < dw:
                        dist[w] = vw_dist
                        sigma[w] = sv
                        pred_node[arena_len] = v
                        pred_edge[arena_len] = edge_ids[k]
                        pred_next[arena_len] = -1
                        pred_head[w] = arena_len
                        arena_len += 1
                        hsize = _lheap_push(hv, hd, hsize, w, vw_dist)
                    elif vw_dist == dw:
                        sigma[w] += sv
                        pred_node[arena_len] = v
                        pred_edge[arena_len] = edge_ids[k]
                        pred_next[arena_len] = pred_head[w]
                        pred_head[w] = arena_len
                        arena_len += 1

            if want_closeness:
                close_sums[si] = d_sum

            # Brandes edge accumulation in reverse settling order
            for k in range(stack_len - 1, -1, -1):
                w = int(stack[k])
                coeff = (float(node_weights[w]) + delta[w]) / sigma[w]
                p_idx = pred_head[w]
                while p_idx >= 0:
                    v = int(pred_node[p_idx])
                    e = int(pred_edge[p_idx])
                    c = sigma[v] * coeff
                    bc[e] += ws * c
                    delta[v] += c
                    p_idx = int(pred_next[p_idx])

        return bc, close_sums

    # ------------------------------------------------------------------
    # KERNEL 2: Weighted Closeness Centrality (exact 2-core & pivot)
    # ------------------------------------------------------------------
    @njit(cache=_NUMBA_CACHE, nogil=True)
    def _dijkstra_closeness_core_chunk(
        indptr: np.ndarray,
        indices: np.ndarray,
        weights: np.ndarray,
        core_weight: np.ndarray,
        sources: np.ndarray,
        n_core: int,
    ) -> np.ndarray:
        out = np.empty(len(sources), dtype=np.float64)
        dist = np.empty(n_core, dtype=np.float64)
        hcap = len(indices) + n_core + 16
        hv = np.empty(hcap, dtype=np.int32)
        hd = np.empty(hcap, dtype=np.float64)
        inf = np.inf

        for si in range(len(sources)):
            s = int(sources[si])
            dist.fill(inf)
            dist[s] = 0.0
            hv[0] = s
            hd[0] = 0.0
            hsize = 1
            total = 0.0
            reached = 0
            while hsize > 0:
                v, d, hsize = _lheap_pop(hv, hd, hsize)
                if d > dist[v]:
                    continue
                total += float(core_weight[v]) * d
                reached += 1
                start = indptr[v]
                end = indptr[v + 1]
                for k in range(start, end):
                    w = int(indices[k])
                    nd = d + weights[k]
                    if nd < dist[w]:
                        dist[w] = nd
                        hsize = _lheap_push(hv, hd, hsize, w, nd)
            out[si] = total if reached == n_core else inf
        return out

    @njit(cache=_NUMBA_CACHE, nogil=True)
    def _dijkstra_closeness_pivot_chunk(
        indptr: np.ndarray,
        indices: np.ndarray,
        weights: np.ndarray,
        pivots: np.ndarray,
        n_nodes: int,
    ) -> np.ndarray:
        col_sums = np.zeros(n_nodes, dtype=np.float64)
        dist = np.empty(n_nodes, dtype=np.float64)
        hcap = len(indices) + n_nodes + 16
        hv = np.empty(hcap, dtype=np.int32)
        hd = np.empty(hcap, dtype=np.float64)
        inf = np.inf

        for si in range(len(pivots)):
            s = int(pivots[si])
            dist.fill(inf)
            dist[s] = 0.0
            hv[0] = s
            hd[0] = 0.0
            hsize = 1
            reached = 0
            while hsize > 0:
                v, d, hsize = _lheap_pop(hv, hd, hsize)
                if d > dist[v]:
                    continue
                col_sums[v] += d
                reached += 1
                start = indptr[v]
                end = indptr[v + 1]
                for k in range(start, end):
                    w = int(indices[k])
                    nd = d + weights[k]
                    if nd < dist[w]:
                        dist[w] = nd
                        hsize = _lheap_push(hv, hd, hsize, w, nd)
            if reached < n_nodes:
                for v in range(n_nodes):
                    if dist[v] == inf:
                        col_sums[v] = inf
        return col_sums

    # ------------------------------------------------------------------
    # KERNEL 3: Automated CBD Anchor Dijkstra Pass (pivots + exact + stability)
    # ------------------------------------------------------------------
    @njit(cache=_NUMBA_CACHE, nogil=True)
    def _anchor_dijkstra_chunk(
        indptr: np.ndarray,
        indices: np.ndarray,
        weights: np.ndarray,
        sources: np.ndarray,
        source_is_base: np.ndarray,
        eligible_mask: np.ndarray,
        case_inside: np.ndarray,
        n_nodes: int,
        want_pivot_accum: bool,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        n_src = len(sources)
        n_cases = case_inside.shape[1]
        elig_sums = np.empty(n_src, dtype=np.float64)
        case_rows = np.zeros((n_src, n_cases), dtype=np.float64)
        pivot_sum = np.zeros(n_nodes, dtype=np.float64) if want_pivot_accum else np.empty(0, dtype=np.float64)
        case_pivot_sum = (
            np.zeros((n_nodes, n_cases), dtype=np.float64)
            if (want_pivot_accum and n_cases > 0)
            else np.empty((0, 0), dtype=np.float64)
        )
        case_outer_sum = (
            np.zeros((n_nodes, n_cases), dtype=np.float64)
            if (want_pivot_accum and n_cases > 0)
            else np.empty((0, 0), dtype=np.float64)
        )

        dist = np.empty(n_nodes, dtype=np.float64)
        hcap = len(indices) + n_nodes + 16
        hv = np.empty(hcap, dtype=np.int32)
        hd = np.empty(hcap, dtype=np.float64)
        inf = np.inf

        for si in range(n_src):
            s = int(sources[si])
            is_base = bool(source_is_base[si])
            dist.fill(inf)
            dist[s] = 0.0
            hv[0] = s
            hd[0] = 0.0
            hsize = 1

            esum = 0.0
            while hsize > 0:
                v, d, hsize = _lheap_pop(hv, hd, hsize)
                if d > dist[v]:
                    continue
                if eligible_mask[v]:
                    esum += d
                if n_cases > 0:
                    for c in range(n_cases):
                        if case_inside[v, c]:
                            case_rows[si, c] += d
                if want_pivot_accum:
                    if is_base:
                        pivot_sum[v] += d
                        if n_cases > 0:
                            for c in range(n_cases):
                                if case_inside[s, c]:
                                    case_pivot_sum[v, c] += d
                    elif n_cases > 0:
                        for c in range(n_cases):
                            if case_inside[s, c]:
                                case_outer_sum[v, c] += d
                start = indptr[v]
                end = indptr[v + 1]
                for k in range(start, end):
                    w = int(indices[k])
                    nd = d + weights[k]
                    if nd < dist[w]:
                        dist[w] = nd
                        hsize = _lheap_push(hv, hd, hsize, w, nd)
            elig_sums[si] = esum
        return elig_sums, case_rows, pivot_sum, case_pivot_sum, case_outer_sum

    # ------------------------------------------------------------------
    # KERNEL 3b: Exact 2-Core Peeled CBD Anchor Dijkstra (0% error, ~2-4x faster)
    # ------------------------------------------------------------------
    @njit(cache=_NUMBA_CACHE, nogil=True)
    def _peel_anchor_graph(
        indptr: np.ndarray,
        indices: np.ndarray,
        weights: np.ndarray,
        n_nodes: int,
    ) -> Tuple[
        np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray,
        np.ndarray, np.ndarray, np.ndarray, np.ndarray, int,
    ]:
        """Peel degree-1 trees onto 2-core for exact anchor distance sums.

        Returns ``(c_indptr, c_indices, c_weights, core_orig, orig_to_core,
        node_core, peel_u, peel_p, peel_w, n_peel)``.
        """
        deg = np.empty(n_nodes, dtype=np.int32)
        queue = np.empty(n_nodes, dtype=np.int32)
        q_tail = 0
        for u in range(n_nodes):
            d = int(indptr[u + 1] - indptr[u])
            deg[u] = d
            if d == 1:
                queue[q_tail] = u
                q_tail += 1

        removed = np.zeros(n_nodes, dtype=np.uint8)
        peel_u = np.empty(n_nodes, dtype=np.int32)
        peel_p = np.empty(n_nodes, dtype=np.int32)
        peel_w = np.empty(n_nodes, dtype=np.float64)
        n_peel = 0

        q_head = 0
        while q_head < q_tail:
            u = int(queue[q_head])
            q_head += 1
            if removed[u] or deg[u] != 1:
                continue
            p = -1
            w_up = 0.0
            for k in range(indptr[u], indptr[u + 1]):
                nb = int(indices[k])
                if not removed[nb]:
                    p = nb
                    w_up = weights[k]
                    break
            if p < 0:
                continue
            removed[u] = 1
            deg[u] = 0
            deg[p] -= 1
            peel_u[n_peel] = u
            peel_p[n_peel] = p
            peel_w[n_peel] = w_up
            n_peel += 1
            if deg[p] == 1:
                queue[q_tail] = p
                q_tail += 1

        orig_to_core = np.full(n_nodes, -1, dtype=np.int32)
        n_core = 0
        for u in range(n_nodes):
            if not removed[u]:
                orig_to_core[u] = n_core
                n_core += 1

        core_orig = np.empty(n_core, dtype=np.int32)
        c_indptr = np.empty(n_core + 1, dtype=np.int32)
        c_indptr[0] = 0
        m_core = 0
        for u in range(n_nodes):
            cu = int(orig_to_core[u])
            if cu >= 0:
                core_orig[cu] = u
                for k in range(indptr[u], indptr[u + 1]):
                    if orig_to_core[indices[k]] >= 0:
                        m_core += 1
                c_indptr[cu + 1] = m_core

        c_indices = np.empty(m_core, dtype=np.int32)
        c_weights = np.empty(m_core, dtype=np.float64)
        pos = 0
        for cu in range(n_core):
            u = int(core_orig[cu])
            for k in range(indptr[u], indptr[u + 1]):
                cv = int(orig_to_core[indices[k]])
                if cv >= 0:
                    c_indices[pos] = cv
                    c_weights[pos] = weights[k]
                    pos += 1

        node_core = orig_to_core.copy()
        for k in range(n_peel - 1, -1, -1):
            node_core[peel_u[k]] = node_core[peel_p[k]]

        return (
            c_indptr, c_indices, c_weights, core_orig, orig_to_core,
            node_core, peel_u, peel_p, peel_w, n_peel,
        )

    @njit(cache=_NUMBA_CACHE, nogil=True)
    def _aggregate_tree_1d(
        indicator: np.ndarray,
        core_orig: np.ndarray,
        peel_u: np.ndarray,
        peel_p: np.ndarray,
        peel_w: np.ndarray,
        n_peel: int,
    ) -> Tuple[np.ndarray, np.ndarray, float, float]:
        """Fold a 1D per-node weight array up the peeled trees onto the 2-core."""
        n = len(indicator)
        n_core = len(core_orig)
        sub = indicator.astype(np.float64).copy()
        td = np.zeros(n, dtype=np.float64)
        for k in range(n_peel):
            u = int(peel_u[k])
            p = int(peel_p[k])
            su = sub[u]
            sub[p] += su
            td[p] += td[u] + su * peel_w[k]
        core_cnt = np.empty(n_core, dtype=np.float64)
        total_cnt = 0.0
        total_td = 0.0
        for cu in range(n_core):
            orig = int(core_orig[cu])
            c = sub[orig]
            core_cnt[cu] = c
            total_cnt += c
            total_td += td[orig]
        return core_cnt, sub, total_cnt, total_td

    @njit(cache=_NUMBA_CACHE, nogil=True)
    def _aggregate_tree_2d(
        indicator: np.ndarray,
        core_orig: np.ndarray,
        peel_u: np.ndarray,
        peel_p: np.ndarray,
        peel_w: np.ndarray,
        n_peel: int,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """Fold a 2D ``(N, C)`` per-node weight array up the peeled trees onto the 2-core."""
        n, n_c = indicator.shape
        n_core = len(core_orig)
        sub = indicator.astype(np.float64).copy()
        td = np.zeros((n, n_c), dtype=np.float64)
        for k in range(n_peel):
            u = int(peel_u[k])
            p = int(peel_p[k])
            w = peel_w[k]
            for c in range(n_c):
                su = sub[u, c]
                if su != 0.0:
                    sub[p, c] += su
                    td[p, c] += td[u, c] + su * w
                elif td[u, c] != 0.0:
                    td[p, c] += td[u, c]
        core_cnt = np.empty((n_core, n_c), dtype=np.float64)
        total_cnt = np.zeros(n_c, dtype=np.float64)
        total_td = np.zeros(n_c, dtype=np.float64)
        for cu in range(n_core):
            orig = int(core_orig[cu])
            for c in range(n_c):
                val = sub[orig, c]
                core_cnt[cu, c] = val
                total_cnt[c] += val
                total_td[c] += td[orig, c]
        return core_cnt, sub, total_cnt, total_td

    @njit(cache=_NUMBA_CACHE, nogil=True)
    def _compute_offsets_1d(
        sub: np.ndarray,
        total_cnt: float,
        peel_u: np.ndarray,
        peel_p: np.ndarray,
        peel_w: np.ndarray,
        n_peel: int,
    ) -> np.ndarray:
        """O(N) exact ``S(u) - S(core_root(u))`` offset for every node."""
        off = np.zeros(len(sub), dtype=np.float64)
        for k in range(n_peel - 1, -1, -1):
            u = int(peel_u[k])
            p = int(peel_p[k])
            off[u] = off[p] + (total_cnt - 2.0 * sub[u]) * peel_w[k]
        return off

    @njit(cache=_NUMBA_CACHE, nogil=True)
    def _compute_offsets_2d(
        sub: np.ndarray,
        total_cnt: np.ndarray,
        peel_u: np.ndarray,
        peel_p: np.ndarray,
        peel_w: np.ndarray,
        n_peel: int,
    ) -> np.ndarray:
        """O(N * C) exact ``S_c(u) - S_c(core_root(u))`` offsets for every node and case."""
        n, n_c = sub.shape
        off = np.zeros((n, n_c), dtype=np.float64)
        for k in range(n_peel - 1, -1, -1):
            u = int(peel_u[k])
            p = int(peel_p[k])
            w = peel_w[k]
            for c in range(n_c):
                off[u, c] = off[p, c] + (total_cnt[c] - 2.0 * sub[u, c]) * w
        return off

    @njit(cache=_NUMBA_CACHE, nogil=True)
    def _anchor_core_dijkstra_chunk(
        c_indptr: np.ndarray,
        c_indices: np.ndarray,
        c_weights: np.ndarray,
        core_sources: np.ndarray,
        core_elig_cnt: np.ndarray,
        core_case_cnt: np.ndarray,
        base_core_cnt: np.ndarray,
        case_base_core_cnt: np.ndarray,
        case_outer_core_cnt: np.ndarray,
        n_core: int,
        want_pivot_accum: bool,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, int]:
        """Exact Dijkstra over the 2-core for CBD anchor evaluation & pivot accumulation."""
        n_src = len(core_sources)
        n_cases = core_case_cnt.shape[1]
        elig_sums = np.empty(n_src, dtype=np.float64)
        case_rows = np.zeros((n_src, n_cases), dtype=np.float64)
        core_piv_sum = np.zeros(n_core, dtype=np.float64) if want_pivot_accum else np.empty(0, dtype=np.float64)
        core_cp_sum = (
            np.zeros((n_core, n_cases), dtype=np.float64)
            if (want_pivot_accum and n_cases > 0)
            else np.empty((0, 0), dtype=np.float64)
        )
        core_co_sum = (
            np.zeros((n_core, n_cases), dtype=np.float64)
            if (want_pivot_accum and n_cases > 0)
            else np.empty((0, 0), dtype=np.float64)
        )

        dist = np.empty(n_core, dtype=np.float64)
        hcap = len(c_indices) + n_core + 16
        hv = np.empty(hcap, dtype=np.int32)
        hd = np.empty(hcap, dtype=np.float64)
        inf = np.inf
        all_connected = 1

        # Precompute non-zero bitmask per core node for cases so zero-count nodes skip case loop
        case_nonzero = np.zeros(n_core, dtype=np.uint8)
        if n_cases > 0:
            for v in range(n_core):
                for c in range(n_cases):
                    if core_case_cnt[v, c] != 0.0:
                        case_nonzero[v] = 1
                        break

        for si in range(n_src):
            s = int(core_sources[si])
            dist.fill(inf)
            dist[s] = 0.0
            hv[0] = s
            hd[0] = 0.0
            hsize = 1

            esum = 0.0
            reached = 0
            bs = base_core_cnt[s] if want_pivot_accum else 0.0
            has_bs = bs != 0.0
            has_cb = False
            has_co = False
            if want_pivot_accum and n_cases > 0:
                for c in range(n_cases):
                    if case_base_core_cnt[s, c] != 0.0:
                        has_cb = True
                    if case_outer_core_cnt[s, c] != 0.0:
                        has_co = True

            while hsize > 0:
                v, d, hsize = _lheap_pop(hv, hd, hsize)
                if d > dist[v]:
                    continue
                reached += 1
                ec = core_elig_cnt[v]
                if ec != 0.0:
                    esum += ec * d
                if n_cases > 0 and case_nonzero[v]:
                    for c in range(n_cases):
                        cc = core_case_cnt[v, c]
                        if cc != 0.0:
                            case_rows[si, c] += cc * d
                if want_pivot_accum:
                    if has_bs:
                        core_piv_sum[v] += bs * d
                    if has_cb:
                        for c in range(n_cases):
                            cbc = case_base_core_cnt[s, c]
                            if cbc != 0.0:
                                core_cp_sum[v, c] += cbc * d
                    if has_co:
                        for c in range(n_cases):
                            coc = case_outer_core_cnt[s, c]
                            if coc != 0.0:
                                core_co_sum[v, c] += coc * d
                start = c_indptr[v]
                end = c_indptr[v + 1]
                for k in range(start, end):
                    w = int(c_indices[k])
                    nd = d + c_weights[k]
                    if nd < dist[w]:
                        dist[w] = nd
                        hsize = _lheap_push(hv, hd, hsize, w, nd)
            if reached != n_core:
                all_connected = 0
            elig_sums[si] = esum

        return elig_sums, case_rows, core_piv_sum, core_cp_sum, core_co_sum, all_connected

    # ------------------------------------------------------------------
    # KERNEL 4: Space Syntax Local Pass — O(|B(r)|) lazy 4-ary heap +
    # single sort per origin + identical-ball deduplication + bit-exact sum!
    # ------------------------------------------------------------------
    @njit(cache=_NUMBA_CACHE, nogil=True)
    def _ss_local_chunk(
        m_indptr: np.ndarray,
        m_indices: np.ndarray,
        m_data: np.ndarray,
        d_indptr: np.ndarray,
        d_indices: np.ndarray,
        d_data: np.ndarray,
        n_seg: int,
        radii: np.ndarray,
        origins: np.ndarray,
        with_choice: bool,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
        n_r = len(radii)
        n_orig = len(origins)
        n_states = 2 * n_seg
        r_max = radii[n_r - 1]

        nc_out = np.zeros((n_r, n_orig), dtype=np.float64)
        td_out = np.zeros((n_r, n_orig), dtype=np.float64)
        ch_out = np.zeros((n_r, n_seg), dtype=np.int64) if with_choice else np.empty((0, 0), dtype=np.int64)

        m_dist = np.empty(n_states, dtype=np.float64)
        m_seen = np.zeros(n_states, dtype=np.int32)
        m_hcap = len(m_indices) + n_states + 16
        m_hv = np.empty(m_hcap, dtype=np.int32)
        m_hd = np.empty(m_hcap, dtype=np.float64)

        seg_seen = np.zeros(n_seg, dtype=np.int32)
        seg_mdist = np.empty(n_seg, dtype=np.float64)
        ball_segs = np.empty(n_seg, dtype=np.int32)
        inside_segs = np.empty(n_seg, dtype=np.int32)
        allowed = np.zeros(n_seg, dtype=np.int32)

        d_dist = np.empty(n_states, dtype=np.float64)
        d_seen = np.zeros(n_states, dtype=np.int32)
        d_pred = np.empty(n_states, dtype=np.int32)
        d_hcap = len(d_indices) + n_states + 16
        d_hv = np.empty(d_hcap, dtype=np.int32)
        d_hd = np.empty(d_hcap, dtype=np.float64)
        d_order = np.empty(n_states, dtype=np.int32)
        sub_w = np.zeros(n_states, dtype=np.int64)
        reached_depths = np.empty(n_seg, dtype=np.float64)

        m_stamp = np.int32(0)
        allow_stamp = np.int32(0)
        d_stamp = np.int32(0)

        for oi in range(n_orig):
            origin = int(origins[oi])
            r0 = origin << 1
            r1 = r0 + 1

            # 1) Metric neighbourhood up to r_max
            m_stamp += np.int32(1)
            m_seen[r0] = m_stamp
            m_seen[r1] = m_stamp
            m_dist[r0] = 0.0
            m_dist[r1] = 0.0
            m_hv[0] = r0
            m_hd[0] = 0.0
            m_hv[1] = r1
            m_hd[1] = 0.0
            hsize = 2

            n_ball = 0
            while hsize > 0:
                u, d, hsize = _lheap_pop(m_hv, m_hd, hsize)
                if d > m_dist[u]:
                    continue
                s = u >> 1
                if seg_seen[s] != m_stamp:
                    seg_seen[s] = m_stamp
                    seg_mdist[s] = d
                    ball_segs[n_ball] = s
                    n_ball += 1
                start = m_indptr[u]
                end = m_indptr[u + 1]
                for k in range(start, end):
                    v = int(m_indices[k])
                    nd = d + m_data[k]
                    if nd <= r_max and (m_seen[v] != m_stamp or nd < m_dist[v]):
                        m_seen[v] = m_stamp
                        m_dist[v] = nd
                        if m_indptr[v] < m_indptr[v + 1]:
                            hsize = _lheap_push(m_hv, m_hd, hsize, v, nd)
                        else:
                            vs = v >> 1
                            if seg_seen[vs] != m_stamp:
                                seg_seen[vs] = m_stamp
                                seg_mdist[vs] = nd
                                ball_segs[n_ball] = vs
                                n_ball += 1
                            elif nd < seg_mdist[vs]:
                                seg_mdist[vs] = nd

            # Sort ball_segs ONCE in ascending segment order so every radius subset is pre-sorted
            if n_ball > 1:
                ball_segs[:n_ball].sort()

            prev_n_in = -1
            n_pop = 0

            # 2) For each requested radius r (ascending)
            for ri in range(n_r):
                r = radii[ri]
                if ri == n_r - 1:
                    n_in = n_ball
                    nc_out[ri, oi] = float(n_in)
                    if n_in < 2:
                        continue
                    if n_in == prev_n_in:
                        td_out[ri, oi] = td_out[ri - 1, oi]
                        if not with_choice:
                            continue
                        # Reuse d_dist / d_pred / d_order from ri - 1
                        for ii in range(n_in):
                            s = int(ball_segs[ii])
                            if s == origin:
                                continue
                            s0 = s << 1
                            s1 = s0 + 1
                            has0 = d_seen[s0] == d_stamp
                            has1 = d_seen[s1] == d_stamp
                            if has0 and has1:
                                rep_state = s0 if d_dist[s0] <= d_dist[s1] else s1
                            elif has0:
                                rep_state = s0
                            elif has1:
                                rep_state = s1
                            else:
                                continue
                            if d_indptr[rep_state] < d_indptr[rep_state + 1]:
                                sub_w[rep_state] += 1
                            else:
                                p = int(d_pred[rep_state])
                                if p >= 0:
                                    sub_w[p] += 1
                                    ps = p >> 1
                                    if ps != origin:
                                        ch_out[ri, ps] += 1
                        for j in range(n_pop - 1, -1, -1):
                            v = int(d_order[j])
                            w = sub_w[v]
                            sub_w[v] = 0
                            p = int(d_pred[v])
                            if p >= 0:
                                sub_w[p] += w
                                ps = p >> 1
                                if ps != origin:
                                    ch_out[ri, ps] += w
                        continue
                    allow_stamp += np.int32(1)
                    for bi in range(n_ball):
                        s = int(ball_segs[bi])
                        inside_segs[bi] = s
                        allowed[s] = allow_stamp
                else:
                    n_in = 0
                    allow_stamp += np.int32(1)
                    for bi in range(n_ball):
                        s = int(ball_segs[bi])
                        if seg_mdist[s] <= r:
                            inside_segs[n_in] = s
                            allowed[s] = allow_stamp
                            n_in += 1
                    nc_out[ri, oi] = float(n_in)
                    if n_in < 2:
                        continue
                    if n_in == prev_n_in:
                        td_out[ri, oi] = td_out[ri - 1, oi]
                        if not with_choice:
                            continue
                        for ii in range(n_in):
                            s = int(inside_segs[ii])
                            if s == origin:
                                continue
                            s0 = s << 1
                            s1 = s0 + 1
                            has0 = d_seen[s0] == d_stamp
                            has1 = d_seen[s1] == d_stamp
                            if has0 and has1:
                                rep_state = s0 if d_dist[s0] <= d_dist[s1] else s1
                            elif has0:
                                rep_state = s0
                            elif has1:
                                rep_state = s1
                            else:
                                continue
                            if d_indptr[rep_state] < d_indptr[rep_state + 1]:
                                sub_w[rep_state] += 1
                            else:
                                p = int(d_pred[rep_state])
                                if p >= 0:
                                    sub_w[p] += 1
                                    ps = p >> 1
                                    if ps != origin:
                                        ch_out[ri, ps] += 1
                        for j in range(n_pop - 1, -1, -1):
                            v = int(d_order[j])
                            w = sub_w[v]
                            sub_w[v] = 0
                            p = int(d_pred[v])
                            if p >= 0:
                                sub_w[p] += w
                                ps = p >> 1
                                if ps != origin:
                                    ch_out[ri, ps] += w
                        continue

                prev_n_in = n_in
                d_stamp += np.int32(1)
                d_seen[r0] = d_stamp
                d_seen[r1] = d_stamp
                d_dist[r0] = 0.0
                d_dist[r1] = 0.0
                d_pred[r0] = -1
                d_pred[r1] = -1
                d_hv[0] = r0
                d_hd[0] = 0.0
                d_hv[1] = r1
                d_hd[1] = 0.0
                dhsize = 2

                n_pop = 0
                while dhsize > 0:
                    u, d, dhsize = _lheap_pop(d_hv, d_hd, dhsize)
                    if d > d_dist[u]:
                        continue
                    d_order[n_pop] = u
                    n_pop += 1
                    start = d_indptr[u]
                    end = d_indptr[u + 1]
                    for k in range(start, end):
                        v = int(d_indices[k])
                        if allowed[v >> 1] != allow_stamp:
                            continue
                        nd = d + d_data[k]
                        if d_seen[v] != d_stamp or nd < d_dist[v]:
                            d_seen[v] = d_stamp
                            d_dist[v] = nd
                            d_pred[v] = u
                            if d_indptr[v] < d_indptr[v + 1]:
                                dhsize = _lheap_push(d_hv, d_hd, dhsize, v, nd)

                n_reached = 0
                for ii in range(n_in):
                    s = int(inside_segs[ii])
                    s0 = s << 1
                    s1 = s0 + 1
                    has0 = d_seen[s0] == d_stamp
                    has1 = d_seen[s1] == d_stamp
                    if has0 and has1:
                        d0 = d_dist[s0]
                        d1 = d_dist[s1]
                        if d0 <= d1:
                            reached_depths[n_reached] = d0
                            rep_state = s0
                        else:
                            reached_depths[n_reached] = d1
                            rep_state = s1
                        n_reached += 1
                        if with_choice and s != origin:
                            if d_indptr[rep_state] < d_indptr[rep_state + 1]:
                                sub_w[rep_state] += 1
                            else:
                                p = int(d_pred[rep_state])
                                if p >= 0:
                                    sub_w[p] += 1
                                    ps = p >> 1
                                    if ps != origin:
                                        ch_out[ri, ps] += 1
                    elif has0:
                        reached_depths[n_reached] = d_dist[s0]
                        n_reached += 1
                        if with_choice and s != origin:
                            if d_indptr[s0] < d_indptr[s0 + 1]:
                                sub_w[s0] += 1
                            else:
                                p = int(d_pred[s0])
                                if p >= 0:
                                    sub_w[p] += 1
                                    ps = p >> 1
                                    if ps != origin:
                                        ch_out[ri, ps] += 1
                    elif has1:
                        reached_depths[n_reached] = d_dist[s1]
                        n_reached += 1
                        if with_choice and s != origin:
                            if d_indptr[s1] < d_indptr[s1 + 1]:
                                sub_w[s1] += 1
                            else:
                                p = int(d_pred[s1])
                                if p >= 0:
                                    sub_w[p] += 1
                                    ps = p >> 1
                                    if ps != origin:
                                        ch_out[ri, ps] += 1

                td_out[ri, oi] = _np_pairwise_sum(reached_depths, 0, n_reached)

                if with_choice:
                    for j in range(n_pop - 1, -1, -1):
                        v = int(d_order[j])
                        w = sub_w[v]
                        sub_w[v] = 0
                        p = int(d_pred[v])
                        if p >= 0:
                            sub_w[p] += w
                            ps = p >> 1
                            if ps != origin:
                                ch_out[ri, ps] += w

        return nc_out, td_out, ch_out

    # ------------------------------------------------------------------
    # KERNEL 4b: Space Syntax Local Metric Single-Pass (1 Dijkstra for ALL radii!)
    # Exact because all metric edge weights > 0 => every prefix of a <= r
    # shortest path lies strictly inside the r-ball.
    # ------------------------------------------------------------------
    @njit(cache=_NUMBA_CACHE, nogil=True)
    def _ss_local_metric_chunk(
        m_indptr: np.ndarray,
        m_indices: np.ndarray,
        m_data: np.ndarray,
        n_seg: int,
        radii: np.ndarray,
        origins: np.ndarray,
        with_choice: bool,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
        n_r = len(radii)
        n_orig = len(origins)
        n_states = 2 * n_seg
        r_max = radii[n_r - 1]

        nc_out = np.zeros((n_r, n_orig), dtype=np.float64)
        td_out = np.zeros((n_r, n_orig), dtype=np.float64)
        ch_out = np.zeros((n_r, n_seg), dtype=np.int64) if with_choice else np.empty((0, 0), dtype=np.int64)

        d_dist = np.empty(n_states, dtype=np.float64)
        d_seen = np.zeros(n_states, dtype=np.int32)
        d_pred = np.empty(n_states, dtype=np.int32)
        d_hcap = len(m_indices) + n_states + 16
        d_hv = np.empty(d_hcap, dtype=np.int32)
        d_hd = np.empty(d_hcap, dtype=np.float64)
        d_order = np.empty(n_states, dtype=np.int32)
        d_order_dist = np.empty(n_states, dtype=np.float64)
        sub_w = np.zeros(n_states, dtype=np.int64)

        seg_seen = np.zeros(n_seg, dtype=np.int32)
        seg_mdist = np.empty(n_seg, dtype=np.float64)
        ball_segs = np.empty(n_seg, dtype=np.int32)
        reached_depths = np.empty(n_seg, dtype=np.float64)

        stamp = np.int32(0)

        for oi in range(n_orig):
            origin = int(origins[oi])
            r0 = origin << 1
            r1 = r0 + 1

            stamp += np.int32(1)
            d_seen[r0] = stamp
            d_seen[r1] = stamp
            d_dist[r0] = 0.0
            d_dist[r1] = 0.0
            d_pred[r0] = -1
            d_pred[r1] = -1
            d_hv[0] = r0
            d_hd[0] = 0.0
            d_hv[1] = r1
            d_hd[1] = 0.0
            hsize = 2

            n_ball = 0
            n_pop = 0
            while hsize > 0:
                u, d, hsize = _lheap_pop(d_hv, d_hd, hsize)
                if d > d_dist[u]:
                    continue
                d_order[n_pop] = u
                d_order_dist[n_pop] = d
                n_pop += 1
                s = u >> 1
                if seg_seen[s] != stamp:
                    seg_seen[s] = stamp
                    seg_mdist[s] = d
                    ball_segs[n_ball] = s
                    n_ball += 1
                start = m_indptr[u]
                end = m_indptr[u + 1]
                for k in range(start, end):
                    v = int(m_indices[k])
                    nd = d + m_data[k]
                    if nd <= r_max and (d_seen[v] != stamp or nd < d_dist[v]):
                        d_seen[v] = stamp
                        d_dist[v] = nd
                        d_pred[v] = u
                        if m_indptr[v] < m_indptr[v + 1]:
                            hsize = _lheap_push(d_hv, d_hd, hsize, v, nd)
                        else:
                            vs = v >> 1
                            if seg_seen[vs] != stamp:
                                seg_seen[vs] = stamp
                                seg_mdist[vs] = nd
                                ball_segs[n_ball] = vs
                                n_ball += 1
                            elif nd < seg_mdist[vs]:
                                seg_mdist[vs] = nd

            if n_ball > 1:
                ball_segs[:n_ball].sort()

            pop_limit = 0
            for ri in range(n_r):
                r = radii[ri]
                while pop_limit < n_pop and d_order_dist[pop_limit] <= r:
                    pop_limit += 1

                n_in = 0
                if ri == n_r - 1:
                    n_in = n_ball
                    nc_out[ri, oi] = float(n_in)
                    if n_in < 2:
                        continue
                    for bi in range(n_ball):
                        s = int(ball_segs[bi])
                        s0 = s << 1
                        s1 = s0 + 1
                        has0 = d_seen[s0] == stamp
                        has1 = d_seen[s1] == stamp
                        if has0 and has1:
                            d0 = d_dist[s0]
                            d1 = d_dist[s1]
                            if d0 <= d1:
                                reached_depths[bi] = d0
                                rep_state = s0
                            else:
                                reached_depths[bi] = d1
                                rep_state = s1
                        elif has0:
                            reached_depths[bi] = d_dist[s0]
                            rep_state = s0
                        else:
                            reached_depths[bi] = d_dist[s1]
                            rep_state = s1
                        if with_choice and s != origin:
                            if m_indptr[rep_state] < m_indptr[rep_state + 1]:
                                sub_w[rep_state] += 1
                            else:
                                p = int(d_pred[rep_state])
                                if p >= 0:
                                    sub_w[p] += 1
                                    ps = p >> 1
                                    if ps != origin:
                                        ch_out[ri, ps] += 1
                else:
                    for bi in range(n_ball):
                        s = int(ball_segs[bi])
                        if seg_mdist[s] <= r:
                            s0 = s << 1
                            s1 = s0 + 1
                            has0 = d_seen[s0] == stamp and d_dist[s0] <= r
                            has1 = d_seen[s1] == stamp and d_dist[s1] <= r
                            if has0 and has1:
                                d0 = d_dist[s0]
                                d1 = d_dist[s1]
                                if d0 <= d1:
                                    reached_depths[n_in] = d0
                                    rep_state = s0
                                else:
                                    reached_depths[n_in] = d1
                                    rep_state = s1
                            elif has0:
                                reached_depths[n_in] = d_dist[s0]
                                rep_state = s0
                            else:
                                reached_depths[n_in] = d_dist[s1]
                                rep_state = s1
                            n_in += 1
                            if with_choice and s != origin:
                                if m_indptr[rep_state] < m_indptr[rep_state + 1]:
                                    sub_w[rep_state] += 1
                                else:
                                    p = int(d_pred[rep_state])
                                    if p >= 0:
                                        sub_w[p] += 1
                                        ps = p >> 1
                                        if ps != origin:
                                            ch_out[ri, ps] += 1
                    nc_out[ri, oi] = float(n_in)
                    if n_in < 2:
                        if with_choice:
                            for j in range(pop_limit):
                                sub_w[d_order[j]] = 0
                        continue

                td_out[ri, oi] = _np_pairwise_sum(reached_depths, 0, n_in)

                if with_choice:
                    for j in range(pop_limit - 1, -1, -1):
                        v = int(d_order[j])
                        w = sub_w[v]
                        sub_w[v] = 0
                        p = int(d_pred[v])
                        if p >= 0:
                            sub_w[p] += w
                            ps = p >> 1
                            if ps != origin:
                                ch_out[ri, ps] += w

        return nc_out, td_out, ch_out

    # ------------------------------------------------------------------
    # KERNEL 5: Space Syntax Global Pass — lazy 4-ary heap + skip deg0 states +
    # pre-sorted component members (ZERO per-origin sort!) + bit-exact pairwise sum
    # ------------------------------------------------------------------
    @njit(cache=_NUMBA_CACHE, nogil=True)
    def _ss_global_chunk(
        d_indptr: np.ndarray,
        d_indices: np.ndarray,
        d_data: np.ndarray,
        n_seg: int,
        members: np.ndarray,
        origins: np.ndarray,
        exact_mode: bool,
        scale: float,
        with_choice: bool,
    ) -> Tuple[np.ndarray, np.ndarray]:
        n_orig = len(origins)
        n_mem = len(members)
        n_states = 2 * n_seg
        all_segs = n_mem == n_seg

        td_exact = np.zeros(n_orig, dtype=np.float64) if exact_mode else np.empty(0, dtype=np.float64)
        td_pivot = np.zeros(n_seg, dtype=np.float64) if not exact_mode else np.empty(0, dtype=np.float64)
        ch_int = np.zeros(n_seg, dtype=np.int64) if (with_choice and exact_mode) else np.empty(0, dtype=np.int64)
        ch_flt = np.zeros(n_seg, dtype=np.float64) if (with_choice and not exact_mode) else np.empty(0, dtype=np.float64)

        d_dist = np.empty(n_states, dtype=np.float64)
        d_pred = np.empty(n_states, dtype=np.int32)
        d_hcap = len(d_indices) + n_states + 16
        d_hv = np.empty(d_hcap, dtype=np.int32)
        d_hd = np.empty(d_hcap, dtype=np.float64)
        d_order = np.empty(n_states, dtype=np.int32)
        sub_w = np.zeros(n_states, dtype=np.int64)
        reached_depths = np.empty(n_mem, dtype=np.float64)
        inf = np.inf

        # Track touched states for small components so reset is O(|visited|) and safe
        small_comp = n_mem * 4 < n_seg
        touched = np.empty(n_states, dtype=np.int32) if small_comp else np.empty(0, dtype=np.int32)
        n_touched = 0
        if small_comp:
            d_dist.fill(inf)

        for oi in range(n_orig):
            origin = int(origins[oi])
            r0 = origin << 1
            r1 = r0 + 1

            if small_comp:
                for ti in range(n_touched):
                    d_dist[touched[ti]] = inf
                n_touched = 0
                touched[0] = r0
                touched[1] = r1
                n_touched = 2
            else:
                d_dist.fill(inf)

            d_dist[r0] = 0.0
            d_dist[r1] = 0.0
            d_pred[r0] = -1
            d_pred[r1] = -1
            d_hv[0] = r0
            d_hd[0] = 0.0
            d_hv[1] = r1
            d_hd[1] = 0.0
            dhsize = 2

            n_pop = 0
            if with_choice:
                while dhsize > 0:
                    u, d, dhsize = _lheap_pop(d_hv, d_hd, dhsize)
                    if d > d_dist[u]:
                        continue
                    d_order[n_pop] = u
                    n_pop += 1
                    start = d_indptr[u]
                    end = d_indptr[u + 1]
                    for k in range(start, end):
                        v = int(d_indices[k])
                        nd = d + d_data[k]
                        old_dv = d_dist[v]
                        if nd < old_dv:
                            if small_comp and old_dv == inf:
                                touched[n_touched] = v
                                n_touched += 1
                            d_dist[v] = nd
                            d_pred[v] = u
                            if d_indptr[v] < d_indptr[v + 1]:
                                dhsize = _lheap_push(d_hv, d_hd, dhsize, v, nd)
            else:
                while dhsize > 0:
                    u, d, dhsize = _lheap_pop(d_hv, d_hd, dhsize)
                    if d > d_dist[u]:
                        continue
                    start = d_indptr[u]
                    end = d_indptr[u + 1]
                    for k in range(start, end):
                        v = int(d_indices[k])
                        nd = d + d_data[k]
                        old_dv = d_dist[v]
                        if nd < old_dv:
                            if small_comp and old_dv == inf:
                                touched[n_touched] = v
                                n_touched += 1
                            d_dist[v] = nd
                            if d_indptr[v] < d_indptr[v + 1]:
                                dhsize = _lheap_push(d_hv, d_hd, dhsize, v, nd)

            if exact_mode:
                n_r = 0
                for mi in range(n_mem):
                    s = mi if all_segs else int(members[mi])
                    s0 = s << 1
                    s1 = s0 + 1
                    d0 = d_dist[s0]
                    d1 = d_dist[s1]
                    if d0 <= d1:
                        best_d = d0
                        rep_state = s0
                    else:
                        best_d = d1
                        rep_state = s1
                    if best_d < inf:
                        reached_depths[n_r] = best_d
                        n_r += 1
                        if with_choice and s != origin:
                            if d_indptr[rep_state] < d_indptr[rep_state + 1]:
                                sub_w[rep_state] += 1
                            else:
                                p = int(d_pred[rep_state])
                                if p >= 0:
                                    sub_w[p] += 1
                                    ps = p >> 1
                                    if ps != origin:
                                        ch_int[ps] += 1
                td_exact[oi] = _np_pairwise_sum(reached_depths, 0, n_r)
                if with_choice:
                    for j in range(n_pop - 1, -1, -1):
                        v = int(d_order[j])
                        w = sub_w[v]
                        sub_w[v] = 0
                        p = int(d_pred[v])
                        if p >= 0:
                            sub_w[p] += w
                            ps = p >> 1
                            if ps != origin:
                                ch_int[ps] += w
            else:
                for mi in range(n_mem):
                    s = mi if all_segs else int(members[mi])
                    s0 = s << 1
                    s1 = s0 + 1
                    d0 = d_dist[s0]
                    d1 = d_dist[s1]
                    if d0 <= d1:
                        best_d = d0
                        rep_state = s0
                    else:
                        best_d = d1
                        rep_state = s1
                    if best_d < inf:
                        td_pivot[s] += scale * best_d
                        if with_choice and s != origin:
                            if d_indptr[rep_state] < d_indptr[rep_state + 1]:
                                sub_w[rep_state] += 1
                            else:
                                p = int(d_pred[rep_state])
                                if p >= 0:
                                    sub_w[p] += 1
                                    ps = p >> 1
                                    if ps != origin:
                                        ch_flt[ps] += scale
                if with_choice:
                    for j in range(n_pop - 1, -1, -1):
                        v = int(d_order[j])
                        w = sub_w[v]
                        sub_w[v] = 0
                        p = int(d_pred[v])
                        if p >= 0:
                            sub_w[p] += w
                            ps = p >> 1
                            if ps != origin:
                                ch_flt[ps] += scale * float(w)

        if exact_mode:
            return td_exact, ch_int.astype(np.float64)
        return td_pivot, ch_flt

    # ------------------------------------------------------------------
    # KERNEL 6: O(N) Subtree Sums (for direct callers of _subtree_sums)
    # ------------------------------------------------------------------
    @njit(cache=_NUMBA_CACHE, nogil=True)
    def subtree_sums_numba(pred: np.ndarray, weights: np.ndarray) -> np.ndarray:
        n = len(pred)
        total = weights.astype(np.float64).copy()
        indeg = np.zeros(n, dtype=np.int32)
        for v in range(n):
            p = int(pred[v])
            if 0 <= p < n:
                indeg[p] += 1
        queue = np.empty(n, dtype=np.int32)
        head = 0
        tail = 0
        for v in range(n):
            if indeg[v] == 0:
                queue[tail] = v
                tail += 1
        while head < tail:
            v = int(queue[head])
            head += 1
            p = int(pred[v])
            if 0 <= p < n:
                total[p] += total[v]
                indeg[p] -= 1
                if indeg[p] == 0:
                    queue[tail] = p
                    tail += 1
        return total

    # ------------------------------------------------------------------
    # KERNEL 7: Space Syntax Geometry Assembly & Polyline Stats
    # ------------------------------------------------------------------
    @njit(cache=_NUMBA_CACHE, nogil=True)
    def _dp_simplify_indices(
        xy: np.ndarray,
        start: int,
        end: int,
        tol2: float,
        keep: np.ndarray,
        stack_lo: np.ndarray,
        stack_hi: np.ndarray,
    ) -> None:
        keep[start] = 1
        keep[end] = 1
        if end - start <= 1:
            return
        sp = 0
        stack_lo[sp] = start
        stack_hi[sp] = end
        sp += 1
        while sp > 0:
            sp -= 1
            lo = int(stack_lo[sp])
            hi = int(stack_hi[sp])
            ax = xy[lo, 0]
            ay = xy[lo, 1]
            dx = xy[hi, 0] - ax
            dy = xy[hi, 1] - ay
            len2 = dx * dx + dy * dy
            best_d2 = -1.0
            best_i = -1
            if len2 == 0.0:
                for i in range(lo + 1, hi):
                    px = xy[i, 0] - ax
                    py = xy[i, 1] - ay
                    d2 = px * px + py * py
                    if d2 > best_d2:
                        best_d2 = d2
                        best_i = i
            else:
                inv_len2 = 1.0 / len2
                for i in range(lo + 1, hi):
                    px = xy[i, 0] - ax
                    py = xy[i, 1] - ay
                    t = (px * dx + py * dy) * inv_len2
                    if t <= 0.0:
                        d2 = px * px + py * py
                    elif t >= 1.0:
                        qx = xy[i, 0] - xy[hi, 0]
                        qy = xy[i, 1] - xy[hi, 1]
                        d2 = qx * qx + qy * qy
                    else:
                        cx = px - t * dx
                        cy = py - t * dy
                        d2 = cx * cx + cy * cy
                    if d2 > best_d2:
                        best_d2 = d2
                        best_i = i
            if best_d2 > tol2 and best_i > lo:
                keep[best_i] = 1
                if best_i - lo > 1:
                    stack_lo[sp] = lo
                    stack_hi[sp] = best_i
                    sp += 1
                if hi - best_i > 1:
                    stack_lo[sp] = best_i
                    stack_hi[sp] = hi
                    sp += 1

    @njit(cache=_NUMBA_CACHE, nogil=True)
    def polyline_batch_stats_numba(
        all_xy: np.ndarray,
        all_ll: np.ndarray,
        offsets: np.ndarray,
        node_xy: np.ndarray,
        seg_a: np.ndarray,
        seg_b: np.ndarray,
        raw_len: np.ndarray,
        tol: float,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        n_seg = len(seg_a)
        seg_len = np.empty(n_seg, dtype=np.float64)
        seg_bend = np.empty(n_seg, dtype=np.float64)
        dir_a = np.empty((n_seg, 2), dtype=np.float64)
        dir_b = np.empty((n_seg, 2), dtype=np.float64)
        mid_xy = np.empty((n_seg, 2), dtype=np.float64)
        mid_ll = np.empty((n_seg, 2), dtype=np.float64)

        max_pts = 2
        for s in range(n_seg):
            cnt = int(offsets[s + 1] - offsets[s])
            if cnt > max_pts:
                max_pts = cnt

        keep = np.empty(max_pts, dtype=np.uint8)
        stack_lo = np.empty(max_pts + 4, dtype=np.int32)
        stack_hi = np.empty(max_pts + 4, dtype=np.int32)
        simp_x = np.empty(max_pts, dtype=np.float64)
        simp_y = np.empty(max_pts, dtype=np.float64)
        bends = np.empty(max_pts, dtype=np.float64)
        cum = np.empty(max_pts, dtype=np.float64)
        tol2 = tol * tol

        for s in range(n_seg):
            o0 = int(offsets[s])
            o1 = int(offsets[s + 1])
            m = o1 - o0
            if m <= 0:
                seg_len[s] = 0.1
                seg_bend[s] = 0.0
                dir_a[s, 0] = 0.0
                dir_a[s, 1] = 0.0
                dir_b[s, 0] = 0.0
                dir_b[s, 1] = 0.0
                mid_xy[s, 0] = node_xy[seg_a[s], 0]
                mid_xy[s, 1] = node_xy[seg_a[s], 1]
                mid_ll[s, 0] = 0.0
                mid_ll[s, 1] = 0.0
                continue

            cum[0] = 0.0
            total_l = 0.0
            for i in range(1, m):
                dx = all_xy[o0 + i, 0] - all_xy[o0 + i - 1, 0]
                dy = all_xy[o0 + i, 1] - all_xy[o0 + i - 1, 1]
                total_l += np.hypot(dx, dy)
                cum[i] = total_l

            rl = raw_len[s]
            if not np.isfinite(rl) or rl <= 0.0:
                rl = total_l
            seg_len[s] = rl if rl >= 0.1 else 0.1

            if total_l <= 0.0:
                mid_xy[s, 0] = all_xy[o0, 0]
                mid_xy[s, 1] = all_xy[o0, 1]
                mid_ll[s, 0] = all_ll[o0, 0]
                mid_ll[s, 1] = all_ll[o0, 1]
            else:
                half = total_l * 0.5
                lo_i = 0
                hi_i = m - 1
                while lo_i + 1 < hi_i:
                    mi = (lo_i + hi_i) >> 1
                    if cum[mi] <= half:
                        lo_i = mi
                    else:
                        hi_i = mi
                c0 = cum[lo_i]
                c1 = cum[lo_i + 1]
                dc = c1 - c0
                if dc > 0.0:
                    dt = half - c0
                    mid_xy[s, 0] = all_xy[o0 + lo_i, 0] + dt * ((all_xy[o0 + lo_i + 1, 0] - all_xy[o0 + lo_i, 0]) / dc)
                    mid_xy[s, 1] = all_xy[o0 + lo_i, 1] + dt * ((all_xy[o0 + lo_i + 1, 1] - all_xy[o0 + lo_i, 1]) / dc)
                    mid_ll[s, 0] = all_ll[o0 + lo_i, 0] + dt * ((all_ll[o0 + lo_i + 1, 0] - all_ll[o0 + lo_i, 0]) / dc)
                    mid_ll[s, 1] = all_ll[o0 + lo_i, 1] + dt * ((all_ll[o0 + lo_i + 1, 1] - all_ll[o0 + lo_i, 1]) / dc)
                else:
                    mid_xy[s, 0] = all_xy[o0 + lo_i, 0]
                    mid_xy[s, 1] = all_xy[o0 + lo_i, 1]
                    mid_ll[s, 0] = all_ll[o0 + lo_i, 0]
                    mid_ll[s, 1] = all_ll[o0 + lo_i, 1]

            if m > 2 and tol > 0.0:
                for i in range(m):
                    keep[i] = 0
                _dp_simplify_indices(all_xy[o0:o1], 0, m - 1, tol2, keep, stack_lo, stack_hi)
                n_simp = 0
                for i in range(m):
                    if keep[i]:
                        simp_x[n_simp] = all_xy[o0 + i, 0]
                        simp_y[n_simp] = all_xy[o0 + i, 1]
                        n_simp += 1
            else:
                n_simp = m
                for i in range(m):
                    simp_x[i] = all_xy[o0 + i, 0]
                    simp_y[i] = all_xy[o0 + i, 1]

            has_step = False
            first_ux = 0.0
            first_uy = 0.0
            prev_ux = 0.0
            prev_uy = 0.0
            n_bends = 0
            for i in range(1, n_simp):
                sx = simp_x[i] - simp_x[i - 1]
                sy = simp_y[i] - simp_y[i - 1]
                sl = np.hypot(sx, sy)
                if sl > 1e-6:
                    ux = sx / sl
                    uy = sy / sl
                    if not has_step:
                        first_ux = ux
                        first_uy = uy
                        has_step = True
                    else:
                        dot = prev_ux * ux + prev_uy * uy
                        if dot < -1.0:
                            dot = -1.0
                        elif dot > 1.0:
                            dot = 1.0
                        bends[n_bends] = np.degrees(np.arccos(dot))
                        n_bends += 1
                    prev_ux = ux
                    prev_uy = uy

            if not has_step:
                cx = node_xy[seg_b[s], 0] - node_xy[seg_a[s], 0]
                cy = node_xy[seg_b[s], 1] - node_xy[seg_a[s], 1]
                cn = np.hypot(cx, cy)
                if cn > 1e-9:
                    dir_a[s, 0] = cx / cn
                    dir_a[s, 1] = cy / cn
                    dir_b[s, 0] = -cx / cn
                    dir_b[s, 1] = -cy / cn
                else:
                    dir_a[s, 0] = 0.0
                    dir_a[s, 1] = 0.0
                    dir_b[s, 0] = 0.0
                    dir_b[s, 1] = 0.0
                seg_bend[s] = 0.0
            else:
                dir_a[s, 0] = first_ux
                dir_a[s, 1] = first_uy
                dir_b[s, 0] = -prev_ux
                dir_b[s, 1] = -prev_uy
                seg_bend[s] = _np_pairwise_sum(bends, 0, n_bends) if n_bends > 0 else 0.0

        return seg_len, seg_bend, dir_a, dir_b, mid_xy, mid_ll

    @njit(cache=_NUMBA_CACHE, nogil=True)
    def assemble_transitions_numba(
        n_nodes: int,
        seg_a: np.ndarray,
        seg_b: np.ndarray,
        seg_dir_a: np.ndarray,
        seg_dir_b: np.ndarray,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
        n_seg = len(seg_a)
        deg = np.zeros(n_nodes, dtype=np.int64)
        for s in range(n_seg):
            deg[seg_a[s]] += 1
            deg[seg_b[s]] += 1

        ptr = np.empty(n_nodes + 1, dtype=np.int64)
        ptr[0] = 0
        max_k = 0
        for u in range(n_nodes):
            d = deg[u]
            if d > max_k:
                max_k = d
            ptr[u + 1] = ptr[u] + d

        inc_seg = np.empty(2 * n_seg, dtype=np.int64)
        inc_side = np.empty(2 * n_seg, dtype=np.int8)
        cur = ptr[:-1].copy()
        for s in range(n_seg):
            ua = seg_a[s]
            pos_a = cur[ua]
            inc_seg[pos_a] = s
            inc_side[pos_a] = 0
            cur[ua] = pos_a + 1

            ub = seg_b[s]
            pos_b = cur[ub]
            inc_seg[pos_b] = s
            inc_side[pos_b] = 1
            cur[ub] = pos_b + 1

        total_moves = 0
        for u in range(n_nodes):
            p0 = ptr[u]
            p1 = ptr[u + 1]
            if p1 - p0 < 2:
                continue
            for i in range(p0, p1):
                si = inc_seg[i]
                for j in range(p0, p1):
                    if inc_seg[j] != si:
                        total_moves += 1

        tr_from = np.empty(total_moves, dtype=np.int64)
        tr_to = np.empty(total_moves, dtype=np.int64)
        tr_dots = np.empty(total_moves, dtype=np.float64)
        out_buf = np.empty((max_k, 2), dtype=np.float64)
        out_i = 0

        for u in range(n_nodes):
            p0 = ptr[u]
            p1 = ptr[u + 1]
            k = p1 - p0
            if k < 2:
                continue
            out = out_buf[:k]
            for idx in range(k):
                si = inc_seg[p0 + idx]
                if inc_side[p0 + idx] == 0:
                    out[idx, 0] = seg_dir_a[si, 0]
                    out[idx, 1] = seg_dir_a[si, 1]
                else:
                    out[idx, 0] = seg_dir_b[si, 0]
                    out[idx, 1] = seg_dir_b[si, 1]
            # Call BLAS dgemm (identical rounding to NumPy out @ out.T)
            dm = np.ascontiguousarray(out) @ np.ascontiguousarray(out.T)
            for i in range(k):
                si = inc_seg[p0 + i]
                arrive = (2 * si) if inc_side[p0 + i] == 1 else (2 * si + 1)
                for j in range(k):
                    sj = inc_seg[p0 + j]
                    if sj == si:
                        continue
                    depart = (2 * sj) if inc_side[p0 + j] == 0 else (2 * sj + 1)
                    tr_from[out_i] = arrive
                    tr_to[out_i] = depart
                    tr_dots[out_i] = dm[i, j]
                    out_i += 1

        return tr_from, tr_to, tr_dots

    # ------------------------------------------------------------------
    # KERNEL 8: suggest_shortcut with early exit once all near targets settle
    # ------------------------------------------------------------------
    @njit(cache=_NUMBA_CACHE, nogil=True)
    def suggest_shortcut_numba(
        m_indptr: np.ndarray,
        m_indices: np.ndarray,
        m_data: np.ndarray,
        seg_mid_xy: np.ndarray,
        shown: np.ndarray,
        origins: np.ndarray,
        lo: float,
        hi: float,
        min_detour: float,
    ) -> Tuple[int, float, int, int, float, float]:
        n_seg = len(seg_mid_xy)
        n_states = 2 * n_seg
        n_shown = len(shown)

        dist = np.empty(n_states, dtype=np.float64)
        seen = np.zeros(n_states, dtype=np.int32)
        hcap = len(m_indices) + n_states + 16
        hv = np.empty(hcap, dtype=np.int32)
        hd = np.empty(hcap, dtype=np.float64)

        target_stamp = np.zeros(n_seg, dtype=np.int32)
        target_done = np.zeros(n_seg, dtype=np.int32)
        near_list = np.empty(n_shown, dtype=np.int32)
        near_straight = np.empty(n_shown, dtype=np.float64)
        near_road = np.empty(n_seg, dtype=np.float64)

        stamp = np.int32(0)
        found_any = 0
        best_ratio = -1.0
        best_a = -1
        best_b = -1
        best_straight = 0.0
        best_road = 0.0

        for oi in range(len(origins)):
            o = int(origins[oi])
            ox = seg_mid_xy[o, 0]
            oy = seg_mid_xy[o, 1]
            stamp += np.int32(1)

            n_near = 0
            for si in range(n_shown):
                s = int(shown[si])
                st_d = np.hypot(seg_mid_xy[s, 0] - ox, seg_mid_xy[s, 1] - oy)
                if lo <= st_d <= hi:
                    target_stamp[s] = stamp
                    near_list[n_near] = s
                    near_straight[n_near] = st_d
                    n_near += 1
            if n_near == 0:
                continue

            r0 = o << 1
            r1 = r0 + 1
            seen[r0] = stamp
            seen[r1] = stamp
            dist[r0] = 0.0
            dist[r1] = 0.0
            hv[0] = r0
            hd[0] = 0.0
            hv[1] = r1
            hd[1] = 0.0
            hsize = 2

            remaining = n_near
            while hsize > 0 and remaining > 0:
                u, d, hsize = _lheap_pop(hv, hd, hsize)
                if d > dist[u]:
                    continue
                s = u >> 1
                if target_stamp[s] == stamp and target_done[s] != stamp:
                    target_done[s] = stamp
                    near_road[s] = d
                    remaining -= 1
                start = m_indptr[u]
                end = m_indptr[u + 1]
                for k in range(start, end):
                    v = int(m_indices[k])
                    nd = d + m_data[k]
                    if seen[v] != stamp or nd < dist[v]:
                        seen[v] = stamp
                        dist[v] = nd
                        hsize = _lheap_push(hv, hd, hsize, v, nd)

            o_best_ratio = -1.0
            o_best_b = -1
            o_best_straight = 0.0
            o_best_road = 0.0
            for ni in range(n_near):
                s = int(near_list[ni])
                if target_done[s] == stamp:
                    rd = near_road[s]
                    st_d = near_straight[ni]
                    denom = st_d if st_d > 1e-9 else 1e-9
                    ratio = rd / denom
                    if ratio > o_best_ratio:
                        o_best_ratio = ratio
                        o_best_b = s
                        o_best_straight = st_d
                        o_best_road = rd

            if o_best_ratio >= min_detour and (found_any == 0 or o_best_ratio > best_ratio):
                found_any = 1
                best_ratio = o_best_ratio
                best_a = o
                best_b = o_best_b
                best_straight = o_best_straight
                best_road = o_best_road

        return found_any, best_ratio, best_a, best_b, best_straight, best_road

    # ------------------------------------------------------------------
    # KERNEL 9: Evidence Image Processing — Single-Pass Parcel Cell Stats
    # ------------------------------------------------------------------
    @njit(cache=_NUMBA_CACHE, nogil=True)
    def parcel_label_stats_numba(
        labels: np.ndarray,
        n: int,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        h, w = labels.shape
        area = np.zeros(n, dtype=np.int64)
        perim = np.zeros(n, dtype=np.float64)
        touches = np.zeros(n, dtype=np.uint8)
        sx = np.zeros(n, dtype=np.float64)
        sy = np.zeros(n, dtype=np.float64)
        sxx = np.zeros(n, dtype=np.float64)
        syy = np.zeros(n, dtype=np.float64)
        sxy = np.zeros(n, dtype=np.float64)

        for r in range(h):
            r0 = r - 1 if r > 0 else 0
            r1 = r + 1 if r + 1 < h else h - 1
            rf = float(r)
            rf2 = rf * rf
            is_r_edge = (r == 0) or (r == h - 1)
            for c in range(w):
                lab = int(labels[r, c])
                if lab <= 0 or lab > n:
                    continue
                idx = lab - 1
                area[idx] += 1
                cf = float(c)
                sx[idx] += cf
                sy[idx] += rf
                sxx[idx] += cf * cf
                syy[idx] += rf2
                sxy[idx] += cf * rf
                if is_r_edge or c == 0 or c == w - 1:
                    touches[idx] = 1
                c0 = c - 1 if c > 0 else 0
                c1 = c + 1 if c + 1 < w else w - 1
                if (
                    labels[r0, c0] != lab
                    or labels[r0, c] != lab
                    or labels[r0, c1] != lab
                    or labels[r, c0] != lab
                    or labels[r, c1] != lab
                    or labels[r1, c0] != lab
                    or labels[r1, c] != lab
                    or labels[r1, c1] != lab
                ):
                    perim[idx] += 1.0

        return area, perim, touches, sx, sy, sxx, syy, sxy

    # ------------------------------------------------------------------
    # KERNEL 10: Evidence Image Processing — Single-Pass Plan Tile Shares
    # ------------------------------------------------------------------
    @njit(cache=_NUMBA_CACHE, nogil=True)
    def plan_tile_shares_numba(
        rgba: np.ndarray,
        lut: np.ndarray,
        n_classes: int,
        cells: int,
        alpha_threshold: int,
    ) -> Tuple[np.ndarray, int, int, int, np.ndarray, np.ndarray]:
        h = rgba.shape[0]
        w = rgba.shape[1]
        px = h // cells if cells > 0 else 0
        shares = np.zeros((n_classes + 1, cells, cells), dtype=np.uint32)
        hist4 = np.zeros(4096, dtype=np.int64)
        red_sum = np.zeros(3, dtype=np.int64)
        painted = 0
        explained = 0
        red_pixels = 0
        if px <= 0:
            return shares, painted, explained, red_pixels, red_sum, hist4
        h_lim = cells * px
        w_lim = h_lim if h_lim <= w else w

        for r in range(h_lim):
            cy = (cells - 1) - (r // px)
            sample_r = (r & 3) == 0
            for c in range(w_lim):
                if np.int32(rgba[r, c, 3]) <= alpha_threshold:
                    continue
                painted += 1
                rv = np.int32(rgba[r, c, 0])
                gv = np.int32(rgba[r, c, 1])
                bv = np.int32(rgba[r, c, 2])
                cx = c // px

                k = np.int32(lut[((rv >> 3) << 10) | ((gv >> 3) << 5) | (bv >> 3)])
                if k >= 0:
                    explained += 1
                    shares[k, cy, cx] += np.uint32(1)

                mx = rv if rv >= gv else gv
                if bv > mx:
                    mx = bv
                mn = rv if rv <= gv else gv
                if bv < mn:
                    mn = bv
                d = mx - mn
                gb = gv - bv
                if rv == mx and mx >= 128 and 5 * d >= mx and 2 * gb >= -d and 4 * gb <= d:
                    red_pixels += 1
                    red_sum[0] += rv
                    red_sum[1] += gv
                    red_sum[2] += bv
                    shares[n_classes, cy, cx] += np.uint32(1)

                if sample_r and (c & 3) == 0:
                    hist4[((rv >> 4) << 8) | ((gv >> 4) << 4) | (bv >> 4)] += 1

        return shares, painted, explained, red_pixels, red_sum, hist4

    # ------------------------------------------------------------------
    # KERNEL 11: Evidence Image Processing — Classify Colors + 3x3 Majority
    # ------------------------------------------------------------------
    @njit(cache=_NUMBA_CACHE, nogil=True)
    def classify_colors_numba(
        rgba: np.ndarray,
        legend_rgb: np.ndarray,
        tolerance: float,
        alpha_threshold: int,
    ) -> np.ndarray:
        h, w = rgba.shape[0], rgba.shape[1]
        n_cls = legend_rgb.shape[0]
        tol2 = float(tolerance * tolerance)
        cls = np.full((h, w), -1, dtype=np.int16)

        for r in range(h):
            for c in range(w):
                if np.int32(rgba[r, c, 3]) <= alpha_threshold:
                    continue
                rv = float(rgba[r, c, 0])
                gv = float(rgba[r, c, 1])
                bv = float(rgba[r, c, 2])
                best_d2 = tol2 + 1.0
                best_k = -1
                for k in range(n_cls):
                    dr = rv - legend_rgb[k, 0]
                    dg = gv - legend_rgb[k, 1]
                    db = bv - legend_rgb[k, 2]
                    d2 = dr * dr + dg * dg + db * db
                    if d2 <= tol2 and d2 < best_d2:
                        best_d2 = d2
                        best_k = k
                cls[r, c] = best_k

        out = np.full((h, w), -1, dtype=np.int16)
        counts = np.zeros(n_cls, dtype=np.int32)
        for r in range(h):
            r0 = r - 1 if r > 0 else 0
            r1 = r + 1 if r + 1 < h else h - 1
            for c in range(w):
                c0 = c - 1 if c > 0 else 0
                c1 = c + 1 if c + 1 < w else w - 1
                for k in range(n_cls):
                    counts[k] = 0
                for rr in (r0, r, r1):
                    for cc in (c0, c, c1):
                        v = int(cls[rr, cc])
                        if v >= 0:
                            counts[v] += 1
                best_k = -1
                best_cnt = 4
                for k in range(n_cls):
                    if counts[k] > best_cnt:
                        best_cnt = counts[k]
                        best_k = k
                out[r, c] = best_k
        return out

    # ------------------------------------------------------------------
    # KERNEL 12: Batched Segment Arc-Lengths & Flat Pieces for add_new_roads
    # ------------------------------------------------------------------
    @njit(cache=_NUMBA_CACHE, nogil=True)
    def network_flat_pieces_numba(
        all_xy: np.ndarray,
        offsets: np.ndarray,
        seg_len: np.ndarray,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        n_seg = len(seg_len)
        n_pts = len(all_xy)
        n_pieces = n_pts - n_seg if n_pts >= n_seg else 0
        all_cum = np.empty(n_pts, dtype=np.float64)
        scales = np.empty(n_seg, dtype=np.float64)
        p0 = np.empty((n_pieces, 2), dtype=np.float64)
        p1 = np.empty((n_pieces, 2), dtype=np.float64)
        owner = np.empty(n_pieces, dtype=np.int64)
        t0 = np.empty(n_pieces, dtype=np.float64)

        p_idx = 0
        for s in range(n_seg):
            o0 = int(offsets[s])
            o1 = int(offsets[s + 1])
            m = o1 - o0
            if m <= 0:
                scales[s] = 1.0
                continue
            all_cum[o0] = 0.0
            acc = 0.0
            for i in range(m - 1):
                x0 = all_xy[o0 + i, 0]
                y0 = all_xy[o0 + i, 1]
                x1 = all_xy[o0 + i + 1, 0]
                y1 = all_xy[o0 + i + 1, 1]
                p0[p_idx, 0] = x0
                p0[p_idx, 1] = y0
                p1[p_idx, 0] = x1
                p1[p_idx, 1] = y1
                owner[p_idx] = s
                t0[p_idx] = acc
                acc += np.hypot(x1 - x0, y1 - y0)
                all_cum[o0 + i + 1] = acc
                p_idx += 1
            scales[s] = seg_len[s] / acc if acc > 0.0 else 1.0

        return all_cum, scales, p0[:p_idx], p1[:p_idx], owner[:p_idx], t0[:p_idx]

    # ------------------------------------------------------------------
    # KERNEL 13: Zero-Allocation Nearest Piece & Crossings for add_new_roads
    # ------------------------------------------------------------------
    @njit(cache=_NUMBA_CACHE, nogil=True)
    def nearest_piece_numba(
        p0: np.ndarray,
        p1: np.ndarray,
        owner: np.ndarray,
        t0: np.ndarray,
        px: float,
        py: float,
    ) -> Tuple[int, float, float]:
        n = len(p0)
        if n == 0:
            return -1, 0.0, np.inf
        best_k = 0
        best_u = 0.0
        best_len2 = 0.0
        best_gap = np.inf
        for k in range(n):
            x0 = p0[k, 0]
            y0 = p0[k, 1]
            dx = p1[k, 0] - x0
            dy = p1[k, 1] - y0
            len2 = dx * dx + dy * dy
            denom = len2 if len2 > 1e-12 else 1e-12
            u = ((px - x0) * dx + (py - y0) * dy) / denom
            if u < 0.0:
                u = 0.0
            elif u > 1.0:
                u = 1.0
            gap = np.hypot(x0 + u * dx - px, y0 + u * dy - py)
            if gap < best_gap:
                best_gap = gap
                best_k = k
                best_u = u
                best_len2 = len2
        return int(owner[best_k]), t0[best_k] + best_u * np.sqrt(best_len2), best_gap

    @njit(cache=_NUMBA_CACHE, nogil=True)
    def crossings_numba(
        p0: np.ndarray,
        p1: np.ndarray,
        owner: np.ndarray,
        t0: np.ndarray,
        xy: np.ndarray,
        cum: np.ndarray,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
        n = len(p0)
        m = len(xy)
        if n == 0 or m < 2:
            return np.empty(0, dtype=np.float64), np.empty(0, dtype=np.int64), np.empty(0, dtype=np.float64)
        lo_x = xy[0, 0]
        hi_x = lo_x
        lo_y = xy[0, 1]
        hi_y = lo_y
        for i in range(1, m):
            xi = xy[i, 0]
            yi = xy[i, 1]
            if xi < lo_x:
                lo_x = xi
            elif xi > hi_x:
                hi_x = xi
            if yi < lo_y:
                lo_y = yi
            elif yi > hi_y:
                hi_y = yi

        near = np.empty(n, dtype=np.int32)
        n_near = 0
        for k in range(n):
            x0 = p0[k, 0]
            x1 = p1[k, 0]
            min_x = x0 if x0 < x1 else x1
            max_x = x1 if x0 < x1 else x0
            if min_x <= hi_x and max_x >= lo_x:
                y0 = p0[k, 1]
                y1 = p1[k, 1]
                min_y = y0 if y0 < y1 else y1
                max_y = y1 if y0 < y1 else y0
                if min_y <= hi_y and max_y >= lo_y:
                    near[n_near] = k
                    n_near += 1

        if n_near == 0:
            return np.empty(0, dtype=np.float64), np.empty(0, dtype=np.int64), np.empty(0, dtype=np.float64)

        cap = max(32, n_near * 2)
        out_tr = np.empty(cap, dtype=np.float64)
        out_ow = np.empty(cap, dtype=np.int64)
        out_to = np.empty(cap, dtype=np.float64)
        cnt = 0
        eps = 1e-9

        for j in range(m - 1):
            ax = xy[j, 0]
            ay = xy[j, 1]
            rx = xy[j + 1, 0] - ax
            ry = xy[j + 1, 1] - ay
            r_len = np.hypot(rx, ry)
            cj = cum[j]
            for ni in range(n_near):
                k = int(near[ni])
                qx = p0[k, 0]
                qy = p0[k, 1]
                sx = p1[k, 0] - qx
                sy = p1[k, 1] - qy
                denom = rx * sy - ry * sx
                if denom > 1e-9 or denom < -1e-9:
                    wx = qx - ax
                    wy = qy - ay
                    t = (wx * sy - wy * sx) / denom
                    if t >= -eps and t <= 1.0 + eps:
                        u = (wx * ry - wy * rx) / denom
                        if u >= -eps and u <= 1.0 + eps:
                            if cnt >= cap:
                                new_cap = cap * 2
                                tmp_tr = np.empty(new_cap, dtype=np.float64)
                                tmp_ow = np.empty(new_cap, dtype=np.int64)
                                tmp_to = np.empty(new_cap, dtype=np.float64)
                                tmp_tr[:cnt] = out_tr[:cnt]
                                tmp_ow[:cnt] = out_ow[:cnt]
                                tmp_to[:cnt] = out_to[:cnt]
                                out_tr = tmp_tr
                                out_ow = tmp_ow
                                out_to = tmp_to
                                cap = new_cap
                            out_tr[cnt] = cj + t * r_len
                            out_ow[cnt] = owner[k]
                            out_to[cnt] = t0[k] + u * np.hypot(sx, sy)
                            cnt += 1

        return out_tr[:cnt], out_ow[:cnt], out_to[:cnt]


# ----------------------------------------------------------------------------
# Thread-safe JIT warmup & host wrappers (deterministic across CPU cores)
# ----------------------------------------------------------------------------
def _ensure_jit_compiled(key: str, fn: Any, *warmup_args: Any) -> None:
    """Ensure a Numba dispatcher compiles/loads its cache strictly single-threaded.

    Numba's C dispatcher compilation & disk-cache deserialization is NOT
    thread-safe on first call; warming up once under ``_JIT_LOCK`` before any
    ``ThreadPoolExecutor`` dispatch (or concurrent Streamlit rerun) eliminates
    all concurrent-compile races permanently.
    """
    if key in _WARMED_KERNELS:
        return
    with _JIT_LOCK:
        if key in _WARMED_KERNELS:
            return
        fn(*warmup_args)
        _WARMED_KERNELS.add(key)


def _call_jit_safe(key: str, fn: Any, *args: Any) -> Any:
    """Invoke a single-threaded Numba kernel with compile-once locking."""
    if key in _WARMED_KERNELS:
        return fn(*args)
    with _JIT_LOCK:
        res = fn(*args)
        _WARMED_KERNELS.add(key)
        return res


def _split_chunks(arr: np.ndarray, min_chunk: int = 16) -> List[np.ndarray]:
    n = len(arr)
    if n == 0:
        return []
    workers = _N_WORKERS
    if workers <= 1 or n < min_chunk * 2:
        return [np.ascontiguousarray(arr)]
    n_chunks = min(workers, max(1, n // min_chunk))
    return [np.ascontiguousarray(c) for c in np.array_split(arr, n_chunks) if len(c)]


def brandes_edge_betweenness_fast(
    indptr: np.ndarray,
    indices: np.ndarray,
    weights: np.ndarray,
    edge_ids: np.ndarray,
    sources: np.ndarray,
    n_nodes: int,
    n_edges: int,
    exact_all_sources: bool = False,
    comp_sizes: Optional[np.ndarray] = None,
) -> np.ndarray:
    """Run compiled Brandes edge betweenness across CPU cores.

    When ``exact_all_sources=True`` (all nodes are sources), applies exact
    1-core dead-end tree peeling first so only the smaller 2-core runs Dijkstra.
    """
    if n_nodes <= 1 or n_edges <= 0:
        return np.zeros(max(0, int(n_edges)), dtype=np.float64)

    indptr_i = np.ascontiguousarray(indptr, dtype=np.int32)
    indices_i = np.ascontiguousarray(indices, dtype=np.int32)
    weights_f = np.ascontiguousarray(weights, dtype=np.float64)
    edge_ids_i = np.ascontiguousarray(edge_ids, dtype=np.int32)
    n_nodes_i = int(n_nodes)
    n_edges_i = int(n_edges)

    if exact_all_sources and comp_sizes is not None:
        (
            c_indptr, c_indices, c_weights, c_eids,
            _core_orig, core_weight, _core_tree_dist,
            peel_u, _peel_p, _peel_w, peel_eid, peel_sub, n_peel,
        ) = _call_jit_safe("_peel_one_core", _peel_one_core, indptr_i, indices_i, weights_f, edge_ids_i, n_nodes_i)
        bc = np.zeros(n_edges_i, dtype=np.float64)
        # Exact tree-edge contributions in O(N)
        for k in range(n_peel):
            u = int(peel_u[k])
            su = float(peel_sub[k])
            nc = float(comp_sizes[u])
            bc[peel_eid[k]] += 2.0 * su * (nc - su)

        n_core = len(core_weight)
        core_sources = np.ascontiguousarray(np.flatnonzero(np.diff(c_indptr) > 0), dtype=np.int32)
        if len(core_sources) > 0:
            _ensure_jit_compiled(
                "_brandes_edge_bc_chunk",
                _brandes_edge_bc_chunk,
                c_indptr, c_indices, c_weights, c_eids, core_weight,
                np.empty(0, dtype=np.int32), n_core, n_edges_i, False,
            )
            chunks = _split_chunks(core_sources, min_chunk=16)
            if len(chunks) <= 1:
                part_bc, _ = _brandes_edge_bc_chunk(
                    c_indptr, c_indices, c_weights, c_eids, core_weight, core_sources, n_core, n_edges_i, False
                )
                bc += part_bc
            else:
                ex = _get_executor()
                futs = [
                    ex.submit(
                        _brandes_edge_bc_chunk,
                        c_indptr, c_indices, c_weights, c_eids, core_weight, ch, n_core, n_edges_i, False,
                    )
                    for ch in chunks
                ]
                for fut in futs:
                    bc += fut.result()[0]
        bc *= 1.0 / (float(n_nodes_i) * float(n_nodes_i - 1))
        return bc

    sources_i = np.ascontiguousarray(sources, dtype=np.int32)
    if len(sources_i) == 0:
        return np.zeros(n_edges_i, dtype=np.float64)
    unit_w = np.ones(n_nodes_i, dtype=np.int64)
    _ensure_jit_compiled(
        "_brandes_edge_bc_chunk",
        _brandes_edge_bc_chunk,
        indptr_i, indices_i, weights_f, edge_ids_i, unit_w,
        np.empty(0, dtype=np.int32), n_nodes_i, n_edges_i, False,
    )
    chunks = _split_chunks(sources_i, min_chunk=16)
    if len(chunks) <= 1:
        bc, _ = _brandes_edge_bc_chunk(
            indptr_i, indices_i, weights_f, edge_ids_i, unit_w, sources_i, n_nodes_i, n_edges_i, False
        )
    else:
        ex = _get_executor()
        futs = [
            ex.submit(
                _brandes_edge_bc_chunk,
                indptr_i, indices_i, weights_f, edge_ids_i, unit_w, ch, n_nodes_i, n_edges_i, False,
            )
            for ch in chunks
        ]
        bc = np.zeros(n_edges_i, dtype=np.float64)
        for fut in futs:
            bc += fut.result()[0]

    bc *= 1.0 / (float(len(sources_i)) * float(n_nodes_i - 1))
    return bc


def closeness_exact_fast(
    indptr: np.ndarray,
    indices: np.ndarray,
    weights: np.ndarray,
    n_nodes: int,
) -> np.ndarray:
    """Exact all-pairs row sums on a connected CSR graph using exact 1-core peeling."""
    n_nodes_i = int(n_nodes)
    if n_nodes_i <= 0:
        return np.empty(0, dtype=np.float64)
    indptr_i = np.ascontiguousarray(indptr, dtype=np.int32)
    indices_i = np.ascontiguousarray(indices, dtype=np.int32)
    weights_f = np.ascontiguousarray(weights, dtype=np.float64)
    dummy_eids = np.zeros(len(indices_i), dtype=np.int32)

    (
        c_indptr, c_indices, c_weights, _c_eids,
        core_orig, core_weight, core_tree_dist,
        peel_u, peel_p, peel_w, _peel_eid, peel_sub, n_peel,
    ) = _call_jit_safe("_peel_one_core", _peel_one_core, indptr_i, indices_i, weights_f, dummy_eids, n_nodes_i)

    n_core = len(core_orig)
    total_tree_dist = float(core_tree_dist.sum())
    sums = np.empty(n_nodes_i, dtype=np.float64)

    if n_core <= 1:
        if n_core == 1:
            sums[core_orig[0]] = total_tree_dist
    else:
        _ensure_jit_compiled(
            "_dijkstra_closeness_core_chunk",
            _dijkstra_closeness_core_chunk,
            c_indptr, c_indices, c_weights, core_weight, np.empty(0, dtype=np.int32), n_core,
        )
        sources = np.arange(n_core, dtype=np.int32)
        chunks = _split_chunks(sources, min_chunk=32)
        if len(chunks) <= 1:
            core_sums = _dijkstra_closeness_core_chunk(c_indptr, c_indices, c_weights, core_weight, sources, n_core)
        else:
            ex = _get_executor()
            futs = [
                ex.submit(_dijkstra_closeness_core_chunk, c_indptr, c_indices, c_weights, core_weight, ch, n_core)
                for ch in chunks
            ]
            core_sums = np.concatenate([fut.result() for fut in futs])
        sums[core_orig] = core_sums + total_tree_dist

    # Unpeel in reverse order: sum_d[u] = sum_d[p] + (N - 2 * sub[u]) * w_up
    n_f = float(n_nodes_i)
    for k in range(n_peel - 1, -1, -1):
        u = int(peel_u[k])
        p = int(peel_p[k])
        sums[u] = sums[p] + (n_f - 2.0 * float(peel_sub[k])) * peel_w[k]
    return sums


def closeness_pivot_fast(
    indptr: np.ndarray,
    indices: np.ndarray,
    weights: np.ndarray,
    pivots: np.ndarray,
    n_nodes: int,
) -> np.ndarray:
    """Eppstein-Wang pivot column sums across CPU cores."""
    n_nodes_i = int(n_nodes)
    if n_nodes_i <= 0:
        return np.empty(0, dtype=np.float64)
    indptr_i = np.ascontiguousarray(indptr, dtype=np.int32)
    indices_i = np.ascontiguousarray(indices, dtype=np.int32)
    weights_f = np.ascontiguousarray(weights, dtype=np.float64)
    pivots_i = np.ascontiguousarray(pivots, dtype=np.int32)
    if len(pivots_i) == 0:
        return np.zeros(n_nodes_i, dtype=np.float64)
    _ensure_jit_compiled(
        "_dijkstra_closeness_pivot_chunk",
        _dijkstra_closeness_pivot_chunk,
        indptr_i, indices_i, weights_f, np.empty(0, dtype=np.int32), n_nodes_i,
    )
    chunks = _split_chunks(pivots_i, min_chunk=16)
    if len(chunks) <= 1:
        return _dijkstra_closeness_pivot_chunk(indptr_i, indices_i, weights_f, pivots_i, n_nodes_i)
    ex = _get_executor()
    futs = [ex.submit(_dijkstra_closeness_pivot_chunk, indptr_i, indices_i, weights_f, ch, n_nodes_i) for ch in chunks]
    total = np.zeros(n_nodes_i, dtype=np.float64)
    for fut in futs:
        total += fut.result()
    return total


class AnchorPeeledSolver:
    """Exact 2-core peeled CBD anchor Dijkstra solver shared across all stages of ``find_cbd_anchors``.

    Peels degree-1 dead-end trees in O(N + M) once per graph, runs all Dijkstra
    searches on the smaller 2-core (caching per-core results across pivots,
    composite exhaustive/refinement, closeness exhaustive/refinement, and
    stability probes), and recovers every peeled node's exact distance sums in
    O(1) via precomputed tree offsets.
    """

    def __init__(
        self,
        indptr: np.ndarray,
        indices: np.ndarray,
        weights: np.ndarray,
        eligible_mask: np.ndarray,
        case_inside: np.ndarray,
        n_nodes: int,
    ) -> None:
        self.n_nodes = int(n_nodes)
        self.indptr = np.ascontiguousarray(indptr, dtype=np.int32)
        self.indices = np.ascontiguousarray(indices, dtype=np.int32)
        self.weights = np.ascontiguousarray(weights, dtype=np.float64)
        self.elig_u8 = np.ascontiguousarray(eligible_mask, dtype=np.uint8)
        self.case_u8 = np.ascontiguousarray(case_inside, dtype=np.uint8)
        self.n_cases = int(self.case_u8.shape[1])
        self._disconnected = False

        (
            self.c_indptr, self.c_indices, self.c_weights, self.core_orig, self.orig_to_core,
            self.node_core, self.peel_u, self.peel_p, self.peel_w, self.n_peel,
        ) = _call_jit_safe(
            "_peel_anchor_graph", _peel_anchor_graph,
            self.indptr, self.indices, self.weights, self.n_nodes,
        )
        self.n_core = int(len(self.core_orig))

        self.core_elig_cnt, self.sub_elig, self.total_elig, self.total_elig_td = _call_jit_safe(
            "_aggregate_tree_1d", _aggregate_tree_1d,
            self.elig_u8, self.core_orig, self.peel_u, self.peel_p, self.peel_w, self.n_peel,
        )
        self.elig_offset = _call_jit_safe(
            "_compute_offsets_1d", _compute_offsets_1d,
            self.sub_elig, self.total_elig, self.peel_u, self.peel_p, self.peel_w, self.n_peel,
        )

        if self.n_cases > 0:
            self.core_case_cnt, self.sub_case, self.total_case, self.total_case_td = _call_jit_safe(
                "_aggregate_tree_2d", _aggregate_tree_2d,
                self.case_u8, self.core_orig, self.peel_u, self.peel_p, self.peel_w, self.n_peel,
            )
            self.case_offset = _call_jit_safe(
                "_compute_offsets_2d", _compute_offsets_2d,
                self.sub_case, self.total_case, self.peel_u, self.peel_p, self.peel_w, self.n_peel,
            )
        else:
            self.core_case_cnt = np.empty((self.n_core, 0), dtype=np.float64)
            self.total_case_td = np.empty(0, dtype=np.float64)
            self.case_offset = np.empty((self.n_nodes, 0), dtype=np.float64)

        self.core_done = np.zeros(self.n_core, dtype=bool)
        self.core_elig_val = np.zeros(self.n_core, dtype=np.float64)
        self.core_case_val = np.zeros((self.n_core, self.n_cases), dtype=np.float64)

        if self.n_core == 1:
            self.core_elig_val[0] = self.total_elig_td
            if self.n_cases > 0:
                self.core_case_val[0] = self.total_case_td
            self.core_done[0] = True

    def _run_core_dijkstra(
        self,
        core_sources: np.ndarray,
        base_core_cnt: np.ndarray,
        cb_core_cnt: np.ndarray,
        co_core_cnt: np.ndarray,
        want_piv: bool,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, bool]:
        _ensure_jit_compiled(
            "_anchor_core_dijkstra_chunk",
            _anchor_core_dijkstra_chunk,
            self.c_indptr, self.c_indices, self.c_weights,
            np.empty(0, dtype=np.int32),
            self.core_elig_cnt, self.core_case_cnt,
            base_core_cnt, cb_core_cnt, co_core_cnt,
            self.n_core, want_piv,
        )
        chunks = _split_chunks(core_sources, min_chunk=16)
        if len(chunks) <= 1:
            es, cr, ps, cp, co, ok = _anchor_core_dijkstra_chunk(
                self.c_indptr, self.c_indices, self.c_weights, core_sources,
                self.core_elig_cnt, self.core_case_cnt,
                base_core_cnt, cb_core_cnt, co_core_cnt,
                self.n_core, want_piv,
            )
            return es, cr, ps, cp, co, bool(ok)

        ex = _get_executor()
        futs = [
            ex.submit(
                _anchor_core_dijkstra_chunk,
                self.c_indptr, self.c_indices, self.c_weights, ch,
                self.core_elig_cnt, self.core_case_cnt,
                base_core_cnt, cb_core_cnt, co_core_cnt,
                self.n_core, want_piv,
            )
            for ch in chunks
        ]
        es_parts: List[np.ndarray] = []
        cr_parts: List[np.ndarray] = []
        piv_sum = np.zeros(self.n_core, dtype=np.float64) if want_piv else np.empty(0, dtype=np.float64)
        cp_sum = (
            np.zeros((self.n_core, self.n_cases), dtype=np.float64)
            if (want_piv and self.n_cases > 0)
            else np.empty((0, 0), dtype=np.float64)
        )
        co_sum = (
            np.zeros((self.n_core, self.n_cases), dtype=np.float64)
            if (want_piv and self.n_cases > 0)
            else np.empty((0, 0), dtype=np.float64)
        )
        all_ok = True
        for fut in futs:
            es, cr, ps, cp, co, ok = fut.result()
            if not ok:
                all_ok = False
            es_parts.append(es)
            cr_parts.append(cr)
            if want_piv:
                piv_sum += ps
                if self.n_cases > 0:
                    cp_sum += cp
                    co_sum += co
        return np.concatenate(es_parts), np.vstack(cr_parts), piv_sum, cp_sum, co_sum, all_ok

    def query(
        self,
        sources: np.ndarray,
        source_is_base: np.ndarray,
        want_pivot_accum: bool,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        sources_i = np.ascontiguousarray(sources, dtype=np.int32)
        base_u8 = np.ascontiguousarray(source_is_base, dtype=np.uint8)
        want_piv = bool(want_pivot_accum)
        n_cases = self.n_cases

        if len(sources_i) == 0 or self.n_nodes <= 0:
            return (
                np.empty(0, dtype=np.float64),
                np.zeros((0, n_cases), dtype=np.float64),
                np.zeros(self.n_nodes, dtype=np.float64) if want_piv else np.empty(0, dtype=np.float64),
                np.zeros((self.n_nodes, n_cases), dtype=np.float64) if (want_piv and n_cases > 0) else np.empty((0, 0), dtype=np.float64),
                np.zeros((self.n_nodes, n_cases), dtype=np.float64) if (want_piv and n_cases > 0) else np.empty((0, 0), dtype=np.float64),
            )

        if self._disconnected or self.n_core <= 0 or (self.node_core[sources_i] < 0).any():
            return _anchor_dijkstra_unpeeled(
                self.indptr, self.indices, self.weights,
                sources_i, base_u8, self.elig_u8, self.case_u8, self.n_nodes, want_piv,
            )

        src_cores = self.node_core[sources_i]
        empty_1d = np.empty(0, dtype=np.float64)
        empty_2d = np.empty((0, 0), dtype=np.float64)

        if want_piv:
            base_ind = np.zeros(self.n_nodes, dtype=np.float64)
            base_mask = base_u8.astype(bool)
            if base_mask.any():
                np.add.at(base_ind, sources_i[base_mask], 1.0)
            base_core_cnt, base_sub, base_total, base_td = _call_jit_safe(
                "_aggregate_tree_1d", _aggregate_tree_1d,
                base_ind, self.core_orig, self.peel_u, self.peel_p, self.peel_w, self.n_peel,
            )
            if n_cases > 0:
                cb_ind = np.zeros((self.n_nodes, n_cases), dtype=np.float64)
                co_ind = np.zeros((self.n_nodes, n_cases), dtype=np.float64)
                if base_mask.any():
                    bs_idx = sources_i[base_mask]
                    np.add.at(cb_ind, bs_idx, self.case_u8[bs_idx])
                if (~base_mask).any():
                    os_idx = sources_i[~base_mask]
                    np.add.at(co_ind, os_idx, self.case_u8[os_idx])
                cb_core_cnt, cb_sub, cb_total, cb_td = _call_jit_safe(
                    "_aggregate_tree_2d", _aggregate_tree_2d,
                    cb_ind, self.core_orig, self.peel_u, self.peel_p, self.peel_w, self.n_peel,
                )
                co_core_cnt, co_sub, co_total, co_td = _call_jit_safe(
                    "_aggregate_tree_2d", _aggregate_tree_2d,
                    co_ind, self.core_orig, self.peel_u, self.peel_p, self.peel_w, self.n_peel,
                )
            else:
                cb_core_cnt = empty_2d
                co_core_cnt = empty_2d

            u_cores = np.ascontiguousarray(np.unique(src_cores), dtype=np.int32)
            if self.n_core == 1:
                core_piv = np.array([base_td], dtype=np.float64)
                core_cp = cb_td[None, :].copy() if n_cases > 0 else empty_2d
                core_co = co_td[None, :].copy() if n_cases > 0 else empty_2d
            else:
                es, cr, core_piv, core_cp, core_co, all_ok = self._run_core_dijkstra(
                    u_cores, base_core_cnt, cb_core_cnt, co_core_cnt, True,
                )
                if not all_ok:
                    self._disconnected = True
                    return _anchor_dijkstra_unpeeled(
                        self.indptr, self.indices, self.weights,
                        sources_i, base_u8, self.elig_u8, self.case_u8, self.n_nodes, want_piv,
                    )
                self.core_elig_val[u_cores] = es + self.total_elig_td
                if n_cases > 0:
                    self.core_case_val[u_cores] = cr + self.total_case_td
                self.core_done[u_cores] = True
                core_piv = core_piv + base_td
                if n_cases > 0:
                    core_cp = core_cp + cb_td
                    core_co = core_co + co_td

            base_off = _call_jit_safe(
                "_compute_offsets_1d", _compute_offsets_1d,
                base_sub, base_total, self.peel_u, self.peel_p, self.peel_w, self.n_peel,
            )
            pivot_sum = core_piv[self.node_core] + base_off
            if n_cases > 0:
                cb_off = _call_jit_safe(
                    "_compute_offsets_2d", _compute_offsets_2d,
                    cb_sub, cb_total, self.peel_u, self.peel_p, self.peel_w, self.n_peel,
                )
                co_off = _call_jit_safe(
                    "_compute_offsets_2d", _compute_offsets_2d,
                    co_sub, co_total, self.peel_u, self.peel_p, self.peel_w, self.n_peel,
                )
                case_pivot = core_cp[self.node_core] + cb_off
                case_outer = core_co[self.node_core] + co_off
            else:
                case_pivot = empty_2d
                case_outer = empty_2d

            elig_sums = self.core_elig_val[src_cores] + self.elig_offset[sources_i]
            case_rows = (
                self.core_case_val[src_cores] + self.case_offset[sources_i]
                if n_cases > 0
                else np.zeros((len(sources_i), 0), dtype=np.float64)
            )
            return elig_sums, case_rows, pivot_sum, case_pivot, case_outer

        # Exact-only query: compute only uncached core attachments
        u_cores = np.unique(src_cores)
        missing_cores = np.ascontiguousarray(u_cores[~self.core_done[u_cores]], dtype=np.int32)
        if len(missing_cores) > 0:
            es, cr, _, _, _, all_ok = self._run_core_dijkstra(
                missing_cores, empty_1d, empty_2d, empty_2d, False,
            )
            if not all_ok:
                self._disconnected = True
                return _anchor_dijkstra_unpeeled(
                    self.indptr, self.indices, self.weights,
                    sources_i, base_u8, self.elig_u8, self.case_u8, self.n_nodes, False,
                )
            self.core_elig_val[missing_cores] = es + self.total_elig_td
            if n_cases > 0:
                self.core_case_val[missing_cores] = cr + self.total_case_td
            self.core_done[missing_cores] = True

        elig_sums = self.core_elig_val[src_cores] + self.elig_offset[sources_i]
        case_rows = (
            self.core_case_val[src_cores] + self.case_offset[sources_i]
            if n_cases > 0
            else np.zeros((len(sources_i), 0), dtype=np.float64)
        )
        return elig_sums, case_rows, empty_1d, empty_2d, empty_2d


def _anchor_dijkstra_unpeeled(
    indptr_i: np.ndarray,
    indices_i: np.ndarray,
    weights_f: np.ndarray,
    sources_i: np.ndarray,
    base_u8: np.ndarray,
    elig_u8: np.ndarray,
    case_u8: np.ndarray,
    n_nodes_i: int,
    want_piv: bool,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    n_cases = case_u8.shape[1]
    _ensure_jit_compiled(
        "_anchor_dijkstra_chunk",
        _anchor_dijkstra_chunk,
        indptr_i, indices_i, weights_f,
        np.empty(0, dtype=np.int32), np.empty(0, dtype=np.uint8),
        elig_u8, case_u8, n_nodes_i, want_piv,
    )
    idx_chunks = _split_chunks(np.arange(len(sources_i), dtype=np.int32), min_chunk=16)
    if len(idx_chunks) <= 1:
        return _anchor_dijkstra_chunk(
            indptr_i, indices_i, weights_f, sources_i, base_u8, elig_u8, case_u8, n_nodes_i, want_piv
        )
    ex = _get_executor()
    futs = [
        ex.submit(
            _anchor_dijkstra_chunk,
            indptr_i, indices_i, weights_f,
            np.ascontiguousarray(sources_i[ch], dtype=np.int32),
            np.ascontiguousarray(base_u8[ch], dtype=np.uint8),
            elig_u8, case_u8, n_nodes_i, want_piv,
        )
        for ch in idx_chunks
    ]
    es_parts: List[np.ndarray] = []
    cr_parts: List[np.ndarray] = []
    pivot_sum = np.zeros(n_nodes_i, dtype=np.float64) if want_piv else np.empty(0, dtype=np.float64)
    case_pivot = np.zeros((n_nodes_i, n_cases), dtype=np.float64) if (want_piv and n_cases > 0) else np.empty((0, 0), dtype=np.float64)
    case_outer = np.zeros((n_nodes_i, n_cases), dtype=np.float64) if (want_piv and n_cases > 0) else np.empty((0, 0), dtype=np.float64)
    for fut in futs:
        es, cr, ps, cp, co = fut.result()
        es_parts.append(es)
        cr_parts.append(cr)
        if want_piv:
            pivot_sum += ps
            if n_cases > 0:
                case_pivot += cp
                case_outer += co
    return np.concatenate(es_parts), np.vstack(cr_parts), pivot_sum, case_pivot, case_outer


def anchor_dijkstra_fast(
    indptr: np.ndarray,
    indices: np.ndarray,
    weights: np.ndarray,
    sources: np.ndarray,
    source_is_base: np.ndarray,
    eligible_mask: np.ndarray,
    case_inside: np.ndarray,
    n_nodes: int,
    want_pivot_accum: bool,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Multi-threaded anchor Dijkstra pass using exact 2-core peeling without 2D distance allocation."""
    n_nodes_i = int(n_nodes)
    sources_i = np.ascontiguousarray(sources, dtype=np.int32)
    n_cases = int(case_inside.shape[1]) if case_inside.ndim == 2 else 0
    want_piv = bool(want_pivot_accum)

    if len(sources_i) == 0 or n_nodes_i <= 0:
        return (
            np.empty(0, dtype=np.float64),
            np.zeros((0, n_cases), dtype=np.float64),
            np.zeros(n_nodes_i, dtype=np.float64) if want_piv else np.empty(0, dtype=np.float64),
            np.zeros((n_nodes_i, n_cases), dtype=np.float64) if (want_piv and n_cases > 0) else np.empty((0, 0), dtype=np.float64),
            np.zeros((n_nodes_i, n_cases), dtype=np.float64) if (want_piv and n_cases > 0) else np.empty((0, 0), dtype=np.float64),
        )

    if n_nodes_i >= 16:
        solver = AnchorPeeledSolver(indptr, indices, weights, eligible_mask, case_inside, n_nodes_i)
        return solver.query(sources_i, source_is_base, want_piv)

    return _anchor_dijkstra_unpeeled(
        np.ascontiguousarray(indptr, dtype=np.int32),
        np.ascontiguousarray(indices, dtype=np.int32),
        np.ascontiguousarray(weights, dtype=np.float64),
        sources_i,
        np.ascontiguousarray(source_is_base, dtype=np.uint8),
        np.ascontiguousarray(eligible_mask, dtype=np.uint8),
        np.ascontiguousarray(case_inside, dtype=np.uint8),
        n_nodes_i,
        want_piv,
    )


def ss_local_pass_fast(
    depth_matrix: Any,
    metric_matrix: Any,
    n_seg: int,
    radii: Sequence[float],
    with_choice: bool,
    tick_batch: Optional[Callable[[int], None]] = None,
) -> Dict[float, Tuple[np.ndarray, np.ndarray, Optional[np.ndarray]]]:
    """Multi-threaded compiled Space Syntax local pass (single-pass Dijkstra for metric kind)."""
    r_sorted = np.ascontiguousarray(sorted(float(r) for r in radii), dtype=np.float64)
    n_seg_i = int(n_seg)
    with_ch = bool(with_choice)
    if len(r_sorted) == 0:
        return {}
    if n_seg_i <= 0:
        return {
            r: (np.zeros(0, dtype=np.float64), np.zeros(0, dtype=np.float64), np.zeros(0, dtype=np.float64) if with_ch else None)
            for r in r_sorted.tolist()
        }

    m_indptr = np.ascontiguousarray(metric_matrix.indptr, dtype=np.int32)
    m_indices = np.ascontiguousarray(metric_matrix.indices, dtype=np.int32)
    m_data = np.ascontiguousarray(metric_matrix.data, dtype=np.float64)
    is_metric = depth_matrix is metric_matrix

    origins = np.arange(n_seg_i, dtype=np.int32)
    workers = _N_WORKERS

    if is_metric:
        _ensure_jit_compiled(
            "_ss_local_metric_chunk",
            _ss_local_metric_chunk,
            m_indptr, m_indices, m_data,
            n_seg_i, r_sorted, np.empty(0, dtype=np.int32), with_ch,
        )
        if n_seg_i < 64 or workers <= 1:
            nc_all, td_all, ch_int = _ss_local_metric_chunk(
                m_indptr, m_indices, m_data, n_seg_i, r_sorted, origins, with_ch
            )
            if tick_batch is not None:
                tick_batch(n_seg_i)
            ch_all = ch_int.astype(np.float64) if with_ch else None
        else:
            n_batches = max(workers, min(workers * 4, max(1, n_seg_i // 64)))
            chunks = [np.ascontiguousarray(c, dtype=np.int32) for c in np.array_split(origins, n_batches) if len(c)]
            ex = _get_executor()
            futs = [
                (ch, ex.submit(_ss_local_metric_chunk, m_indptr, m_indices, m_data, n_seg_i, r_sorted, ch, with_ch))
                for ch in chunks
            ]
            n_r = len(r_sorted)
            nc_all = np.zeros((n_r, n_seg_i), dtype=np.float64)
            td_all = np.zeros((n_r, n_seg_i), dtype=np.float64)
            ch_acc = np.zeros((n_r, n_seg_i), dtype=np.int64) if with_ch else None
            for ch, fut in futs:
                p_nc, p_td, p_ch = fut.result()
                nc_all[:, ch] = p_nc
                td_all[:, ch] = p_td
                if with_ch and ch_acc is not None:
                    ch_acc += p_ch
                if tick_batch is not None:
                    tick_batch(len(ch))
            ch_all = ch_acc.astype(np.float64) if (with_ch and ch_acc is not None) else None
    else:
        d_indptr = np.ascontiguousarray(depth_matrix.indptr, dtype=np.int32)
        d_indices = np.ascontiguousarray(depth_matrix.indices, dtype=np.int32)
        d_data = np.ascontiguousarray(depth_matrix.data, dtype=np.float64)

        _ensure_jit_compiled(
            "_ss_local_chunk",
            _ss_local_chunk,
            m_indptr, m_indices, m_data, d_indptr, d_indices, d_data,
            n_seg_i, r_sorted, np.empty(0, dtype=np.int32), with_ch,
        )

        if n_seg_i < 64 or workers <= 1:
            nc_all, td_all, ch_int = _ss_local_chunk(
                m_indptr, m_indices, m_data, d_indptr, d_indices, d_data, n_seg_i, r_sorted, origins, with_ch
            )
            if tick_batch is not None:
                tick_batch(n_seg_i)
            ch_all = ch_int.astype(np.float64) if with_ch else None
        else:
            n_batches = max(workers, min(workers * 4, max(1, n_seg_i // 64)))
            chunks = [np.ascontiguousarray(c, dtype=np.int32) for c in np.array_split(origins, n_batches) if len(c)]
            ex = _get_executor()
            futs = [
                (
                    ch,
                    ex.submit(
                        _ss_local_chunk,
                        m_indptr, m_indices, m_data, d_indptr, d_indices, d_data, n_seg_i, r_sorted, ch, with_ch,
                    ),
                )
                for ch in chunks
            ]
            n_r = len(r_sorted)
            nc_all = np.zeros((n_r, n_seg_i), dtype=np.float64)
            td_all = np.zeros((n_r, n_seg_i), dtype=np.float64)
            ch_acc = np.zeros((n_r, n_seg_i), dtype=np.int64) if with_ch else None
            for ch, fut in futs:
                p_nc, p_td, p_ch = fut.result()
                nc_all[:, ch] = p_nc
                td_all[:, ch] = p_td
                if with_ch and ch_acc is not None:
                    ch_acc += p_ch
                if tick_batch is not None:
                    tick_batch(len(ch))
            ch_all = ch_acc.astype(np.float64) if (with_ch and ch_acc is not None) else None

    out: Dict[float, Tuple[np.ndarray, np.ndarray, Optional[np.ndarray]]] = {}
    for ri, r in enumerate(r_sorted.tolist()):
        out[r] = (nc_all[ri], td_all[ri], ch_all[ri] if ch_all is not None else None)
    return out


def ss_global_component_fast(
    depth_matrix: Any,
    n_seg: int,
    members: np.ndarray,
    origins: np.ndarray,
    exact_mode: bool,
    scale: float,
    with_choice: bool,
    tick_batch: Optional[Callable[[int], None]] = None,
) -> Tuple[np.ndarray, Optional[np.ndarray]]:
    """Multi-threaded compiled Space Syntax global pass for one connected component."""
    n_seg_i = int(n_seg)
    exact_b = bool(exact_mode)
    with_ch = bool(with_choice)
    scale_f = float(scale)
    orig_i = np.ascontiguousarray(origins, dtype=np.int32)
    n_orig = len(orig_i)
    if n_seg_i <= 0 or n_orig == 0:
        td_empty = np.zeros(0 if exact_b else max(0, n_seg_i), dtype=np.float64)
        ch_empty = np.zeros(max(0, n_seg_i), dtype=np.float64) if with_ch else None
        return td_empty, ch_empty

    d_indptr = np.ascontiguousarray(depth_matrix.indptr, dtype=np.int32)
    d_indices = np.ascontiguousarray(depth_matrix.indices, dtype=np.int32)
    d_data = np.ascontiguousarray(depth_matrix.data, dtype=np.float64)
    mem_i = np.ascontiguousarray(members, dtype=np.int32)

    _ensure_jit_compiled(
        "_ss_global_chunk",
        _ss_global_chunk,
        d_indptr, d_indices, d_data, n_seg_i, mem_i,
        np.empty(0, dtype=np.int32), exact_b, scale_f, with_ch,
    )

    workers = _N_WORKERS
    if n_orig < 32 or workers <= 1:
        td_part, ch_part = _ss_global_chunk(
            d_indptr, d_indices, d_data, n_seg_i, mem_i, orig_i, exact_b, scale_f, with_ch
        )
        if tick_batch is not None:
            tick_batch(n_orig)
        return td_part, (ch_part if with_ch else None)

    n_batches = max(workers, min(workers * 4, max(1, n_orig // 32)))
    chunks = [np.ascontiguousarray(c, dtype=np.int32) for c in np.array_split(orig_i, n_batches) if len(c)]
    ex = _get_executor()
    futs = [
        (
            ch,
            ex.submit(
                _ss_global_chunk,
                d_indptr, d_indices, d_data, n_seg_i, mem_i, ch, exact_b, scale_f, with_ch,
            ),
        )
        for ch in chunks
    ]
    if exact_b:
        td_parts: List[np.ndarray] = []
    else:
        td_acc = np.zeros(n_seg_i, dtype=np.float64)
    ch_acc = np.zeros(n_seg_i, dtype=np.float64) if with_ch else None
    for ch, fut in futs:
        p_td, p_ch = fut.result()
        if exact_b:
            td_parts.append(p_td)
        else:
            td_acc += p_td
        if with_ch and ch_acc is not None:
            ch_acc += p_ch
        if tick_batch is not None:
            tick_batch(len(ch))

    return (np.concatenate(td_parts) if exact_b else td_acc), ch_acc


# ----------------------------------------------------------------------------
# Thread-safe host wrappers for single-threaded compiled kernels
# ----------------------------------------------------------------------------
def subtree_sums_fast(pred: np.ndarray, weights: np.ndarray) -> np.ndarray:
    return _call_jit_safe(
        "subtree_sums_numba",
        subtree_sums_numba,
        np.ascontiguousarray(pred, dtype=np.int32),
        np.ascontiguousarray(weights, dtype=np.float64),
    )


def polyline_batch_stats_fast(
    all_xy: np.ndarray,
    all_ll: np.ndarray,
    offsets: np.ndarray,
    node_xy: np.ndarray,
    seg_a: np.ndarray,
    seg_b: np.ndarray,
    raw_len: np.ndarray,
    tol: float,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    return _call_jit_safe(
        "polyline_batch_stats_numba",
        polyline_batch_stats_numba,
        np.ascontiguousarray(all_xy, dtype=np.float64),
        np.ascontiguousarray(all_ll, dtype=np.float64),
        np.ascontiguousarray(offsets, dtype=np.int64),
        np.ascontiguousarray(node_xy, dtype=np.float64),
        np.ascontiguousarray(seg_a, dtype=np.int64),
        np.ascontiguousarray(seg_b, dtype=np.int64),
        np.ascontiguousarray(raw_len, dtype=np.float64),
        float(tol),
    )


def assemble_transitions_fast(
    n_nodes: int,
    seg_a: np.ndarray,
    seg_b: np.ndarray,
    seg_dir_a: np.ndarray,
    seg_dir_b: np.ndarray,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    tr_from, tr_to, tr_dots = _call_jit_safe(
        "assemble_transitions_numba",
        assemble_transitions_numba,
        int(n_nodes),
        np.ascontiguousarray(seg_a, dtype=np.int64),
        np.ascontiguousarray(seg_b, dtype=np.int64),
        np.ascontiguousarray(seg_dir_a, dtype=np.float64),
        np.ascontiguousarray(seg_dir_b, dtype=np.float64),
    )
    if len(tr_dots) == 0:
        return tr_from, tr_to, np.empty(0, dtype=np.float64)
    tr_defl = 180.0 - np.degrees(np.arccos(np.clip(tr_dots, -1.0, 1.0)))
    return tr_from, tr_to, tr_defl


def _build_undirected_csr_from_graph(
    G: Any,
) -> Optional[Tuple[List[Any], Dict[Any, int], Any, np.ndarray, List[Tuple[int, int]], List[Tuple[Any, Any]]]]:
    """Build symmetric min-length CSR directly from ``G._adj`` (no ``to_undirected()`` copy)."""
    from scipy.sparse import csr_matrix

    nodes = list(G)
    n = len(nodes)
    if n < 2:
        return nodes, {nd: i for i, nd in enumerate(nodes)}, csr_matrix((n, n), dtype=np.float64), np.empty(0, dtype=np.int32), [], []
    node_idx = {node: i for i, node in enumerate(nodes)}

    edge_min: Dict[Tuple[int, int], float] = {}
    self_loops: List[Tuple[Any, Any]] = []
    is_multi = G.is_multigraph()
    adj = G._adj
    if is_multi:
        for u, nbrs in adj.items():
            iu = node_idx[u]
            for v, keydict in nbrs.items():
                iv = node_idx[v]
                for d in keydict.values():
                    w_raw = d.get("length", 1.0)
                    try:
                        w = float(w_raw)
                    except (TypeError, ValueError):
                        return None
                    if not np.isfinite(w) or w <= 0.0:
                        return None
                    if iu == iv:
                        self_loops.append((u, v))
                        continue
                    key = (iu, iv) if iu < iv else (iv, iu)
                    prev = edge_min.get(key)
                    if prev is None or w < prev:
                        edge_min[key] = w
    else:
        for u, nbrs in adj.items():
            iu = node_idx[u]
            for v, d in nbrs.items():
                iv = node_idx[v]
                w_raw = d.get("length", 1.0)
                try:
                    w = float(w_raw)
                except (TypeError, ValueError):
                    return None
                if not np.isfinite(w) or w <= 0.0:
                    return None
                if iu == iv:
                    self_loops.append((u, v))
                    continue
                key = (iu, iv) if iu < iv else (iv, iu)
                prev = edge_min.get(key)
                if prev is None or w < prev:
                    edge_min[key] = w

    m = len(edge_min)
    if m == 0:
        return nodes, node_idx, csr_matrix((n, n), dtype=np.float64), np.empty(0, dtype=np.int32), [], self_loops

    pair_list = list(edge_min.keys())
    lo = np.fromiter((p[0] for p in pair_list), dtype=np.int32, count=m)
    hi = np.fromiter((p[1] for p in pair_list), dtype=np.int32, count=m)
    ws_u = np.fromiter(edge_min.values(), dtype=np.float64, count=m)
    eids_u = np.arange(m, dtype=np.int32)

    rows = np.concatenate((lo, hi))
    cols = np.concatenate((hi, lo))
    vals = np.concatenate((ws_u, ws_u))
    csr_w = csr_matrix((vals, (rows, cols)), shape=(n, n))
    csr_e = csr_matrix((np.concatenate((eids_u, eids_u)) + 1, (rows, cols)), shape=(n, n))
    edge_ids = (csr_e.data - 1).astype(np.int32)
    return nodes, node_idx, csr_w, edge_ids, pair_list, self_loops


def edge_betweenness_for_multigraph(
    G_undir: Any,
    k_samples: Optional[int] = None,
    seed: int = 42,
) -> Optional[Dict[Tuple[Any, Any], float]]:
    """Compiled weighted Brandes edge betweenness matching NetworkX on an undirected (Multi)Graph.

    Returns ``{tuple(sorted((u, v))): score}`` or ``None`` if any edge weight is
    missing/non-positive or SciPy/Numba is unavailable (caller falls back to NetworkX).
    """
    if not HAS_NUMBA:
        return None
    import networkx as nx
    from scipy.sparse.csgraph import connected_components

    built = _build_undirected_csr_from_graph(G_undir)
    if built is None:
        return None
    nodes, node_idx, csr_w, edge_ids, pair_list, self_loops = built
    n = len(nodes)
    m = len(pair_list)
    if n < 2:
        return {}
    if m == 0:
        return {tuple(sorted(pair)): 0.0 for pair in self_loops}

    exact_all = k_samples is None or k_samples >= n
    if exact_all:
        n_comp, labels = connected_components(csr_w, directed=False)
        sizes = np.bincount(labels, minlength=n_comp)
        comp_sizes = sizes[labels].astype(np.int64)
        sources = np.arange(n, dtype=np.int32)
    else:
        comp_sizes = None
        sampled_nodes = nx.utils.create_py_random_state(seed).sample(nodes, int(k_samples))
        sources = np.fromiter((node_idx[nd] for nd in sampled_nodes), dtype=np.int32, count=len(sampled_nodes))

    bc = brandes_edge_betweenness_fast(
        csr_w.indptr, csr_w.indices, csr_w.data, edge_ids,
        sources, n, m, exact_all_sources=exact_all, comp_sizes=comp_sizes,
    )

    out: Dict[Tuple[Any, Any], float] = {}
    for eid, (iu, iv) in enumerate(pair_list):
        nu, nv = nodes[iu], nodes[iv]
        out[(nu, nv) if nu <= nv else (nv, nu)] = float(bc[eid])
    for u, v in self_loops:
        out.setdefault((u, v) if u <= v else (v, u), 0.0)
    return out


def closeness_and_betweenness_fast(
    G: Any,
    k_samples: Optional[int],
    seed: int,
    exact_closeness_threshold: int,
    closeness_k_pivots: int,
) -> Optional[Tuple[Dict[Any, float], str, Dict[Tuple[Any, Any], float]]]:
    """Fused single-CSR weighted Closeness (on LCC) + Brandes Edge Betweenness directly on ``G``.

    Eliminates ``G.to_undirected()``, ``nx.connected_components()``, ``G.subgraph()``,
    and duplicate CSR builds. When both closeness and betweenness are exact, computes
    both metrics in ONE shared 2-core Brandes pass!
    Returns ``None`` on invalid/non-positive edge lengths so caller falls back cleanly.
    """
    if not HAS_NUMBA:
        return None
    import networkx as nx
    from scipy.sparse.csgraph import connected_components

    built = _build_undirected_csr_from_graph(G)
    if built is None:
        return None
    nodes, node_idx, csr_w, edge_ids, pair_list, self_loops = built
    n = len(nodes)
    m = len(pair_list)

    closeness: Dict[Any, float] = {nd: 0.0 for nd in nodes}
    if n < 2 or m == 0:
        bc_empty = {((u, v) if u <= v else (v, u)): 0.0 for u, v in self_loops}
        return closeness, "trivial", bc_empty

    n_comp, labels = connected_components(csr_w, directed=False)
    sizes = np.bincount(labels, minlength=n_comp)
    lcc_label = int(np.argmax(sizes))
    n_lcc = int(sizes[lcc_label])

    exact_bc = k_samples is None or k_samples >= n
    exact_close = n_lcc <= int(exact_closeness_threshold)

    if n_lcc < 2:
        close_method = "trivial"
        comp_sizes = sizes[labels].astype(np.int64) if exact_bc else None
        if exact_bc:
            sources = np.arange(n, dtype=np.int32)
        else:
            sampled_nodes = nx.utils.create_py_random_state(seed).sample(nodes, int(k_samples))
            sources = np.fromiter((node_idx[nd] for nd in sampled_nodes), dtype=np.int32, count=len(sampled_nodes))
        bc = brandes_edge_betweenness_fast(
            csr_w.indptr, csr_w.indices, csr_w.data, edge_ids,
            sources, n, m, exact_all_sources=exact_bc, comp_sizes=comp_sizes,
        )
    elif exact_bc and exact_close:
        # FUSED SINGLE-PASS: 1 peel + 1 Brandes pass yields BOTH exact BC and exact LCC closeness!
        indptr_i = np.ascontiguousarray(csr_w.indptr, dtype=np.int32)
        indices_i = np.ascontiguousarray(csr_w.indices, dtype=np.int32)
        weights_f = np.ascontiguousarray(csr_w.data, dtype=np.float64)
        edge_ids_i = np.ascontiguousarray(edge_ids, dtype=np.int32)
        comp_sizes = sizes[labels].astype(np.int64)

        (
            c_indptr, c_indices, c_weights, c_eids,
            core_orig, core_weight, core_tree_dist,
            peel_u, peel_p, peel_w, peel_eid, peel_sub, n_peel,
        ) = _call_jit_safe("_peel_one_core", _peel_one_core, indptr_i, indices_i, weights_f, edge_ids_i, n)

        bc = np.zeros(m, dtype=np.float64)
        for k in range(n_peel):
            u = int(peel_u[k])
            su = float(peel_sub[k])
            nc_u = float(comp_sizes[u])
            bc[peel_eid[k]] += 2.0 * su * (nc_u - su)

        n_core = len(core_weight)
        core_sources = np.ascontiguousarray(np.flatnonzero(np.diff(c_indptr) > 0), dtype=np.int32)
        core_close_sums = np.zeros(n_core, dtype=np.float64)

        if len(core_sources) > 0:
            _ensure_jit_compiled(
                "_brandes_edge_bc_chunk",
                _brandes_edge_bc_chunk,
                c_indptr, c_indices, c_weights, c_eids, core_weight,
                np.empty(0, dtype=np.int32), n_core, m, True,
            )
            chunks = _split_chunks(core_sources, min_chunk=16)
            if len(chunks) <= 1:
                part_bc, part_cl = _brandes_edge_bc_chunk(
                    c_indptr, c_indices, c_weights, c_eids, core_weight, core_sources, n_core, m, True
                )
                bc += part_bc
                core_close_sums[core_sources] = part_cl
            else:
                ex = _get_executor()
                futs = [
                    (
                        ch,
                        ex.submit(
                            _brandes_edge_bc_chunk,
                            c_indptr, c_indices, c_weights, c_eids, core_weight, ch, n_core, m, True,
                        ),
                    )
                    for ch in chunks
                ]
                for ch, fut in futs:
                    p_bc, p_cl = fut.result()
                    bc += p_bc
                    core_close_sums[ch] = p_cl

        bc *= 1.0 / (float(n) * float(n - 1))

        # Reconstruct exact LCC closeness sums from fused core sums + LCC tree distances
        lcc_core_mask = labels[core_orig] == lcc_label
        lcc_total_td = float(core_tree_dist[lcc_core_mask].sum())
        sums_full = np.full(n, np.inf, dtype=np.float64)
        lcc_core_idx = np.flatnonzero(lcc_core_mask)
        sums_full[core_orig[lcc_core_idx]] = core_close_sums[lcc_core_idx] + lcc_total_td
        n_lcc_f = float(n_lcc)
        for k in range(n_peel - 1, -1, -1):
            u = int(peel_u[k])
            if labels[u] == lcc_label:
                p = int(peel_p[k])
                sums_full[u] = sums_full[p] + (n_lcc_f - 2.0 * float(peel_sub[k])) * peel_w[k]

        lcc_idx = np.flatnonzero(labels == lcc_label)
        lcc_sums = sums_full[lcc_idx]
        with np.errstate(divide="ignore", invalid="ignore"):
            scores = np.where(np.isfinite(lcc_sums) & (lcc_sums > 0), (n_lcc - 1) / lcc_sums, 0.0)
        for gi, sc_val in zip(lcc_idx.tolist(), scores.tolist()):
            closeness[nodes[gi]] = sc_val
        close_method = "exact-scipy"
    else:
        # Shared single CSR for both closeness (on LCC) and Brandes BC (k-sample or exact)
        if n_lcc == n:
            lcc_csr = csr_w
            lcc_idx = np.arange(n, dtype=np.int32)
        else:
            lcc_idx = np.flatnonzero(labels == lcc_label)
            lcc_csr = csr_w[lcc_idx][:, lcc_idx].tocsr()

        if exact_close:
            sums = closeness_exact_fast(lcc_csr.indptr, lcc_csr.indices, lcc_csr.data, n_lcc)
            k_eff = n_lcc - 1
            close_method = "exact-scipy"
        else:
            k_piv = min(int(closeness_k_pivots), n_lcc)
            rng = np.random.default_rng(42)
            pivots = rng.choice(n_lcc, size=k_piv, replace=False)
            sums = closeness_pivot_fast(lcc_csr.indptr, lcc_csr.indices, lcc_csr.data, pivots, n_lcc)
            k_eff = k_piv
            close_method = "pivot-approx"

        with np.errstate(divide="ignore", invalid="ignore"):
            scores = np.where(np.isfinite(sums) & (sums > 0), k_eff / sums, 0.0)
        for gi, sc_val in zip(lcc_idx.tolist(), scores.tolist()):
            closeness[nodes[gi]] = sc_val

        if exact_bc:
            comp_sizes = sizes[labels].astype(np.int64)
            sources = np.arange(n, dtype=np.int32)
        else:
            comp_sizes = None
            sampled_nodes = nx.utils.create_py_random_state(seed).sample(nodes, int(k_samples))
            sources = np.fromiter((node_idx[nd] for nd in sampled_nodes), dtype=np.int32, count=len(sampled_nodes))

        bc = brandes_edge_betweenness_fast(
            csr_w.indptr, csr_w.indices, csr_w.data, edge_ids,
            sources, n, m, exact_all_sources=exact_bc, comp_sizes=comp_sizes,
        )

    bc_out: Dict[Tuple[Any, Any], float] = {}
    for eid, (iu, iv) in enumerate(pair_list):
        nu, nv = nodes[iu], nodes[iv]
        bc_out[(nu, nv) if nu <= nv else (nv, nu)] = float(bc[eid])
    for u, v in self_loops:
        bc_out.setdefault((u, v) if u <= v else (v, u), 0.0)
    return closeness, close_method, bc_out


def suggest_shortcut_fast(
    metric_matrix: Any,
    seg_mid_xy: np.ndarray,
    shown: np.ndarray,
    origins: np.ndarray,
    lo: float,
    hi: float,
    min_detour: float,
) -> Tuple[int, float, int, int, float, float]:
    return _call_jit_safe(
        "suggest_shortcut_numba",
        suggest_shortcut_numba,
        np.ascontiguousarray(metric_matrix.indptr, dtype=np.int32),
        np.ascontiguousarray(metric_matrix.indices, dtype=np.int32),
        np.ascontiguousarray(metric_matrix.data, dtype=np.float64),
        np.ascontiguousarray(seg_mid_xy, dtype=np.float64),
        np.ascontiguousarray(shown, dtype=np.int32),
        np.ascontiguousarray(origins, dtype=np.int32),
        float(lo),
        float(hi),
        float(min_detour),
    )


def parcel_label_stats_fast(
    labels: np.ndarray,
    n: int,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    return _call_jit_safe(
        "parcel_label_stats_numba",
        parcel_label_stats_numba,
        np.ascontiguousarray(labels, dtype=np.int32),
        int(n),
    )


def plan_tile_shares_fast(
    rgba: np.ndarray,
    lut: np.ndarray,
    n_classes: int,
    cells: int,
    alpha_threshold: int,
) -> Tuple[np.ndarray, int, int, int, np.ndarray, np.ndarray]:
    return _call_jit_safe(
        "plan_tile_shares_numba",
        plan_tile_shares_numba,
        np.ascontiguousarray(rgba, dtype=np.uint8),
        np.ascontiguousarray(lut, dtype=np.int8),
        int(n_classes),
        int(cells),
        int(alpha_threshold),
    )


def classify_colors_fast(
    rgba: np.ndarray,
    legend_rgb: np.ndarray,
    tolerance: float,
    alpha_threshold: int,
) -> np.ndarray:
    return _call_jit_safe(
        "classify_colors_numba",
        classify_colors_numba,
        np.ascontiguousarray(rgba, dtype=np.uint8),
        np.ascontiguousarray(legend_rgb, dtype=np.float64),
        float(tolerance),
        int(alpha_threshold),
    )


def network_flat_pieces_fast(
    seg_xy: Sequence[np.ndarray],
    seg_len: np.ndarray,
) -> Tuple[List[np.ndarray], np.ndarray, Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]]:
    """Batched segment arc-lengths, scale factors, and flat straight pieces for ``add_new_roads``."""
    n_seg = len(seg_xy)
    if n_seg == 0:
        empty2 = np.empty((0, 2), dtype=np.float64)
        return [], np.empty(0, dtype=np.float64), (empty2, empty2, np.empty(0, dtype=np.int64), np.empty(0, dtype=np.float64))
    counts = np.fromiter((len(a) for a in seg_xy), dtype=np.int64, count=n_seg)
    offsets = np.empty(n_seg + 1, dtype=np.int64)
    offsets[0] = 0
    np.cumsum(counts, out=offsets[1:])
    all_xy = np.ascontiguousarray(np.vstack(seg_xy), dtype=np.float64)
    all_cum, scales, p0, p1, owner, t0 = _call_jit_safe(
        "network_flat_pieces_numba",
        network_flat_pieces_numba,
        all_xy,
        offsets,
        np.ascontiguousarray(seg_len, dtype=np.float64),
    )
    cums = [all_cum[offsets[s]:offsets[s + 1]] for s in range(n_seg)]
    return cums, scales, (p0, p1, owner, t0)


def nearest_piece_fast(
    pieces: Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray],
    p: np.ndarray,
) -> Optional[Tuple[int, float, float]]:
    """Zero-allocation compiled ``_nearest_piece`` for ``add_new_roads``."""
    p0, p1, owner, t0 = pieces
    if len(p0) == 0:
        return None
    ow, arc, gap = _call_jit_safe(
        "nearest_piece_numba",
        nearest_piece_numba,
        np.ascontiguousarray(p0, dtype=np.float64),
        np.ascontiguousarray(p1, dtype=np.float64),
        np.ascontiguousarray(owner, dtype=np.int64),
        np.ascontiguousarray(t0, dtype=np.float64),
        float(p[0]),
        float(p[1]),
    )
    if ow < 0:
        return None
    return int(ow), float(arc), float(gap)


def crossings_fast(
    pieces: Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray],
    xy: np.ndarray,
    cum: np.ndarray,
) -> List[Tuple[float, int, float]]:
    """Zero-allocation compiled ``_crossings`` for ``add_new_roads``."""
    p0, p1, owner, t0 = pieces
    if len(p0) == 0 or len(xy) < 2:
        return []
    tr, ow, to = _call_jit_safe(
        "crossings_numba",
        crossings_numba,
        np.ascontiguousarray(p0, dtype=np.float64),
        np.ascontiguousarray(p1, dtype=np.float64),
        np.ascontiguousarray(owner, dtype=np.int64),
        np.ascontiguousarray(t0, dtype=np.float64),
        np.ascontiguousarray(xy, dtype=np.float64),
        np.ascontiguousarray(cum, dtype=np.float64),
    )
    if len(tr) == 0:
        return []
    return sorted(zip(tr.tolist(), ow.tolist(), to.tolist()))


def undirected_length_graph(G: Any) -> Any:
    """Project a directed ``(Multi)DiGraph`` to an undirected ``(Multi)Graph`` carrying only ``length``.

    Preserves the exact node order and ``G._adj`` edge-overwrite order of ``G.to_undirected()``
    while avoiding ``copy.deepcopy`` on thousands of Shapely ``LineString`` geometries.
    """
    if not G.is_directed():
        return G
    import networkx as nx

    if G.is_multigraph():
        H = nx.MultiGraph()
        H.add_nodes_from(G.nodes)
        for u, nbrs in G._adj.items():
            for v, keydict in nbrs.items():
                for k, d in keydict.items():
                    if "length" in d:
                        H.add_edge(u, v, key=k, length=d["length"])
                    else:
                        H.add_edge(u, v, key=k)
        return H
    H_simple = nx.Graph()
    H_simple.add_nodes_from(G.nodes)
    for u, nbrs in G._adj.items():
        for v, d in nbrs.items():
            if "length" in d:
                H_simple.add_edge(u, v, length=d["length"])
            else:
                H_simple.add_edge(u, v)
    return H_simple


def parse_kml_coordinates_fast(coord_text: str) -> List[List[float]]:
    """C-accelerated KML ``<coordinates>`` block parser with 100% identical fallback."""
    tokens = coord_text.split()
    n_tok = len(tokens)
    if n_tok == 0:
        return []
    first_commas = tokens[0].count(",")
    if first_commas in (1, 2) and coord_text.count(",") == n_tok * first_commas:
        cols = first_commas + 1
        arr = np.fromstring(coord_text.replace(",", " "), dtype=np.float64, sep=" ")
        if len(arr) == n_tok * cols:
            return arr.reshape(n_tok, cols)[:, :2].tolist()
    coords: List[List[float]] = []
    for token in tokens:
        parts = token.split(",")
        if len(parts) >= 2:
            try:
                coords.append([float(parts[0]), float(parts[1])])
            except ValueError:
                continue
    return coords


def _batch_parse_kml_blocks(blocks: List[str]) -> List[List[List[float]]]:
    """Batch-parse thousands of uniform KML ``<coordinates>`` blocks with one C ``np.fromstring`` call."""
    if not blocks:
        return []
    fast_chunks: List[str] = []
    fast_meta: List[Tuple[int, int, int]] = []  # (block_idx, n_tok, cols)
    results: List[Optional[List[List[float]]]] = [None] * len(blocks)

    for idx, txt in enumerate(blocks):
        tokens = txt.split()
        n_tok = len(tokens)
        if n_tok == 0:
            results[idx] = []
            continue
        fc = tokens[0].count(",")
        if fc in (1, 2) and txt.count(",") == n_tok * fc:
            fast_chunks.append(txt)
            fast_meta.append((idx, n_tok, fc + 1))
        else:
            results[idx] = parse_kml_coordinates_fast(txt)

    if fast_chunks:
        expected = sum(nt * cols for _, nt, cols in fast_meta)
        joined = " ".join(fast_chunks).replace(",", " ")
        arr = np.fromstring(joined, dtype=np.float64, sep=" ")
        if len(arr) == expected:
            pos = 0
            # Fast path when all blocks have the same column count (standard KML uses 3: lon,lat,alt)
            cols_set = {cols for _, _, cols in fast_meta}
            if len(cols_set) == 1:
                cols = next(iter(cols_set))
                xy_all = arr.reshape(-1, cols)[:, :2].tolist()
                for idx, nt, _ in fast_meta:
                    results[idx] = xy_all[pos:pos + nt]
                    pos += nt
            else:
                for idx, nt, cols in fast_meta:
                    n_vals = nt * cols
                    results[idx] = arr[pos:pos + n_vals].reshape(nt, cols)[:, :2].tolist()
                    pos += n_vals
        else:
            for idx, _, _ in fast_meta:
                results[idx] = parse_kml_coordinates_fast(blocks[idx])

    return [r if r is not None else [] for r in results]


def fast_parse_kml_file(kml_path: Any, kml_ns: str = "http://www.opengis.net/kml/2.2") -> Optional[Dict[str, Any]]:
    """Fast batched KML parser producing 100% identical GeoJSON FeatureCollection."""
    import xml.etree.ElementTree as ET

    if not os.path.exists(kml_path):
        return None
    try:
        tree = ET.parse(str(kml_path))
        root = tree.getroot()
    except ET.ParseError:
        return None

    ls_tag = f"{{{kml_ns}}}LineString"
    poly_tag = f"{{{kml_ns}}}Polygon"
    coord_tag = f"{{{kml_ns}}}coordinates"
    outer_path = f"{{{kml_ns}}}outerBoundaryIs/{{{kml_ns}}}LinearRing/{{{kml_ns}}}coordinates"

    ls_blocks: List[str] = []
    for ls_el in root.iter(ls_tag):
        coord_el = ls_el.find(coord_tag)
        if coord_el is not None and coord_el.text:
            ls_blocks.append(coord_el.text)

    poly_blocks: List[str] = []
    for poly_el in root.iter(poly_tag):
        outer = poly_el.find(outer_path)
        if outer is not None and outer.text:
            poly_blocks.append(outer.text)

    features: List[Dict[str, Any]] = []
    for coords in _batch_parse_kml_blocks(ls_blocks):
        if len(coords) >= 2:
            features.append({
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": coords},
                "properties": {},
            })
    for coords in _batch_parse_kml_blocks(poly_blocks):
        if len(coords) >= 4:
            features.append({
                "type": "Feature",
                "geometry": {"type": "Polygon", "coordinates": [coords]},
                "properties": {},
            })
    if not features:
        return None
    return {"type": "FeatureCollection", "features": features}


def _exact_py_round_flat(stacked_lonlat: np.ndarray, decimals: int) -> List[float]:
    """Vectorized rounding guaranteed 100% bit-identical to CPython ``round(x, decimals)``.

    Uses C ``np.round`` for >98% of floats and falls back to CPython ``round`` ONLY on
    values within ``1e-6`` of a half-way decimal boundary where binary scaling can tie.
    """
    flat_raw = stacked_lonlat[:, ::-1].ravel()
    scale = 10.0 ** int(decimals)
    rounded = np.round(flat_raw, int(decimals))
    scaled = flat_raw * scale
    frac = scaled - np.floor(scaled)
    ties = np.flatnonzero(np.abs(frac - 0.5) < 1e-6)
    out = rounded.tolist()
    if len(ties):
        py_round = round
        dec = int(decimals)
        raw_list = flat_raw[ties].tolist()
        for idx, v in zip(ties.tolist(), raw_list):
            out[idx] = py_round(v, dec)
    return out


def fast_build_railway_compact(railway_geojson: Dict[str, Any], decimals: int = 5) -> Tuple[str, str]:
    """Pack railway LineString/Polygon features into exact 5-dp flat lat/lon JSON arrays.

    100% byte-for-byte identical to ``_build_railway_compact`` while ~5–10× faster cold.
    """
    ls_parts: List[Any] = []
    ls_counts: List[int] = []
    poly_parts: List[Any] = []
    poly_counts: List[int] = []

    for feat in railway_geojson.get("features") or ():
        geom = feat.get("geometry") or {}
        gtype = geom.get("type")
        coords = geom.get("coordinates")
        if not coords:
            continue
        if gtype == "LineString":
            if len(coords) >= 2:
                ls_parts.append(coords)
                ls_counts.append(len(coords))
        elif gtype == "Polygon":
            ring = coords[0] if coords else ()
            if len(ring) >= 3:
                poly_parts.append(ring)
                poly_counts.append(len(ring))

    dumps = json.dumps

    def _pack(parts: List[Any], counts: List[int]) -> str:
        if not parts:
            return "[]"
        flat_all = _exact_py_round_flat(np.asarray([pt for seg in parts for pt in seg], dtype=np.float64), decimals)
        rows: List[List[float]] = []
        pos = 0
        append = rows.append
        for cnt in counts:
            n2 = cnt * 2
            append(flat_all[pos:pos + n2])
            pos += n2
        return dumps(rows, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")

    return _pack(ls_parts, ls_counts), _pack(poly_parts, poly_counts)


# ----------------------------------------------------------------------------
# Process-wide read-only memoization (bounded, mtime/identity safe)
# ----------------------------------------------------------------------------
_BUNDLED_GRAPH_CACHE: Dict[Tuple[Any, ...], Tuple[Any, str]] = {}
_DEMO_NET_CACHE: Dict[Tuple[Any, ...], Tuple[Any, str, Any]] = {}
_RAILWAY_BUNDLE_CACHE: Dict[Tuple[Any, ...], Tuple[Dict[str, Any], str, str]] = {}
_DISK_GRAPH_CACHE: "OrderedDict[Tuple[Any, ...], Any]" = OrderedDict()
_NET_FLAT_JSON_CACHE: "OrderedDict[Tuple[int, int], Tuple[Any, Tuple[str, ...]]]" = OrderedDict()
_NET_GEO_JSON_CACHE: "OrderedDict[Tuple[int, int], Tuple[Any, Tuple[str, ...]]]" = OrderedDict()
_NET_LABEL_JSON_CACHE: "OrderedDict[int, Tuple[Any, Tuple[str, ...]]]" = OrderedDict()
_SS_RESULT_CACHE: "OrderedDict[Tuple[Any, ...], Tuple[Any, Any]]" = OrderedDict()
_ANCHOR_RESULT_CACHE: "OrderedDict[Tuple[Any, ...], Tuple[Any, Any]]" = OrderedDict()
_S2_STAC_RAW_CACHE: "OrderedDict[Tuple[str, float, float], Tuple[float, List[Dict[str, Any]]]]" = OrderedDict()
_MEMO_LOCK = threading.Lock()


def cached_bundled_graph(
    zip_path: Any,
    max_bytes: int,
    loader: Callable[[], Tuple[Optional[Any], str, Optional[str]]],
) -> Tuple[Optional[Any], str, Optional[str]]:
    """Memoize ``load_bundled_graph()`` keyed on resolved path, mtime_ns, file size, and byte cap."""
    try:
        st_info = os.stat(zip_path)
        key = (os.path.abspath(os.fspath(zip_path)), st_info.st_mtime_ns, st_info.st_size, int(max_bytes))
    except OSError:
        return loader()
    with _MEMO_LOCK:
        hit = _BUNDLED_GRAPH_CACHE.get(key)
    if hit is not None:
        return hit[0], hit[1], None
    graph, source, error = loader()
    if graph is not None and error is None:
        with _MEMO_LOCK:
            if len(_BUNDLED_GRAPH_CACHE) >= 4:
                _BUNDLED_GRAPH_CACHE.clear()
            _BUNDLED_GRAPH_CACHE[key] = (graph, source)
    return graph, source, error


def cached_demo_network(
    zip_path: Any,
    max_bytes: int,
    simplify_tol: float,
    builder: Callable[[], Tuple[Optional[Any], str, Optional[str], Optional[Any]]],
) -> Tuple[Optional[Any], str, Optional[str], Optional[Any]]:
    """Memoize ``(graph, source, error, SegmentNetwork)`` for the immutable bundled Chiang Khong demo."""
    try:
        st_info = os.stat(zip_path)
        key = (
            os.path.abspath(os.fspath(zip_path)),
            st_info.st_mtime_ns,
            st_info.st_size,
            int(max_bytes),
            float(simplify_tol),
        )
    except OSError:
        return builder()
    with _MEMO_LOCK:
        hit = _DEMO_NET_CACHE.get(key)
    if hit is not None:
        return hit[0], hit[1], None, hit[2]
    graph, source, error, net = builder()
    if graph is not None and net is not None and error is None:
        with _MEMO_LOCK:
            if len(_DEMO_NET_CACHE) >= 4:
                _DEMO_NET_CACHE.clear()
            _DEMO_NET_CACHE[key] = (graph, source, net)
    return graph, source, error, net


def cached_railway_bundle(
    kml_path: Any,
    parse_fn: Callable[[], Optional[Dict[str, Any]]],
    build_fn: Callable[[Dict[str, Any]], Tuple[str, str]],
) -> Optional[Tuple[Dict[str, Any], str, str]]:
    """Process-wide mtime+size memoization of the bundled railway GeoJSON + compact JSON arrays."""
    try:
        st_info = os.stat(kml_path)
        key = (os.path.abspath(os.fspath(kml_path)), st_info.st_mtime_ns, st_info.st_size)
    except OSError:
        return None
    with _MEMO_LOCK:
        hit = _RAILWAY_BUNDLE_CACHE.get(key)
    if hit is not None:
        return hit
    gj = parse_fn()
    if not (gj and gj.get("features")):
        return None
    lines_json, polys_json = build_fn(gj)
    bundle = (gj, lines_json, polys_json)
    with _MEMO_LOCK:
        if len(_RAILWAY_BUNDLE_CACHE) >= 2:
            _RAILWAY_BUNDLE_CACHE.clear()
        _RAILWAY_BUNDLE_CACHE[key] = bundle
    return bundle


def cached_disk_graph(
    cache_file: Any,
    loader: Callable[[], Optional[Any]],
) -> Optional[Any]:
    """Process-wide bounded LRU cache for disk-cached OSM graphs keyed by ``(path, mtime_ns, size)``.

    Returns a lightweight shallow wrapper with a fresh ``.graph`` dict copy so metadata
    assignments like ``G.graph["osm_source"] = "cache"`` never mutate cached entries.
    """
    try:
        st_info = os.stat(cache_file)
        key = (os.path.abspath(os.fspath(cache_file)), st_info.st_mtime_ns, st_info.st_size)
    except OSError:
        return None
    with _MEMO_LOCK:
        hit = _DISK_GRAPH_CACHE.get(key)
        if hit is not None:
            _DISK_GRAPH_CACHE.move_to_end(key)
    if hit is not None:
        g_copy = hit.copy(as_view=False) if len(hit) <= 0 else _shallow_graph_meta_copy(hit)
        return g_copy
    graph = loader()
    if graph is not None:
        with _MEMO_LOCK:
            _DISK_GRAPH_CACHE[key] = graph
            _DISK_GRAPH_CACHE.move_to_end(key)
            while len(_DISK_GRAPH_CACHE) > 8:
                _DISK_GRAPH_CACHE.popitem(last=False)
        return _shallow_graph_meta_copy(graph)
    return None


def _shallow_graph_meta_copy(G: Any) -> Any:
    """Create a zero-copy NetworkX graph wrapper sharing adjacency dicts with a fresh ``.graph`` dict."""
    cls = G.__class__
    out = cls.__new__(cls)
    out.__dict__.update(G.__dict__)
    out.graph = dict(G.graph)
    return out


def clear_disk_graph_cache() -> None:
    with _MEMO_LOCK:
        _DISK_GRAPH_CACHE.clear()


def cached_net_flat_jsons(net: Any, map_decimals: int = 5) -> Tuple[str, ...]:
    """Lazily pre-serialize per-segment 5-dp flat ``[lat,lon,...]`` strings once per ``SegmentNetwork``."""
    dec = int(map_decimals)
    key = (id(net), dec)
    with _MEMO_LOCK:
        hit = _NET_FLAT_JSON_CACHE.get(key)
        if hit is not None and hit[0] is net:
            _NET_FLAT_JSON_CACHE.move_to_end(key)
            return hit[1]

    seg_ll = net.seg_lonlat
    n_seg = len(seg_ll)
    if n_seg == 0:
        return ()

    counts = [len(p) for p in seg_ll]
    stacked = np.vstack(seg_ll)
    flat_latlon = np.round(stacked[:, ::-1], dec).ravel().tolist()
    dumps = json.dumps
    flat_jsons: List[str] = []
    pos_fl = 0
    append_f = flat_jsons.append
    for cnt in counts:
        n2 = cnt * 2
        append_f(dumps(flat_latlon[pos_fl:pos_fl + n2], separators=(",", ":")))
        pos_fl += n2

    res_flat = tuple(flat_jsons)
    with _MEMO_LOCK:
        _NET_FLAT_JSON_CACHE[key] = (net, res_flat)
        _NET_FLAT_JSON_CACHE.move_to_end(key)
        while len(_NET_FLAT_JSON_CACHE) > 8:
            _NET_FLAT_JSON_CACHE.popitem(last=False)
    return res_flat


def cached_net_geo_jsons(net: Any, geo_decimals: int = 6) -> Tuple[str, ...]:
    """Lazily pre-serialize per-segment 6-dp GeoJSON ``[[lon, lat], ...]`` strings once per ``SegmentNetwork``."""
    dec = int(geo_decimals)
    key = (id(net), dec)
    with _MEMO_LOCK:
        hit = _NET_GEO_JSON_CACHE.get(key)
        if hit is not None and hit[0] is net:
            _NET_GEO_JSON_CACHE.move_to_end(key)
            return hit[1]

    seg_ll = net.seg_lonlat
    n_seg = len(seg_ll)
    if n_seg == 0:
        return ()

    counts = [len(p) for p in seg_ll]
    stacked = np.vstack(seg_ll)
    geo_lonlat = np.round(stacked, dec).tolist()
    dumps = json.dumps
    geo_jsons: List[str] = []
    pos_pt = 0
    append_g = geo_jsons.append
    for cnt in counts:
        append_g(dumps(geo_lonlat[pos_pt:pos_pt + cnt]))
        pos_pt += cnt

    res_geo = tuple(geo_jsons)
    with _MEMO_LOCK:
        _NET_GEO_JSON_CACHE[key] = (net, res_geo)
        _NET_GEO_JSON_CACHE.move_to_end(key)
        while len(_NET_GEO_JSON_CACHE) > 8:
            _NET_GEO_JSON_CACHE.popitem(last=False)
    return res_geo


def cached_net_escaped_labels(net: Any) -> Tuple[str, ...]:
    """Pre-serialize JSON-encoded HTML-escaped segment labels once per ``SegmentNetwork``."""
    key = id(net)
    with _MEMO_LOCK:
        hit = _NET_LABEL_JSON_CACHE.get(key)
        if hit is not None and hit[0] is net:
            _NET_LABEL_JSON_CACHE.move_to_end(key)
            return hit[1]

    dumps = json.dumps
    esc = _html_escape
    names = net.seg_name
    hws = net.seg_highway
    labels = tuple(
        dumps(
            esc(f"{name or '(ไม่มีชื่อ)'} · {kind}" if kind else (name or "(ไม่มีชื่อ)")),
            ensure_ascii=False,
            separators=(",", ":"),
        ).replace("</", "<\\/")
        for name, kind in zip(names, hws)
    )
    with _MEMO_LOCK:
        _NET_LABEL_JSON_CACHE[key] = (net, labels)
        _NET_LABEL_JSON_CACHE.move_to_end(key)
        while len(_NET_LABEL_JSON_CACHE) > 8:
            _NET_LABEL_JSON_CACHE.popitem(last=False)
    return labels


def cached_net_coord_jsons(
    net: Any,
    map_decimals: int = 5,
    geo_decimals: int = 6,
) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    """Backward-compatible wrapper returning both 5-dp flat and 6-dp GeoJSON coordinate tuples."""
    return cached_net_flat_jsons(net, map_decimals), cached_net_geo_jsons(net, geo_decimals)


def fast_segment_geojson_features(
    net: Any,
    columns: Dict[str, Sequence[Any]],
    mask: Optional[np.ndarray] = None,
    precision: int = 6,
) -> List[str]:
    """Serialize masked segment GeoJSON Feature strings reusing cached 6-dp coordinates.

    Output parses to the exact same objects as ``[json.dumps(f, ensure_ascii=False) for f in
    segments_geojson(net, columns, mask, precision)["features"]]`` at ~10× higher speed.
    """
    rows = np.arange(net.n_segments) if mask is None else np.flatnonzero(mask)
    if len(rows) == 0:
        return []
    row_list = rows.tolist()
    geo_jsons = cached_net_geo_jsons(net, precision)
    dumps = json.dumps
    col_names = list(columns.keys())
    col_lists: List[List[Any]] = []
    for name in col_names:
        col = columns[name]
        if isinstance(col, np.ndarray):
            sub = col[rows]
            if np.issubdtype(sub.dtype, np.floating):
                vals = sub.tolist()
                if not np.isfinite(sub).all():
                    inf_p, inf_n = float("inf"), float("-inf")
                    vals = [None if (v != v or v == inf_p or v == inf_n) else v for v in vals]
                col_lists.append(vals)
            else:
                col_lists.append(sub.tolist())
        else:
            out_col: List[Any] = []
            for s in row_list:
                v = col[s]
                if isinstance(v, np.generic):
                    v = v.item()
                if isinstance(v, float) and not np.isfinite(v):
                    v = None
                out_col.append(v)
            col_lists.append(out_col)

    out: List[str] = []
    append = out.append
    n_cols = len(col_names)
    for idx, s in enumerate(row_list):
        props: Dict[str, Any] = {"segment": s}
        for ci in range(n_cols):
            props[col_names[ci]] = col_lists[ci][idx]
        append(
            '{"type": "Feature", "geometry": {"type": "LineString", "coordinates": '
            + geo_jsons[s]
            + '}, "properties": '
            + dumps(props, ensure_ascii=False)
            + "}"
        )
    return out


def cached_analyse_network(
    net: Any,
    params_key: Tuple[Any, ...],
    compute_fn: Callable[[], Any],
    copy_fn: Callable[[Any], Any],
) -> Any:
    """Process-wide bounded LRU cache for ``analyse_network`` always returning a fresh copied result."""
    key = (id(net), params_key)
    with _MEMO_LOCK:
        hit = _SS_RESULT_CACHE.get(key)
        if hit is not None and hit[0] is net:
            _SS_RESULT_CACHE.move_to_end(key)
            return copy_fn(hit[1])
    res = compute_fn()
    with _MEMO_LOCK:
        _SS_RESULT_CACHE[key] = (net, res)
        _SS_RESULT_CACHE.move_to_end(key)
        while len(_SS_RESULT_CACHE) > 16:
            _SS_RESULT_CACHE.popitem(last=False)
    return copy_fn(res)


def _graph_anchor_fingerprint(graph: Any) -> Tuple[Any, ...]:
    """Fast structural fingerprint guarding ``find_cbd_anchors`` memoization against in-place graph edits."""
    n = len(graph)
    m = graph.number_of_edges()
    crs = str(graph.graph.get("crs", "EPSG:4326"))
    nodes = list(graph.nodes)
    step = max(1, n // 8)
    sample_nodes = tuple(
        (nd, graph.nodes[nd].get("x"), graph.nodes[nd].get("y"))
        for nd in nodes[::step][:8]
    )
    return (n, m, crs, sample_nodes)


def cached_find_cbd_anchors(
    graph: Any,
    params_key: Tuple[Any, ...],
    compute_fn: Callable[[], Dict[str, Any]],
) -> Dict[str, Any]:
    """Process-wide bounded LRU cache for ``find_cbd_anchors`` on graphs with >= 100 nodes."""
    import copy

    if len(graph) < 100:
        return compute_fn()
    fp = _graph_anchor_fingerprint(graph)
    key = (id(graph), fp, params_key)
    with _MEMO_LOCK:
        hit = _ANCHOR_RESULT_CACHE.get(key)
        if hit is not None and hit[0] is graph:
            _ANCHOR_RESULT_CACHE.move_to_end(key)
            return copy.deepcopy(hit[1])
    res = compute_fn()
    with _MEMO_LOCK:
        _ANCHOR_RESULT_CACHE[key] = (graph, copy.deepcopy(res))
        _ANCHOR_RESULT_CACHE.move_to_end(key)
        while len(_ANCHOR_RESULT_CACHE) > 8:
            _ANCHOR_RESULT_CACHE.popitem(last=False)
    return res


def cached_s2_stac_raw(
    source: str,
    lat_round: float,
    lon_round: float,
    fetcher: Callable[[], List[Dict[str, Any]]],
    ttl: float = 1800.0,
) -> List[Dict[str, Any]]:
    """Cache raw STAC Sentinel-2 scene metadata independent of ``cloud_max`` so slider drags do 0 HTTP calls."""
    key = (str(source), float(lat_round), float(lon_round))
    now = time.monotonic()
    with _MEMO_LOCK:
        hit = _S2_STAC_RAW_CACHE.get(key)
        if hit is not None and (now - hit[0]) < ttl:
            _S2_STAC_RAW_CACHE.move_to_end(key)
            return hit[1]
    rows = fetcher()
    with _MEMO_LOCK:
        _S2_STAC_RAW_CACHE[key] = (time.monotonic(), rows)
        _S2_STAC_RAW_CACHE.move_to_end(key)
        while len(_S2_STAC_RAW_CACHE) > 32:
            _S2_STAC_RAW_CACHE.popitem(last=False)
    return rows


def clear_s2_stac_raw_cache() -> None:
    with _MEMO_LOCK:
        _S2_STAC_RAW_CACHE.clear()


# ----------------------------------------------------------------------------
# Two-Tier st_folium Turbo Renderer (100% bit-for-bit identical output & hash)
# ----------------------------------------------------------------------------
_STF_PLACEHOLDER_RE = re.compile(r"@@RGP(\d+)@@")
_STF_HASH_ID_RE = re.compile(r"_[0-9a-f]{32}|(?:#|id=\\?\")T_[0-9a-f]+(?=_|\b)")
_STF_HASH_URL_RE = re.compile(r"(earthengine[^\s\"']*/maps/)[-a-z0-9]+/")
_HEX32_RE = re.compile(r"[0-9a-f]{32}")
_SWAPPABLE_ATTRS: Tuple[str, ...] = ("rows_json", "lines_json", "polys_json")


def is_unpatched_st_folium(st_folium_fn: Any) -> bool:
    """Return True only when neither ``st_folium`` nor ``streamlit_folium.st_folium`` was monkeypatched."""
    try:
        import streamlit_folium as stf
    except Exception:
        return False
    return (
        st_folium_fn is stf.st_folium
        and getattr(st_folium_fn, "__module__", None) == "streamlit_folium"
        and getattr(st_folium_fn, "__name__", None) == "st_folium"
        and hasattr(stf, "_component_func")
        and hasattr(stf, "_get_map_string")
        and hasattr(stf, "_get_html")
        and hasattr(stf, "_get_header")
        and hasattr(stf, "get_full_id")
        and hasattr(stf, "generate_js_hash")
    )


def _has_stf_hash_pattern(s: str) -> bool:
    """Exact O(len) check in C whether ``streamlit_folium.generate_js_hash`` regexes can match ``s``."""
    if "T_" in s or "earthengine" in s:
        return True
    pos = s.find("_")
    while pos != -1:
        chunk = s[pos + 1:pos + 33]
        if len(chunk) == 32 and _HEX32_RE.fullmatch(chunk):
            return True
        pos = s.find("_", pos + 1)
    return False


def _clean_for_stf_hash(s: str) -> str:
    if not _has_stf_hash_pattern(s):
        return s
    return _STF_HASH_URL_RE.sub(r"\1", _STF_HASH_ID_RE.sub("", s))


_STF_PAYLOAD_META_CACHE: "OrderedDict[Tuple[int, int], Tuple[str, bool, bool]]" = OrderedDict()


def _inspect_stf_payload(val: Any) -> Tuple[bool, bool]:
    """Return ``(can_swap, is_hash_clean)`` with bounded O(1) memoization by string identity."""
    if not isinstance(val, str) or len(val) <= 2048:
        return False, True
    key = (id(val), len(val))
    with _MEMO_LOCK:
        hit = _STF_PAYLOAD_META_CACHE.get(key)
        if hit is not None and hit[0] is val:
            _STF_PAYLOAD_META_CACHE.move_to_end(key)
            return hit[1], hit[2]
    can_swap = (
        "\n" not in val
        and "{{" not in val
        and "@@RGP" not in val
        and "alert(coords);" not in val
        and "drawnItems_draw_control_div_" not in val
    )
    is_clean = not _has_stf_hash_pattern(val) if can_swap else False
    with _MEMO_LOCK:
        _STF_PAYLOAD_META_CACHE[key] = (val, can_swap, is_clean)
        _STF_PAYLOAD_META_CACHE.move_to_end(key)
        while len(_STF_PAYLOAD_META_CACHE) > 32:
            _STF_PAYLOAD_META_CACHE.popitem(last=False)
    return can_swap, is_clean


def _can_swap_payload(val: Any) -> bool:
    return _inspect_stf_payload(val)[0]


def prepare_st_folium_payload(
    fig: Any,
    *,
    key: Optional[str] = None,
    height: int = 700,
    width: Optional[int] = 500,
    returned_objects: Optional[Sequence[str]] = None,
    zoom: Optional[int] = None,
    center: Optional[Tuple[float, float]] = None,
    return_on_hover: bool = False,
    use_container_width: bool = False,
    pixelated: bool = False,
    wrap_longitude: bool = False,
) -> Dict[str, Any]:
    """Build the exact ``streamlit_folium._component_func`` payload ~10–15× faster.

    Temporarily substitutes megabyte JSON payloads inside ``CompactLines`` /
    ``CompactPoints`` / ``_CompactRailway`` with tiny single-line tokens, avoids
    ``st_folium``'s redundant double ``m.render()`` + unused ``Figure.script``
    template compilation, splices payloads back verbatim, and hashes incrementally
    — yielding 100.000% bit-identical ``script``, ``header``, ``html``, ``id``,
    ``key`` (SHA-256), ``default``, ``css_links``, and ``js_links``.
    """
    import branca
    import folium
    import streamlit_folium as stf

    if use_container_width:
        width = None

    folium_map = fig
    swapped: List[Tuple[Any, str, str, str, bool]] = []

    def _collect_swaps(el: Any) -> None:
        for attr in _SWAPPABLE_ATTRS:
            val = getattr(el, attr, None)
            if isinstance(val, str) and len(val) > 2048:
                can_swap, is_clean = _inspect_stf_payload(val)
                if can_swap:
                    token = f"@@RGP{len(swapped)}@@"
                    swapped.append((el, attr, val, token, is_clean))
                    setattr(el, attr, token)
        children = getattr(el, "_children", None)
        if children:
            for ch in children.values():
                _collect_swaps(ch)

    _collect_swaps(fig)
    try:
        if isinstance(fig, folium.plugins.DualMap):
            folium_map.render()
        else:
            root = folium_map.get_root()
            for child in root._children.values():
                child.render()
            if not isinstance(fig, (folium.Map, folium.plugins.DualMap)):
                folium_map = next(iter(fig._children.values()))

        html = stf._get_html(folium_map)
        header = stf._get_header(folium_map)
        leaflet_shell = stf._get_map_string(folium_map)
        m_id = stf.get_full_id(folium_map)

        try:
            bounds = folium_map.get_bounds()
        except (AttributeError, KeyError, ValueError):
            bounds = [[None, None], [None, None]]
        lat, lng = getattr(folium_map, "location", [None, None])

        def _walk_assets(node: Any):
            if isinstance(node, branca.colormap.ColorMap):
                yield node
            if isinstance(node, folium.plugins.DualMap):
                yield from _walk_assets(node.m1)
                yield from _walk_assets(node.m2)
            if isinstance(node, folium.elements.JSCSSMixin):
                yield node
            if hasattr(node, "_children"):
                for ch in node._children.values():
                    yield from _walk_assets(ch)

        css_links: List[str] = []
        js_links: List[str] = []
        for elem in _walk_assets(folium_map):
            if isinstance(elem, branca.colormap.ColorMap):
                js_links.insert(0, "https://cdnjs.cloudflare.com/ajax/libs/d3/3.5.5/d3.min.js")
                js_links.insert(0, "https://d3js.org/d3.v4.min.js")
            css_links.extend([href for _, href in getattr(elem, "default_css", [])])
            js_links.extend([src for _, src in getattr(elem, "default_js", [])])
        css_links = list(dict.fromkeys(css_links))
        js_links = list(dict.fromkeys(js_links))
    finally:
        for el, attr, orig_val, _token, _is_clean in swapped:
            setattr(el, attr, orig_val)

    sw_lat, sw_lng = bounds[0]
    ne_lat, ne_lng = bounds[1]
    _defaults = {
        "last_clicked": None,
        "last_object_clicked": None,
        "last_object_clicked_count": None,
        "last_object_clicked_tooltip": None,
        "last_object_clicked_popup": None,
        "all_drawings": None,
        "last_active_drawing": None,
        "bounds": {
            "_southWest": {"lat": sw_lat, "lng": sw_lng},
            "_northEast": {"lat": ne_lat, "lng": ne_lng},
        },
        "zoom": folium_map.options.get("zoom") if hasattr(folium_map, "options") else {},
        "center": {"lat": lat, "lng": lng},
        "last_circle_radius": None,
        "last_circle_polygon": None,
        "selected_layers": None,
        "selected_tags": None,
        "last_geocoder_result": None,
        "last_located": None,
        "last_location_error": None,
    }
    defaults = {
        k: v
        for k, v in _defaults.items()
        if returned_objects is None or k in returned_objects
    }

    if not swapped:
        leaflet = leaflet_shell
        hash_key = stf.generate_js_hash(leaflet, key, return_on_hover)
    else:
        parts: List[str] = []
        hasher = hashlib.sha256()
        pos = 0
        for m in _STF_PLACEHOLDER_RE.finditer(leaflet_shell):
            seg = leaflet_shell[pos:m.start()]
            if seg:
                parts.append(seg)
                hasher.update(_STF_HASH_URL_RE.sub(r"\1", _STF_HASH_ID_RE.sub("", seg)).encode())
            _el, _attr, val, _tok, is_clean = swapped[int(m.group(1))]
            parts.append(val)
            clean_val = val if is_clean else _clean_for_stf_hash(val)
            hasher.update(clean_val.encode())
            pos = m.end()
        tail = leaflet_shell[pos:]
        if tail:
            parts.append(tail)
        tail_std = _STF_HASH_URL_RE.sub(r"\1", _STF_HASH_ID_RE.sub("", tail) + str(key)) + str(key) + str(return_on_hover)
        hasher.update(tail_std.encode())
        leaflet = "".join(parts)
        hash_key = hasher.hexdigest()

    return {
        "script": leaflet,
        "header": header,
        "html": html,
        "id": m_id,
        "key": hash_key,
        "user_key": key,
        "height": height,
        "width": width,
        "returned_objects": list(returned_objects) if returned_objects is not None else None,
        "default": defaults,
        "zoom": zoom,
        "center": center,
        "feature_group": None,
        "return_on_hover": return_on_hover,
        "layer_control": None,
        "pixelated": pixelated,
        "css_links": css_links,
        "js_links": js_links,
        "wrap_longitude": wrap_longitude,
    }


def invoke_st_folium_payload(payload: Dict[str, Any]) -> Any:
    """Invoke ``streamlit_folium._component_func`` directly from a cached payload (<0.1 ms)."""
    import streamlit as st
    import streamlit_folium as stf

    user_key = payload["user_key"]
    hash_key = payload["key"]

    def _on_change() -> None:
        if user_key is not None:
            st.session_state[user_key] = st.session_state.get(hash_key, {})

    return stf._component_func(
        script=payload["script"],
        header=payload["header"],
        html=payload["html"],
        id=payload["id"],
        key=hash_key,
        height=payload["height"],
        width=payload["width"],
        returned_objects=payload["returned_objects"],
        default=payload["default"],
        zoom=payload["zoom"],
        center=payload["center"],
        feature_group=payload["feature_group"],
        return_on_hover=payload["return_on_hover"],
        layer_control=payload["layer_control"],
        pixelated=payload["pixelated"],
        css_links=payload["css_links"],
        js_links=payload["js_links"],
        on_change=_on_change,
        wrap_longitude=payload["wrap_longitude"],
    )




