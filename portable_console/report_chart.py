"""Render a month's report as one PNG overview (also used for the in-app preview).

Pure Pillow drawing so the SYSTEM service can write it next to the CSV files
without a desktop session.
"""
from datetime import datetime, timedelta
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from local_usage.store import TZ, month_bounds, parse_stamp, union_seconds

W, H = 1600, 1000
BG, SURFACE, BORDER = "#f4f7fb", "#ffffff", "#e2e8f0"
INK, MUTED, FAINT = "#0f1f36", "#64748b", "#94a3b8"
BLUE, BLUE_SOFT, AMBER, AMBER_SOFT, GRID = "#2563eb", "#eaf1ff", "#f59e0b", "#fdecc8", "#eef2f7"
FONTS = Path(r"C:\Windows\Fonts")


def font(size, bold=False):
    for name in (["msyhbd.ttc", "simhei.ttf"] if bold else []) + ["msyh.ttc", "simhei.ttf", "simsun.ttc"]:
        try:
            return ImageFont.truetype(str(FONTS/name), size)
        except OSError:
            continue
    return ImageFont.load_default(size)


def hours_text(value):
    return f"{value:.1f}" if value < 100 else f"{value:.0f}"


def students(report):
    """[(student, id, confirmed_h, pending_h, count)] sorted by total hours."""
    rows = [(r[4], r[3], float(r[5]), float(r[6]), int(r[7])) for r in report["summary"]]
    return sorted(rows, key=lambda r: -(r[2]+r[3]))


def daily(report):
    """Registered hours per calendar day (Beijing time), confirmed and pending."""
    left, right = month_bounds(report["month"])
    days = (datetime.fromtimestamp(right, TZ) - datetime.fromtimestamp(left, TZ)).days
    confirmed, pending = [0.0]*days, [0.0]*days
    first = datetime.fromtimestamp(left, TZ)
    groups = {}
    for row in report["details"]:
        group = groups.setdefault((row[1], row[4]), {"all": [], "closed": []})
        interval = (parse_stamp(row[10]), parse_stamp(row[11]))
        group["all"].append(interval)
        if not str(row[13]).startswith("待确认"):
            group["closed"].append(interval)
    for index in range(days):
        a = (first+timedelta(days=index)).timestamp()
        b = a+86400
        for group in groups.values():
            closed = union_seconds([(max(a, x), min(b, y)) for x, y in group["closed"]])
            total = union_seconds([(max(a, x), min(b, y)) for x, y in group["all"]])
            confirmed[index] += closed/3600
            pending[index] += (total-closed)/3600
    return confirmed, pending


def panel(draw, box, title, note=""):
    draw.rounded_rectangle(box, radius=18, fill=SURFACE, outline=BORDER, width=2)
    draw.text((box[0]+28, box[1]+24), title, fill=INK, font=font(24, True))
    if note:
        draw.text((box[2]-28, box[1]+30), note, fill=MUTED, font=font(17), anchor="ra")


