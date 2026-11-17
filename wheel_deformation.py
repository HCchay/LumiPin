"""轮盘的共享边界与极坐标变形：沿圆周让位，径向轻微外鼓，分块保留间隙。"""
import math


def ring_boundaries(levels, pressed=-1, press=0.0):
    """返回两圈各九条角度边界（从正上方顺时针），每圈始终闭合 360°。

    焦点圈从邻居借出角度；另一圈正对块退让，释放的空间交给其邻块。
    每次分配总和为零，远处角边界不移动；径向位移另由共享的压力场控制。
    """
    result = [[i*45.0-22.5 for i in range(9)] for _ in range(2)]
    for source, level in levels.items():
        if not 0 <= source < 16 or level <= .0001:
            continue
        focus = source % 8
        weights = []
        for i in range(8):
            distance = min(abs(i-focus), 8-abs(i-focus))
            weights.append(math.exp(-.5*(distance/1.15)**2) if 0 < distance < 3 else 0.0)
        total = sum(weights)
        strength = level*(1-.48*press if source == pressed else 1)
        for ring in range(2):
            gain = 9.0*strength*(1.0 if ring == source//8 else -.45)
            changes = [-gain*w/total for w in weights]
            changes[focus] = gain
            # 固定焦点的角平分线；首尾环绕时远处边界也不会整体旋转。
            offset = -sum(changes[:focus])-gain/2
            for edge in range(9):
                result[ring][edge] += offset
                if edge < 8:
                    offset += changes[edge]
    return tuple(tuple(ring) for ring in result)


def radial_offsets(angle, levels, outer, limit, pressed=-1, press=0.0, clamp=max):
    """共享环界受压位移与外沿舒展；紧支撑曲线在影响范围边界平滑归零。"""
    middle = outside = 0.0
    for source, level in levels:
        distance = abs((angle-source%8*45+180) % 360-180)
        weight = clamp(0.0, 1-(distance/112.5)**2)**3
        strength = level*(1-.48*press if source == pressed else 1)*weight
        middle += strength*outer*(.025 if source < 8 else -.010)
        outside += strength*min(outer*.025, limit)*(.55 if source < 8 else 1.0)
    return middle, outside


def displaced_radius(radius, inner, split, gap, outer, middle, outside):
    """环界两侧同量平移，保留中间间隙；其余区域平滑分配厚度。"""
    low, high = split-gap/2, split+gap/2
    if radius <= inner:
        return radius
    if radius < low:
        return radius+middle*(radius-inner)/(low-inner)
    if radius <= high:
        return radius+middle
    if radius < outer:
        return radius+middle+(outside-middle)*(radius-high)/(outer-high)
    return radius+outside


def deform_path(path, edges, center, inner, split, gap, outer, radial):
    """映射贝塞尔端点与控制点，保留平滑圆角；侧边仍距共享射线半个间隙。"""
    from PyQt5.QtCore import QPointF
    from PyQt5.QtGui import QPainterPath
    levels, limit, pressed, press = radial
    if not levels:
        return path
    start, end = edges
    midpoint = (start+end)/2
    import numpy as np
    elements=[path.elementAt(i) for i in range(path.elementCount())]
    dx=np.array([e.x-center.x() for e in elements])
    dy=np.array([e.y-center.y() for e in elements])
    radii=np.hypot(dx,dy)
    angles=midpoint+(np.degrees(np.arctan2(dx,-dy))-midpoint+180) % 360-180
    middle,outside=radial_offsets(angles,levels,outer,limit,pressed,press,np.maximum)
    if not np.any(middle) and not np.any(outside):
        return path
    low,high=split-gap/2,split+gap/2
    moved=np.where(radii <= inner,radii,
        np.where(radii < low,radii+middle*(radii-inner)/(low-inner),
            np.where(radii <= high,radii+middle,
                np.where(radii < outer,radii+middle+(outside-middle)*(radii-high)/(outer-high),radii+outside))))
    old_pad=np.degrees(np.arcsin(np.minimum(1.0,gap/2/np.maximum(1,radii))))
    new_pad=np.degrees(np.arcsin(np.minimum(1.0,gap/2/np.maximum(1,moved))))
    fraction=(angles-start-old_pad)/np.maximum(1.0,end-start-2*old_pad)
    angles=np.radians(start+new_pad+fraction*(end-start-2*new_pad))
    points=[QPointF(x,y) for x,y in zip(center.x()+moved*np.sin(angles),center.y()-moved*np.cos(angles))]
    result=QPainterPath()
    i=0
    while i < path.elementCount():
        element=path.elementAt(i)
        if element.type == QPainterPath.MoveToElement:
            result.moveTo(points[i])
        elif element.type == QPainterPath.LineToElement:
            result.lineTo(points[i])
        elif element.type == QPainterPath.CurveToElement:
            result.cubicTo(points[i],points[i+1],points[i+2])
            i += 2
        i += 1
    result.closeSubpath()
    return result


class PolarGlassWarp:
    """只保留当前帧和一套像素坐标，不新增桌面截图或后台刷新定时器。"""
    def __init__(self):
        self._grid_key = self._frame_key = None
        self._grid = self._frame = None

    def clear(self):
        self._frame_key = self._frame = None

    def render(self, image, boundaries, inner, split, gap, outer, radial):
        import numpy as np
        from PyQt5.QtGui import QImage
        from wheel_glass import _cv2
        cv2 = _cv2()
        width, height = image.width(), image.height()
        frame_key = (image.cacheKey(), boundaries, inner, split, gap, outer, radial)
        if self._frame_key == frame_key:
            return self._frame
        key = (width, height, inner, split, gap)
        if self._grid_key != key:
            # 坐标场平滑，按缝隙宽度降低计算分辨率再双线性展开；材质仍以原分辨率采样。
            # 环间缝隙覆盖两圈交界的插值区域，不让不同方向的位移混进玻璃轮廓。
            factor=max(1,min(3,int(gap/2)))
            map_w, map_h = (width+factor-1)//factor, (height+factor-1)//factor
            y, x = np.mgrid[:map_h, :map_w].astype(np.float32)
            x = (x+.5)*(width/map_w)-.5
            y = (y+.5)*(height/map_h)-.5
            dx, dy = x+.5-width/2, y+.5-height/2
            radius = np.hypot(dx, dy)
            angle = np.degrees(np.arctan2(dx, -dy))
            padding = np.degrees(np.arcsin(np.minimum(1.0, gap/2/np.maximum(radius, 1))))
            self._grid = (x, y, radius, angle, padding,
                          ((radius >= inner) & (radius < split), radius >= split))
            self._grid_key = key
        x, y, radius, angle, padding, masks = self._grid
        levels, limit, pressed, press = radial
        middle, outside = radial_offsets(angle, levels, outer, limit, pressed, press, np.maximum)
        low, high = split-gap/2, split+gap/2
        # 反向求源半径，与轮廓的共享环界一致；中间缝隙同量平移而不被缩放。
        source_radius = np.where(radius < low+middle,
            inner+(radius-inner)*(low-inner)/(low+middle-inner),
            np.where(radius <= high+middle, radius-middle,
                np.where(radius < outer+outside,
                    high+(radius-high-middle)*(outer-high)/(outer+outside-high-middle), radius-outside)))
        source_radius = np.where(radius <= inner, radius, source_radius)
        source_padding = np.degrees(np.arcsin(np.minimum(1.0,gap/2/np.maximum(source_radius,1))))
        source_angle = angle.copy()
        masks = ((radius >= inner) & (radius < split+middle), radius >= split+middle)
        for ring, mask in enumerate(masks):
            edges = np.asarray(boundaries[ring], dtype=np.float32)
            a = (angle[mask]-edges[0]) % 360+edges[0]
            slots = np.clip(np.searchsorted(edges, a, side='right')-1, 0, 7)
            pad = padding[mask]
            span = edges[slots+1]-edges[slots]
            u = (a-edges[slots]-pad)/np.maximum(1.0, span-2*pad)
            source_pad = source_padding[mask]
            source_angle[mask] = slots*45-22.5+source_pad+u*(45-2*source_pad)
        theta = np.radians(source_angle)
        mx = (width/2+source_radius*np.sin(theta)-.5).astype(np.float32)
        my = (height/2-source_radius*np.cos(theta)-.5).astype(np.float32)
        center = radius < inner
        mx[center], my[center] = x[center], y[center]
        mx = cv2.resize(mx, (width, height), interpolation=cv2.INTER_LINEAR)
        my = cv2.resize(my, (width, height), interpolation=cv2.INTER_LINEAR)
        source = image.convertToFormat(QImage.Format_ARGB32_Premultiplied)
        bits = source.constBits()
        bits.setsize(source.byteCount())
        pixels = np.frombuffer(bits, np.uint8).reshape(height, source.bytesPerLine()//4, 4)[:, :width]
        result = cv2.remap(pixels, mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        self._frame = QImage(result.data, width, height, result.strides[0],
                             QImage.Format_ARGB32_Premultiplied).copy()
        self._frame_key = frame_key
        return self._frame
