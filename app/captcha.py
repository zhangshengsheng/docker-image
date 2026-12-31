"""SVG 验证码生成：无第三方依赖，答案不落日志。"""
import base64
import random
import string

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_rng = random.SystemRandom()


def _rand_color(low: int, high: int) -> str:
    return "#%02x%02x%02x" % (
        _rng.randint(low, high),
        _rng.randint(low, high),
        _rng.randint(low, high),
    )


def generate_captcha(length: int = 4) -> tuple[str, str]:
    """返回 (答案, SVG 字符串)。"""
    code = "".join(_rng.choice(ALPHABET) for _ in range(length))

    width, height = 132, 44
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-label="captcha">',
        f'<rect width="{width}" height="{height}" rx="8" fill="#f1f5f9"/>',
    ]

    # 干扰线
    for _ in range(5):
        parts.append(
            f'<line x1="{_rng.randint(0, width)}" y1="{_rng.randint(0, height)}" '
            f'x2="{_rng.randint(0, width)}" y2="{_rng.randint(0, height)}" '
            f'stroke="{_rand_color(120, 190)}" stroke-width="{_rng.choice([1, 1, 2])}" '
            f'stroke-linecap="round"/>'
        )
    # 噪点
    for _ in range(28):
        parts.append(
            f'<circle cx="{_rng.randint(0, width)}" cy="{_rng.randint(0, height)}" '
            f'r="{_rng.choice([1, 1, 1.5])}" fill="{_rand_color(120, 195)}"/>'
        )

    # 字符
    step = (width - 18) / length
    for i, ch in enumerate(code):
        x = 12 + i * step + _rng.uniform(-2, 2)
        y = height / 2 + _rng.uniform(-3, 3)
        angle = _rng.uniform(-22, 22)
        font_size = _rng.randint(24, 29)
        parts.append(
            f'<text x="{x:.1f}" y="{y:.1f}" '
            f'transform="rotate({angle:.1f} {x:.1f} {y:.1f})" '
            f'font-family="Consolas, Menlo, monospace" font-weight="700" '
            f'font-size="{font_size}" fill="{_rand_color(20, 80)}" '
            f'dominant-baseline="middle">{ch}</text>'
        )

    parts.append("</svg>")
    svg = "".join(parts)
    return code, svg


def svg_data_uri(svg: str) -> str:
    return "data:image/svg+xml;base64," + base64.b64encode(
        svg.encode("utf-8")
    ).decode("ascii")
