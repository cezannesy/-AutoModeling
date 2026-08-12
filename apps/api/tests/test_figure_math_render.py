from __future__ import annotations

from amodeling.services.figure_render import _has_math, _inject_mathjax, _MATHJAX_ASSET


def test_mathjax_asset_bundled_and_self_contained():
    assert _MATHJAX_ASSET.is_file(), "MathJax tex-svg.js not bundled beside package"
    # ~2MB self-contained SVG build
    assert _MATHJAX_ASSET.stat().st_size > 1_000_000


def test_has_math_detects_tex_but_not_plain_or_css_dollar():
    assert _has_math(r"目标 $\min\sum c_i x_i$")
    assert _has_math(r"约束 \( x \ge 0 \)")
    assert _has_math(r"$$E=mc^2$$")
    assert _has_math(r"位移 \[ x=vt \]")
    # plain flowchart text / CSS with a lone $ must NOT trigger the 2MB inject
    assert not _has_math("<div>数据预处理 → 建模 → 求解</div>")
    assert not _has_math("<style>.a{content:'$'}</style>")


def test_inject_adds_mathjax_and_ready_marker_before_head_close():
    html = "<!doctype html><html><head><meta charset='utf-8'></head><body><div>$x^2$</div></body></html>"
    out = _inject_mathjax(html)
    assert out is not None
    # MathJax config + the bundled library are inlined
    assert "window.MathJax" in out
    assert "mas-mathjax-ready" in out
    assert "MathJax" in out and len(out) > 1_000_000  # library actually inlined
    # injected before </head>, original structure preserved
    assert out.index("window.MathJax") < out.lower().index("</head>")
    assert out.strip().endswith("</html>")


def test_inject_returns_none_for_no_math():
    assert _inject_mathjax("<html><body><div>无公式流程框</div></body></html>") is None
