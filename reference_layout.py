"""按视口挑选参考图布局；纯几何计算，不裁图、不改变图片比例和相对大小。"""
import math


def _grid(sizes, order, columns, gap):
    positions = [None] * len(sizes)
    x = y = row_height = width = 0.0
    for offset, index in enumerate(order):
        if offset and offset % columns == 0:
            x = 0.0
            y += row_height + gap
            row_height = 0.0
        w, h = sizes[index]
        positions[index] = (x, y)
        width = max(width, x + w)
        x += w + gap
        row_height = max(row_height, h)
    return positions, width, y + row_height


def _shelves(sizes, order, width, gap):
    positions = [None] * len(sizes)
    rows = []
    used_width = height = 0.0
    for index in order:
        w, h = sizes[index]
        # 小画布可以回填先前行的空隙；大画布只检查末行，限制计算量。
        choices = range(len(rows)) if len(sizes) <= 128 else range(max(0, len(rows)-1), len(rows))
        candidates = [r for r in choices if rows[r][0]+w <= width+1e-8 and h <= rows[r][2]]
        if candidates:
            row = rows[min(candidates, key=lambda r: (width-rows[r][0]-w, rows[r][2]-h, r))]
        else:
            row = [0.0, height + (gap if rows else 0), h]
            rows.append(row)
            height = row[1]+h
        positions[index] = (row[0], row[1])
        used_width = max(used_width, row[0]+w)
        row[0] += w+gap
    return positions, used_width, height


def pack_for_viewport(sizes, viewport, gap=16.0):
    """返回与输入一一对应的位置，在有限候选中最大化完整可见时的统一缩放。

    同时评估行/列、不同列数、尺寸排序和空隙回填；不是矩形装箱全局最优证明。
    大批量时限制候选数量，避免指数搜索阻塞 UI。
    """
    if not sizes:
        return []
    if not all(len(s) == 2 and all(math.isfinite(v) and v > 0 for v in s) for s in sizes):
        raise ValueError('图片布局尺寸无效')
    vw, vh = viewport
    if not all(math.isfinite(v) and v > 0 for v in (vw, vh)) or not math.isfinite(gap) or gap < 0:
        raise ValueError('画布尺寸或间距无效')
    n = len(sizes)
    # 小画布枚举全部列数；1000 图时最多约 64 种，另保留旧算法列数作为基线。
    counts = set(range(1, min(n, 32)+1)) | {n, math.ceil(math.sqrt(n))}
    counts.update(max(1, round(n**(i/32))) for i in range(33))
    best, best_score = None, (-1.0, -float('inf'))

    def consider(result, transpose):
        nonlocal best, best_score
        positions, width, height = result
        if transpose:
            positions = [(y, x) for x, y in positions]
            width, height = height, width
        # 总图片面积和相对大小固定，所以最大公共缩放也最大化屏幕上可见图片面积。
        score = (min(vw/width, vh/height), -width*height)
        if score[0] > best_score[0]+1e-10 or (abs(score[0]-best_score[0]) <= 1e-10 and score[1] > best_score[1]+1e-8):
            best, best_score = positions, score

    for transpose in (False, True):
        dims = [(h,w) for w,h in sizes] if transpose else list(sizes)
        orders = [list(range(n)), sorted(range(n), key=lambda i: (-dims[i][1], -dims[i][0], i)),
                  sorted(range(n), key=lambda i: (-dims[i][0]*dims[i][1], i))]
        target_ratio = vh/vw if transpose else vw/vh
        ideal = math.sqrt(sum((w+gap)*(h+gap) for w,h in dims)*target_ratio)
        maximum = max(w for w,h in dims)
        widths = {max(maximum, ideal*2**(step/8)) for step in range(-8, 9)}
        for order in orders:
            for columns in sorted(counts):
                consider(_grid(dims, order, columns, gap), transpose)
            for width in sorted(widths):
                consider(_shelves(dims, order, width, gap), transpose)
    return best