def render(report):
    image = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(image)
    people = students(report)
    confirmed_total = sum(p[2] for p in people)
    pending_total = sum(p[3] for p in people)
    month = datetime.strptime(report["month"], "%Y-%m")

    draw.text((48, 38), f"{month.year} 年 {month.month} 月 · 服务器使用月报", fill=INK, font=font(38, True))
    draw.text((50, 96), f"{report.get('server_name', '')}    ·    生成于 {report['generated']}（北京时间）", fill=MUTED, font=font(19))

    tiles = [("已确认时长", hours_text(confirmed_total), "小时", BLUE), ("使用学生", str(len(people)), "人", INK),
             ("登记次数", str(sum(p[4] for p in people)), "次", INK), ("待确认时长", hours_text(pending_total), "小时", AMBER)]
    tile_w = (W-96-3*20)/4
    for index, (label, value, unit, color) in enumerate(tiles):
        x = 48 + index*(tile_w+20)
        draw.rounded_rectangle((x, 146, x+tile_w, 266), radius=18, fill=SURFACE, outline=BORDER, width=2)
        draw.rectangle((x, 166, x+5, 246), fill=color)
        draw.text((x+30, 166), label, fill=MUTED, font=font(19))
        big = font(42, True)
        draw.text((x+30, 196), value, fill=color, font=big)
        draw.text((x+38+draw.textlength(value, font=big), 214), unit, fill=MUTED, font=font(19))

    # Students: horizontal stacked bars.
    box = (48, 290, 828, 948)
    panel(draw, box, "学生使用时长", "单位：小时 · 重叠登记已去重")
    shown = people[:12]
    if not shown:
        draw.text(((box[0]+box[2])/2, (box[1]+box[3])/2), "本月暂无登记", fill=FAINT, font=font(24), anchor="mm")
    else:
        top, bottom = box[1]+86, box[3]-60
        row_h = min(46, (bottom-top)/len(shown))
        left, right = box[0]+190, box[2]-90
        scale = max(p[2]+p[3] for p in shown) or 1
        for index, (name, sid, ok, wait, _) in enumerate(shown):
            y = top + index*row_h
            draw.text((box[0]+28, y+row_h/2-2), name[:8], fill=INK, font=font(19), anchor="lm")
            draw.text((box[0]+28, y+row_h/2+18), sid[:14], fill=FAINT, font=font(13), anchor="lm")
            bar_h = min(22, row_h*.5)
            y0 = y+row_h/2-bar_h/2
            draw.rounded_rectangle((left, y0, right, y0+bar_h), radius=bar_h/2, fill=GRID)
            x_ok = left + (right-left)*ok/scale
            x_all = left + (right-left)*(ok+wait)/scale
            if x_all-left > 2:
                draw.rounded_rectangle((left, y0, max(x_all, left+bar_h), y0+bar_h), radius=bar_h/2, fill=AMBER_SOFT if wait else BLUE)
            if ok and x_ok-left > 2:
                draw.rounded_rectangle((left, y0, max(x_ok, left+bar_h), y0+bar_h), radius=bar_h/2, fill=BLUE)
            draw.text((max(x_all, left+bar_h)+12, y+row_h/2), hours_text(ok+wait), fill=INK, font=font(18, True), anchor="lm")
        if len(people) > len(shown):
            draw.text((box[0]+28, box[3]-34), f"另有 {len(people)-len(shown)} 名学生，见学生汇总 CSV", fill=MUTED, font=font(16))
    legend_y = box[3]-34
    for x, color, text in [(box[2]-300, BLUE, "已确认"), (box[2]-170, AMBER_SOFT, "待确认")]:
        draw.rounded_rectangle((x, legend_y, x+22, legend_y+14), radius=7, fill=color)
        draw.text((x+30, legend_y+7), text, fill=MUTED, font=font(16), anchor="lm")

    # Daily columns.
    box = (848, 290, W-48, 948)
    panel(draw, box, "每日登记时长", "单位：小时 · 多人同时使用累加")
    ok_days, wait_days = daily(report)
    left, right, top, bottom = box[0]+70, box[2]-28, box[1]+96, box[3]-70
    peak = max([a+b for a, b in zip(ok_days, wait_days)] + [0])
    step = next((s for s in (1, 2, 4, 6, 12, 24, 48, 96, 240) if peak/s <= 5), 500)
    ceiling = max(step, step*int(-(-peak//step)))
    for k in range(int(ceiling/step)+1):
        y = bottom - (bottom-top)*k*step/ceiling
        draw.line((left, y, right, y), fill=GRID, width=2)
        draw.text((left-12, y), f"{k*step:g}", fill=FAINT, font=font(15), anchor="rm")
    slot = (right-left)/len(ok_days)
    width = max(4, slot*.62)
    for index, (ok, wait) in enumerate(zip(ok_days, wait_days)):
        x = left + slot*index + (slot-width)/2
        y_ok = bottom - (bottom-top)*ok/ceiling
        y_all = bottom - (bottom-top)*(ok+wait)/ceiling
        if ok+wait > 0:
            draw.rounded_rectangle((x, y_all, x+width, bottom), radius=min(5, width/2), fill=AMBER_SOFT)
        if ok > 0:
            draw.rounded_rectangle((x, y_ok, x+width, bottom), radius=min(5, width/2), fill=BLUE)
        if index == 0 or (index+1) % 5 == 0:
            draw.text((x+width/2, bottom+16), str(index+1), fill=MUTED, font=font(15), anchor="mt")
    draw.text((right, bottom+40), "日", fill=FAINT, font=font(15), anchor="rt")
    if peak == 0:
        draw.text(((left+right)/2, (top+bottom)/2), "本月暂无登记", fill=FAINT, font=font(24), anchor="mm")

    draw.text((48, H-36), "时长按手工登记起止时间统计，不代表 CPU 使用量；未结束登记列为待确认，不计入已确认时长。", fill=FAINT, font=font(16))
    return image


def save(report, path):
    path = Path(path)
    temporary = path.with_suffix(".tmp.png")
    render(report).save(temporary, optimize=True)
    temporary.replace(path)
    return path


def preview_name(report):
    return f"{report['month']}_{report['device_id'][:8]}_预览.png"
