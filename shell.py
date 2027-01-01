#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ManagerAgent · 统一界面壳层（在线对话与静态看板共用）。

单一事实来源：品牌、主导航顺序、语言切换、页面子标题与状态标记。
所有页面共用同一套顶部导航和页面头，避免两套界面各自漂移。
"""
import html

from i18n import dict_of, lang_of

# 导航顺序即产品信息架构顺序，在线对话与静态看板必须一致
NAV = [
    ("chat", "nav_chat", "/?mode=manager"),
    ("codex", "nav_codex", "/?mode=codex"),
    ("board", "nav_board", "/dashboard/index.html"),
    ("tree", "nav_tree", "/dashboard/tree.html"),
    ("plans", "nav_plans", "/dashboard/plans.html"),
    ("activity", "nav_activity", "/dashboard/activity.html"),
]

BOARD_FILE = {
    "board": "index.html",
    "tree": "tree.html",
    "plans": "plans.html",
    "activity": "activity.html",
}


def _esc(s):
    return html.escape(str(s if s is not None else ""), quote=True)


def _lang_href(active, lang_code):
    """切换语言时保留当前所在页面与模式。"""
    if active in BOARD_FILE:
        return "/dashboard/" + BOARD_FILE[active] + "?lang=" + lang_code
    mode = "codex" if active == "codex" else "manager"
    return "/?mode=" + mode + "&lang=" + lang_code


def render_topbar(active, lang="zh", meta=None):
    """渲染统一的 topbar；active ∈ chat|codex|board|tree|plans|activity。"""
    code = lang_of(lang)
    labels = dict_of(code)
    meta_text = meta if meta is not None else (
        labels.get("low_resource") if active in ("chat", "codex") else labels.get("static_artifact"))
    nav_html = "".join(
        f'<a href="{_esc(key_to_href(key, code))}" class="{"active" if key == active else ""}">'
        f'{_esc(labels.get(label_key, label_key))}</a>'
        for key, label_key, _default in NAV
    )
    zh_href = _lang_href(active, "zh")
    en_href = _lang_href(active, "en")
    return (
        '<header class="topbar"><div class="topbar-inner">'
        '<div class="brand"><span class="brand-mark">M</span><span>ManagerAgent</span>'
        f'<span class="brand-sub">{_esc(labels.get("brand_sub"))}</span></div>'
        f'<nav class="nav" data-nav-order="chat,codex,board,tree,plans,activity">{nav_html}</nav>'
        '<div class="topmeta">'
        '<span class="lang-switch">'
        f'<a href="{_esc(zh_href)}" class="{"active" if code == "zh" else ""}">中文</a>'
        f'<a href="{_esc(en_href)}" class="{"active" if code == "en" else ""}">EN</a>'
        '</span>'
        f'<span class="dot" style="color:var(--ok)"></span>{_esc(meta_text)}'
        '</div></div></header>'
    )


def key_to_href(key, lang_code="zh"):
    for k, _label, href in NAV:
        if k == key:
            if k in BOARD_FILE:
                return "/dashboard/" + BOARD_FILE[k] + "?lang=" + lang_code
            return href + "&lang=" + lang_code
    return "/?mode=manager&lang=" + lang_code


def render_page_head(title, subtitle, actions="", extra_class=""):
    """渲染统一的页头（标题 + 子标题 + 右侧动作区）。"""
    cls = ("page-head " + extra_class).strip()
    return (f'<div class="{cls}">'
            f'<div><h1>{_esc(title)}</h1><p>{_esc(subtitle)}</p></div>'
            f'<div class="actions">{actions}</div></div>')


def active_from_path(path):
    p = str(path or "").split("?", 1)[0]
    if p.startswith("/dashboard"):
        name = p.rsplit("/", 1)[-1] or "index.html"
        return next((k for k, f in BOARD_FILE.items() if f == name), "board")
    return "codex" if "mode=codex" in str(path or "") else "chat"
