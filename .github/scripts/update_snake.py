#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成 WWSTA 主页的「提交记录」动画 SVG（像素蛇自动寻找并吃掉贡献格）。

特点：
  * 53 周 × 7 天网格，月份横轴 + 周一 / 周三 / 周五纵轴
  * 像素蛇无眼睛，带绿色光晕；从左上角第一格出发，按贡献等级由轻到重自动搜寻
  * 吃掉后贡献格变空，吃完沿最短路径爬回左上角闭环；返程时格子淡回
  * 同时输出亮色 / 暗色两版，透明背景，无进度条
  * 只用 Python 标准库

用法：
  # 日常（GitHub Actions 内置 GITHUB_TOKEN）
  GH_TOKEN=xxx python .github/scripts/update_snake.py

  # 本地无 token：解析 GitHub 公开贡献日历（国内可加代理）
  python .github/scripts/update_snake.py --html --proxy http://127.0.0.1:10808

  # 示例数据，仅用于本地预览
  python .github/scripts/update_snake.py --demo --out-dir _preview
"""

import argparse
import html as html_lib
import json
import os
import re
import sys
import tempfile
from collections import deque
from datetime import date, timedelta
from pathlib import Path
from urllib import error, request

LOGIN = "WWSTA"

CELL = 10
GAP = 2
PITCH = 12
LEFT = 30
TOP = 18
WEEKDAY_LABELS = ((1, "周一"), (3, "周三"), (5, "周五"))

ROOT = Path(__file__).resolve().parents[2]

PALETTES = {
    "light": {
        "cells": ["#ebedf0", "#9be9a8", "#40c463", "#30a14e", "#216e39"],
        "axis": "#57606a",
        "head": "#1a7f37",
        "body": "#2da44e",
        "halo": "#ffffff",
        "empty_stroke": "none",
    },
    "dark": {
        "cells": ["#161b22", "#0e4429", "#006d32", "#26a641", "#39d353"],
        "axis": "#9198a1",
        "head": "#56d364",
        "body": "#3fb950",
        "halo": "#0d1117",
        "empty_stroke": "#30363d",
    },
}

CSS_TEMPLATE = (
    ".axis{fill:%(axis)s;font-size:11px;"
    "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','Noto Sans SC','Microsoft YaHei',sans-serif;}"
    ".c0{fill:%(c0)s;stroke:%(empty_stroke)s;stroke-width:.6;}"
    ".c1{fill:%(c1)s;}"
    ".c2{fill:%(c2)s;}"
    ".c3{fill:%(c3)s;}"
    ".c4{fill:%(c4)s;}"
    ".head{fill:%(head)s;stroke:%(halo)s;stroke-width:1;}"
    ".body{fill:%(body)s;stroke:%(halo)s;}"
)

GRAPHQL_QUERY = """
query($login: String!) {
  user(login: $login) {
    contributionsCollection {
      contributionCalendar {
        weeks {
          contributionDays {
            date
            weekday
            contributionCount
          }
        }
      }
    }
  }
}
"""


def parse_date(value):
    return date.fromisoformat(str(value)[:10])


def rolling_start(today):
    """最近一年窗口的起始周日（53 周，包含今天所在周）。"""
    d = today - timedelta(days=364)
    return d - timedelta(days=(d.weekday() + 1) % 7)


def grid_from_counts(counts, start, weeks=53):
    """把 {ISO 日期: 贡献数} 铺成 weeks × 7 网格。"""
    grid = []
    dates = []
    for w in range(weeks):
        row = []
        drow = []
        for d in range(7):
            day = start + timedelta(days=w * 7 + d)
            iso = day.isoformat()
            drow.append(iso)
            value = counts.get(iso, 0)
            try:
                row.append(max(0, int(value or 0)))
            except (TypeError, ValueError):
                row.append(0)
        grid.append(row)
        dates.append(drow)
    return grid, dates


def demo_counts(start, weeks=53):
    """确定性示例数据：让四种绿色都出现，便于本地检查动画。"""
    counts = {}
    for w in range(weeks):
        for d in range(7):
            x = ((w + 1) * 374761393 + (d + 1) * 668265263) & 0xFFFFFFFF
            x = ((x ^ (x >> 13)) * 1274126177) & 0xFFFFFFFF
            x = (x ^ (x >> 16)) & 0xFFFFFFFF
            p = x / 4294967296.0
            if d in (0, 6):
                p *= 0.55
            if w > weeks // 2:
                p = min(1.0, p * 1.25)
            if p < 0.34:
                level = 0
            elif p < 0.60:
                level = 1
            elif p < 0.78:
                level = 2
            elif p < 0.92:
                level = 3
            else:
                level = 4
            day = start + timedelta(days=w * 7 + d)
            counts[day.isoformat()] = [0, 1, 2, 4, 7][level]
    return counts


def compute_levels(grid):
    """按非零贡献数的四分位映射到 5 档绿色。"""
    values = sorted(c for row in grid for c in row if c > 0)
    levels = [[0] * 7 for _ in grid]
    if not values:
        return levels

    def quantile(p):
        idx = int(round((len(values) - 1) * p))
        return values[max(0, min(len(values) - 1, idx))]

    t1 = max(1, quantile(0.25))
    t2 = max(t1 + 1, quantile(0.50))
    t3 = max(t2 + 1, quantile(0.75))

    for w, row in enumerate(grid):
        for d, count in enumerate(row):
            if count <= 0:
                levels[w][d] = 0
            elif count <= t1:
                levels[w][d] = 1
            elif count <= t2:
                levels[w][d] = 2
            elif count <= t3:
                levels[w][d] = 3
            else:
                levels[w][d] = 4
    return levels


def bfs(start, goal, weeks, blocked=None):
    """网格上的 BFS 最短路（四邻域）；blocked 为暂时不吃的重贡献格。"""
    if start == goal:
        return [start]
    blocked = blocked or set()
    if start in blocked or goal in blocked:
        return [start]
    queue = deque([start])
    prev = {start: None}
    while queue:
        cur = queue.popleft()
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nxt = (cur[0] + dx, cur[1] + dy)
            if not (0 <= nxt[0] < weeks and 0 <= nxt[1] < 7):
                continue
            if nxt in prev or nxt in blocked:
                continue
            prev[nxt] = cur
            if nxt == goal:
                path = []
                node = nxt
                while node is not None:
                    path.append(node)
                    node = prev[node]
                return path[::-1]
            queue.append(nxt)
    return [start]


def build_tour(levels):
    """从左上角第一格出发，按贡献等级 1→4 自动搜寻，最后爬回左上角闭环。"""
    lit = {
        (w, d): levels[w][d]
        for w, row in enumerate(levels)
        for d, level in enumerate(row)
        if level > 0
    }
    if not lit:
        return [], {}, 0, 0

    home = (0, 0)
    tour = [home]
    arrival = {}
    eaten = set()
    cur = home
    weeks = len(levels)

    for level in (1, 2, 3, 4):
        remaining = {
            cell
            for cell, value in lit.items()
            if value == level and cell not in eaten
        }
        while remaining:
            nxt = min(
                remaining,
                key=lambda c: (
                    abs(c[0] - cur[0]) + abs(c[1] - cur[1]),
                    c[1],
                    c[0],
                ),
            )
            if nxt == cur:
                remaining.discard(nxt)
                arrival[nxt] = len(tour) - 1
                eaten.add(nxt)
                continue
            blocked = {
                cell
                for cell, value in lit.items()
                if value > level and cell not in eaten
            }
            segment = bfs(cur, nxt, weeks, blocked)
            if len(segment) <= 1:
                segment = bfs(cur, nxt, weeks)
            if len(segment) <= 1:
                remaining.discard(nxt)
                eaten.add(nxt)
                continue
            for cell in segment[1:]:
                tour.append(cell)
                if cell in remaining:
                    remaining.discard(cell)
                    arrival[cell] = len(tour) - 1
                    eaten.add(cell)
            cur = nxt

    return_start = len(tour) - 1
    segment = bfs(cur, home, weeks)
    for cell in segment[1:]:
        tour.append(cell)

    return tour, arrival, return_start, len(segment) - 1


def month_labels(dates, width):
    labels = []
    seen = set()
    for w, row in enumerate(dates):
        chosen = None
        if w == 0:
            for value in row:
                if value:
                    chosen = value
                    break
        else:
            for value in row:
                if value and parse_date(value).day == 1:
                    chosen = value
                    break
        if not chosen:
            continue
        day = parse_date(chosen)
        key = (day.year, day.month)
        if key in seen:
            continue
        seen.add(key)
        text = "%d月" % day.month
        x = LEFT + w * PITCH
        anchor = "start"
        if x > width - 34:
            x = width - 4
            anchor = "end"
        labels.append(
            '<text class="axis" x="%d" y="12" text-anchor="%s">%s</text>'
            % (x, anchor, text)
        )
    return "".join(labels)


def weekday_labels():
    out = []
    for row, text in WEEKDAY_LABELS:
        y = TOP + row * PITCH + CELL / 2
        out.append(
            '<text class="axis" x="%d" y="%s" text-anchor="end" '
            'dominant-baseline="central">%s</text>' % (LEFT - 7, y, text)
        )
    return "".join(out)


def cell_animation(step, steps, lag, duration, refill_start, refill_span):
    """贡献格被吃后消失，蛇爬回左上角时再淡入。"""
    if steps <= 0:
        return ""
    t_eat = ((step - lag) % steps) / float(steps)
    if t_eat >= 0.97:
        return ""
    vanish = 0.05 / duration
    t0 = max(0.001, t_eat)
    t1 = max(t0 + 0.001, t0 + vanish)
    if t1 >= 0.985:
        return ""
    restore_start = refill_start
    if restore_start <= t1:
        restore_start = min(0.985, t1 + 0.002)
    restore_end = min(0.998, restore_start + refill_span)
    if restore_end <= restore_start:
        restore_end = min(0.999, restore_start + 0.01)
    if not (0 < t0 < t1 < restore_start < restore_end < 1):
        return ""
    return (
        '<animate attributeName="opacity" values="1;1;0;0;1;1" '
        'keyTimes="0;%.6f;%.6f;%.6f;%.6f;1" dur="%ss" repeatCount="indefinite"/>'
        % (t0, t1, restore_start, restore_end, duration)
    )


def center(cell):
    w, d = cell
    return LEFT + w * PITCH + CELL // 2, TOP + d * PITCH + CELL // 2


def snake_svg(tour, duration, lag):
    """像素蛇（无眼睛）+ 光晕；尾巴固定在左上角，路径闭环无缝。"""
    if not tour:
        return ""
    if len(tour) == 1:
        x, y = center(tour[0])
        return (
            '<g filter="url(#glow)" transform="translate(%d,%d)">'
            '<rect x="-5" y="-5" width="10" height="10" rx="2.6" class="head"/>'
            "</g>" % (x, y)
        )

    points = [center(cell) for cell in tour]
    path_d = "M" + "L".join("%d %d" % (x, y) for x, y in points)
    steps = len(tour) - 1
    cell_time = duration / steps

    parts = []
    # 尾节 → 身体 → 头，后画的盖在上面；负 begin 让它们一开始就在正确位置
    for body_lag in range(lag, 0, -1):
        size = {3: 7, 2: 8, 1: 9}.get(body_lag, 9)
        opacity = {3: 0.55, 2: 0.72, 1: 0.9}.get(body_lag, 0.9)
        delay = (steps - body_lag) * cell_time
        parts.append(
            '<g><rect x="%s" y="%s" width="%s" height="%s" rx="2" class="body" '
            'fill-opacity="%s" stroke-width="0.9" stroke-opacity="0.65"/>'
            '<animateMotion dur="%ss" begin="-%.3fs" repeatCount="indefinite">'
            '<mpath href="#snake-path"/></animateMotion></g>'
            % (-size / 2, -size / 2, size, size, opacity, duration, delay)
        )
    parts.append(
        '<g><rect x="-5" y="-5" width="10" height="10" rx="2.6" class="head"/>'
        '<animateMotion dur="%ss" repeatCount="indefinite">'
        '<mpath href="#snake-path"/></animateMotion></g>' % duration
    )

    return '<g filter="url(#glow)">' + "".join(parts) + "</g>"


def build_svg(
    weeks,
    dates,
    levels,
    palette_name,
    duration,
    tour,
    arrival,
    return_start,
    total_contributions=None,
):
    palette = PALETTES[palette_name]
    cells_colors = palette["cells"]
    weeks_count = len(weeks)
    grid_width = weeks_count * PITCH - GAP
    width = LEFT + grid_width + 4
    height = TOP + 7 * PITCH - GAP + 6
    steps = max(0, len(tour) - 1)
    lag = 3 if steps > 3 else (max(1, steps - 1) if steps >= 2 else 0)
    refill_start = 0.9
    refill_span = max(0.08, min(0.22, 1.0 / duration)) if duration else 0.1
    if steps > 0:
        refill_start = ((return_start + 1 - lag) % steps) / float(steps)

    cells = []
    for w in range(weeks_count):
        for d in range(7):
            level = levels[w][d]
            x = LEFT + w * PITCH
            y = TOP + d * PITCH
            # 每格都先铺一层“空贡献格”，吃掉彩色层后露出的就是空白色
            cells.append(
                '<rect class="c0" x="%d" y="%d" width="%d" height="%d" rx="2"/>'
                % (x, y, CELL, CELL)
            )
            if level > 0:
                step = arrival.get((w, d))
                anim = (
                    cell_animation(step, steps, lag, duration, refill_start, refill_span)
                    if step is not None
                    else ""
                )
                if anim:
                    cells.append(
                        '<rect class="c%d" x="%d" y="%d" width="%d" height="%d" rx="2">%s</rect>'
                        % (level, x, y, CELL, CELL, anim)
                    )
                else:
                    cells.append(
                        '<rect class="c%d" x="%d" y="%d" width="%d" height="%d" rx="2"/>'
                        % (level, x, y, CELL, CELL)
                    )

    css = CSS_TEMPLATE % {
        "axis": palette["axis"],
        "c0": cells_colors[0],
        "c1": cells_colors[1],
        "c2": cells_colors[2],
        "c3": cells_colors[3],
        "c4": cells_colors[4],
        "empty_stroke": palette["empty_stroke"],
        "head": palette["head"],
        "body": palette["body"],
        "halo": palette["halo"],
    }

    defs = []
    snake = ""
    if tour:
        if steps >= 2:
            # 把闭环旋转 lag 步：t=0 时尾巴正好在左上角第一格
            rotated = tour[lag:] + tour[1 : lag + 1]
            path_d = "M" + "L".join(
                "%d %d" % center(cell) for cell in rotated
            )
            defs.append('<path id="snake-path" d="%s" fill="none"/>' % path_d)
        defs.append(
            '<filter id="glow" filterUnits="userSpaceOnUse" x="0" y="0" '
            'width="%d" height="%d" color-interpolation-filters="sRGB">'
            '<feGaussianBlur in="SourceGraphic" stdDeviation="6" result="wide"/>'
            '<feComponentTransfer in="wide" result="wideGlow">'
            '<feFuncA type="linear" slope="0.45"/></feComponentTransfer>'
            '<feGaussianBlur in="SourceGraphic" stdDeviation="2.4" result="near"/>'
            '<feComponentTransfer in="near" result="nearGlow">'
            '<feFuncA type="linear" slope="1.2"/></feComponentTransfer>'
            "<feMerge><feMergeNode in=\"wideGlow\"/><feMergeNode in=\"nearGlow\"/>"
            "<feMergeNode in=\"SourceGraphic\"/></feMerge>"
            "</filter>" % (width, height)
        )
        snake = snake_svg(rotated if steps >= 2 else tour, duration, lag)

    if total_contributions is None:
        total_contributions = sum(sum(row) for row in weeks)
    title = "WWSTA 的 GitHub 提交记录：像素蛇自动寻找并吃掉贡献格"
    desc = "最近一年 %d 次贡献；月份为横轴，周一、周三、周五为纵轴。" % total_contributions

    svg = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="%d" '
        'viewBox="0 0 %d %d" role="img" aria-label="%s">' % (width, height, width, height, title),
        "<title>%s</title>" % title,
        "<desc>%s</desc>" % desc,
        "<style>%s</style>" % css,
    ]
    if defs:
        svg.append("<defs>%s</defs>" % "".join(defs))
    svg.append("".join(cells))
    svg.append(month_labels(dates, width))
    svg.append(weekday_labels())
    if snake:
        svg.append(snake)
    svg.append("</svg>")
    return "\n".join(svg)


def write_svg(path, content):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-snake-", suffix=".svg", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def fetch_graphql(login, token):
    payload = json.dumps({"query": GRAPHQL_QUERY, "variables": {"login": login}}).encode("utf-8")
    req = request.Request(
        "https://api.github.com/graphql",
        data=payload,
        headers={
            "Authorization": "bearer %s" % token,
            "Content-Type": "application/json",
            "Accept": "application/vnd.github+json",
            "User-Agent": "wwsta-homepage-snake/1.0",
        },
        method="POST",
    )
    try:
        with request.urlopen(req, timeout=30) as response:
            body = response.read().decode("utf-8", "replace")
    except error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise RuntimeError("GitHub GraphQL HTTP %s：%s" % (exc.code, detail))
    except error.URLError as exc:
        raise RuntimeError("GitHub GraphQL 网络错误：%s" % exc.reason)

    data = json.loads(body)
    if data.get("errors"):
        raise RuntimeError("GitHub GraphQL 返回错误：%s" % json.dumps(data["errors"])[:300])
    user = (data.get("data") or {}).get("user")
    if not user:
        raise RuntimeError("GitHub GraphQL 未返回用户数据")

    calendar = (user.get("contributionsCollection") or {}).get("contributionCalendar") or {}
    api_weeks = calendar.get("weeks") or []
    if not api_weeks:
        raise RuntimeError("贡献日历为空")

    weeks = []
    dates = []
    for week in api_weeks:
        row = [0] * 7
        drow = [None] * 7
        for day in week.get("contributionDays") or []:
            try:
                weekday = int(day.get("weekday", 0))
            except (TypeError, ValueError):
                weekday = 0
            if not 0 <= weekday < 7:
                continue
            row[weekday] = max(0, int(day.get("contributionCount") or 0))
            drow[weekday] = day.get("date")
        known = next((i for i, value in enumerate(drow) if value), None)
        if known is not None:
            base = parse_date(drow[known]) - timedelta(days=known)
            for i in range(7):
                if drow[i] is None:
                    drow[i] = (base + timedelta(days=i)).isoformat()
        weeks.append(row)
        dates.append(drow)
    return weeks, dates


def fetch_html(url, proxy=None):
    handlers = []
    if proxy:
        handlers.append(request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = request.build_opener(*handlers)
    req = request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml",
        },
    )
    try:
        with opener.open(req, timeout=30) as response:
            return response.read().decode("utf-8", "replace")
    except error.HTTPError as exc:
        raise RuntimeError("HTTP %s：%s" % (exc.code, url))
    except error.URLError as exc:
        raise RuntimeError("网络错误：%s（%s）" % (exc.reason, url))


def parse_calendar_page(page):
    """从公开贡献日历 HTML 中解析 {日期: 贡献数}。"""
    tips = {}
    for match in re.finditer(
        r"<tool-tip\b[^>]*\bfor=\"([^\"]+)\"[^>]*>(.*?)</tool-tip>",
        page,
        re.S,
    ):
        text = re.sub(r"<[^>]+>", "", match.group(2))
        text = html_lib.unescape(text).strip()
        tips[match.group(1)] = text

    counts = {}
    for tag in re.findall(r"<td\b[^>]*>", page):
        if "ContributionCalendar-day" not in tag:
            continue
        date_match = re.search(r'data-date="([0-9-]+)"', tag)
        if not date_match:
            continue
        iso = date_match.group(1)
        cell_id_match = re.search(r'id="([^"]+)"', tag)
        tip = tips.get(cell_id_match.group(1), "") if cell_id_match else ""
        count = 0
        number_match = re.match(r"^([0-9][0-9,]*)\s+contributions?\b", tip)
        if number_match:
            count = int(number_match.group(1).replace(",", ""))
        elif tip.startswith("No contribution"):
            count = 0
        else:
            level_match = re.search(r'data-level="([0-9])"', tag)
            if level_match and level_match.group(1) != "0":
                count = 1
        counts[iso] = count
    return counts


def fetch_html_counts(login, proxy, today):
    counts = {}
    for year in (today.year - 1, today.year):
        url = (
            "https://github.com/users/%s/contributions"
            "?from=%d-01-01&to=%d-12-31" % (login, year, year)
        )
        try:
            page = fetch_html(url, proxy)
        except RuntimeError as exc:
            print("warning: %d 年公开贡献日历获取失败：%s" % (year, exc), file=sys.stderr)
            continue
        part = parse_calendar_page(page)
        if not part:
            print("warning: %d 年公开贡献日历没有解析到数据" % year, file=sys.stderr)
            continue
        counts.update(part)
        print("  %d 年：%d 天，%d 次贡献" % (year, len(part), sum(part.values())))
    if not counts:
        raise RuntimeError("无法解析 GitHub 公开贡献日历")
    return counts


def resolve_data(args):
    if args.demo:
        start = parse_date(args.start) if args.start else rolling_start(date.today())
        counts = demo_counts(start, args.weeks)
        return grid_from_counts(counts, start, args.weeks), "demo"

    if args.html_file:
        counts = {}
        for path in args.html_file:
            page = Path(path).read_text(encoding="utf-8", errors="replace")
            part = parse_calendar_page(page)
            print("  %s：%d 天，%d 次贡献" % (path, len(part), sum(part.values())))
            counts.update(part)
        if not counts:
            raise RuntimeError("本地贡献日历没有解析到数据")
        today = date.today()
        start = parse_date(args.start) if args.start else rolling_start(today)
        return grid_from_counts(counts, start, args.weeks), "html-file"

    if args.html:
        today = date.today()
        counts = fetch_html_counts(args.login, args.proxy, today)
        start = parse_date(args.start) if args.start else rolling_start(today)
        return grid_from_counts(counts, start, args.weeks), "html"

    if args.contrib_json:
        raw = json.loads(Path(args.contrib_json).read_text(encoding="utf-8"))
        counts = raw.get("counts", raw) if isinstance(raw, dict) else {}
        today = date.today()
        start = parse_date(args.start) if args.start else rolling_start(today)
        return grid_from_counts(counts, start, args.weeks), "json"

    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        raise RuntimeError(
            "未设置 GH_TOKEN / GITHUB_TOKEN；本地可改用 --html、--html-file 或 --demo"
        )
    print("通过 GitHub GraphQL 获取 %s 的贡献日历..." % args.login)
    weeks, dates = fetch_graphql(args.login, token)
    return (weeks, dates), "graphql"


def main():
    parser = argparse.ArgumentParser(description="生成提交记录像素蛇 SVG（亮/暗两版）")
    parser.add_argument("--login", default=LOGIN, help="GitHub 用户名")
    parser.add_argument("--demo", action="store_true", help="使用确定性示例数据")
    parser.add_argument("--html", action="store_true", help="解析 GitHub 公开贡献日历（无需 token）")
    parser.add_argument(
        "--html-file",
        action="append",
        default=[],
        help="本地贡献日历 HTML（可重复，离线生成）",
    )
    parser.add_argument("--proxy", default=None, help="浏览器代理，例如 http://127.0.0.1:10808")
    parser.add_argument("--contrib-json", default=None, help="日期→贡献数 JSON 文件")
    parser.add_argument("--start", default=None, help="窗口起始周日（YYYY-MM-DD）")
    parser.add_argument("--weeks", type=int, default=53, help="周数，默认 53")
    parser.add_argument("--out-dir", default=str(ROOT / "assets"), help="输出目录")
    args = parser.parse_args()

    try:
        (weeks, dates), source = resolve_data(args)
        if not weeks or len(weeks) < 2:
            raise RuntimeError("贡献周数不足，无法生成")

        levels = compute_levels(weeks)
        tour, arrival, return_start, return_steps = build_tour(levels)
        steps = max(0, len(tour) - 1)
        duration = max(7, min(15, int(round(steps * 0.06)))) if steps else 20

        total = sum(sum(row) for row in weeks)
        active = sum(1 for row in weeks for c in row if c > 0)
        print(
            "数据来源：%s；%d 周，%d 次贡献，%d 个活跃日，"
            "寻食路线 %d 步（含返程 %d 步），循环 %d 秒"
            % (source, len(weeks), total, active, steps, return_steps, duration)
        )

        out_dir = Path(args.out_dir)
        for name, palette in (("light", "light"), ("dark", "dark")):
            svg = build_svg(
                weeks, dates, levels, palette, duration, tour, arrival, return_start
            )
            path = out_dir / ("contribution-snake-%s.svg" % name)
            write_svg(path, svg)
            try:
                shown = path.resolve().relative_to(ROOT)
            except ValueError:
                shown = path
            print("已写入 %s" % shown)
    except Exception as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())