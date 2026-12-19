"""Window-local styles and drawing primitives for the history and reports UI."""
import tkinter as tk
from tkinter import ttk, font
from PIL import Image, ImageDraw, ImageFont, ImageTk

BG = "#f3f6fb"
WHITE = "#ffffff"
INK = "#142744"
TEXT = "#354968"
MUTED = "#62748e"
LINE = "#dfe6ef"
BLUE = "#215ee5"
FONT = "Microsoft YaHei UI"
ICONS = "Segoe Fluent Icons"
PALE = "#edf3ff"


def label(parent, text="", *, size=10, color=TEXT, strong=False, bg=WHITE, **kw):
    return tk.Label(parent, text=text, font=(FONT, size, "bold" if strong else "normal"),
                    bg=bg, fg=color, bd=0, padx=0, pady=0, **kw)


def _shape(width, height, radius, fill, outline=None):
    scale = 4
    w, h = width*scale, height*scale
    im = Image.new("RGBA", (w, h))
    ImageDraw.Draw(im).rounded_rectangle((0, 0, w-1, h-1), radius*scale, fill=fill,
                                         outline=outline, width=scale)
    return im.resize((width, height), Image.Resampling.LANCZOS)


def styles(root):
    """Keep image elements alive for the lifetime of this Tcl interpreter."""
    if hasattr(root, "_usage_assets"):
        return root._usage_assets
    style = ttk.Style(root)
    images = {}
    icon = ICONS if ICONS in font.families(root) else "Segoe MDL2 Assets"

    def shape(name, color, edge=None, radius=6):
        # Tk tiles the centre of a nine-slice image. Tiny centres make a large
        # panel issue tens of thousands of draw calls on remote Windows desktops.
        w, h = (364, 196) if name=="card" else (54, 32)
        images[name] = ImageTk.PhotoImage(_shape(w, h, radius, color, edge), master=root)
        return images[name]

    style.element_create("Ledger.card", "image", shape("card", WHITE, LINE, 10), border=11, sticky="nsew")
    style.layout("Ledger.TFrame", [("Ledger.card", {"sticky": "nsew"})])
    style.configure("Ledger.TFrame", background=BG)
    # Native notebook keeps its selection API, events and keyboard navigation.
    # Its caption strip is in the title bar so no system-themed tabs show through.
    style.layout("Ledger.TNotebook.Tab", [])
    style.layout("Ledger.TNotebook", [("Notebook.padding", {"sticky":"nsew"})])
    style.configure("Ledger.TNotebook", borderwidth=0, background=BG, tabmargins=0)
    for name, fg, normal, edge, hover, disabled in (
        ("Action", WHITE, BLUE, BLUE, "#164dc4", "#a2bbed"),
        ("Outline", TEXT, WHITE, "#d6dfeb", "#f3f7ff", "#f7f9fc"),
        ("Quiet", BLUE, WHITE, WHITE, PALE, WHITE),
        ("Nav", MUTED, WHITE, WHITE, "#f4f7fd", WHITE),
        ("Current", BLUE, WHITE, WHITE, "#f4f7fd", WHITE),
    ):
        element = "Ledger" + name
        key = element + ".TButton"
        style.element_create(element+".surface", "image", shape(name, normal, edge),
                             ("disabled", shape(name+"Off", disabled, disabled if name!="Outline" else LINE)),
                             ("pressed", shape(name+"Down", hover, edge)),
                             ("focus", shape(name+"Focus", normal, "#90b2ff")),
                             ("active", shape(name+"Over", hover, edge)), border=8, sticky="nsew")
        style.layout(key, [(element+".surface", {"sticky":"nsew", "children":[
            ("Button.padding", {"sticky":"nsew", "children":[("Button.label", {"sticky":"nsew"})]})]})])
        nav = name in ("Nav", "Current")
        style.configure(key, font=(FONT, 11 if nav else 10, "bold" if name in ("Action","Current") else "normal"),
                        padding=(12, 6) if nav else (9, 2) if name!="Quiet" else (4, 2),
                        width=0, anchor="center", foreground=fg, background=WHITE)
        style.map(key, foreground=[("disabled", WHITE if name=="Action" else "#91a1b7"), ("!disabled",fg)],
                  background=[("!disabled",WHITE),("disabled",WHITE)])
    style.configure("Ledger.Treeview", font=(FONT,10), background=WHITE, fieldbackground=WHITE,
                    foreground=INK, rowheight=max(46, font.Font(root=root, font=(FONT,10)).metrics("linespace")+18),
                    borderwidth=0, relief="flat", lightcolor=WHITE, darkcolor=WHITE,
                    bordercolor=WHITE, indent=0)
    style.layout("Ledger.Treeview", [("Treeview.treearea", {"sticky":"nswe"})])
    style.configure("Ledger.Treeview.Heading", foreground="#556982", background="#f3f6fb",
                    font=(FONT,9,"bold"), padding=(2,10), relief="flat", borderwidth=0)
    style.map("Ledger.Treeview.Heading", background=[("active","#f3f6fb")])
    style.map("Ledger.Treeview", background=[("selected","#e8f1ff")], foreground=[("selected","#153d82")])
    style.configure("Ledger.TCheckbutton", font=(FONT,10), foreground=TEXT,
                    background=WHITE, focuscolor=WHITE, padding=2)
    style.configure("Ledger.TEntry", padding=7, bordercolor=LINE, fieldbackground="#f8faff")
    style.configure("Ledger.TCombobox", padding=7, arrowsize=14, bordercolor=LINE,
                    lightcolor=LINE, darkcolor=LINE, arrowcolor=TEXT)
    style.map("Ledger.TCombobox", fieldbackground=[("readonly", "#f8faff")],
              foreground=[("readonly", INK)], background=[("readonly",WHITE)])
    root._usage_assets = (images, icon)
    return root._usage_assets


def tile(parent, symbol, icon_font, fg, bg, size=40):
    image = ImageTk.PhotoImage(_shape(size, size, 10, bg), master=parent)
    item = tk.Label(parent, image=image, text=symbol, font=(icon_font, 15), fg=fg,
                    compound="center", bg=WHITE, bd=0, padx=0, pady=0)
    item.tile_image = image
    return item


def button(parent, text, command, variant="Outline", **kw):
    item = ttk.Button(parent, text=text, command=command, style="Ledger"+variant+".TButton",
                      cursor="hand2", **kw)
    symbol = {"刷新":"\ue72c", "关联脚本 / 原登记人":"\ue71b", "人工确认时段":"\ue70f",
              "复制批次编号":"\ue8c8", "复制登记编号":"\ue8c8", "统计说明":"\ue897",
              "导出 CSV":"\ue896"}.get(text)
    if symbol:
        try:
            face = ImageFont.truetype("segmdl2.ttf", 30)
        except OSError:
            return item
        def glyph(tint):
            image = Image.new("RGBA",(45,40))
            ImageDraw.Draw(image).text((16,19),symbol,anchor="mm",fill=tint,font=face)
            return ImageTk.PhotoImage(image.resize((22,20),Image.Resampling.LANCZOS),master=item)
        item.normal_icon = glyph({"Action":WHITE,"Quiet":BLUE}.get(variant,TEXT))
        item.off_icon = glyph(WHITE if variant=="Action" else "#94a5bd")
        item.configure(compound="left", image=(item.normal_icon,"disabled",item.off_icon))
    return item


def card(parent):
    return ttk.Frame(parent, style="Ledger.TFrame", padding=(1, 1))


def metric_row(parent, icon_font, specs):
    row = tk.Frame(parent, bg=BG)
    row.pack(fill="x", pady=(0, 16))
    values = []
    for i, (title, symbol, fg, tint) in enumerate(specs):
        row.columnconfigure(i, weight=1, uniform="metrics")
        shell = card(row)
        shell.grid(row=0, column=i, sticky="nsew", padx=(0 if i==0 else 7, 0 if i==len(specs)-1 else 7))
        content = tk.Frame(shell, bg=WHITE)
        content.pack(fill="both", expand=True, padx=18, pady=13)
        tile(content, symbol, icon_font, fg, tint, 44).pack(side="left", padx=(0,14))
        right = tk.Frame(content, bg=WHITE)
        right.pack(side="left")
        label(right, title, color=MUTED, size=9).pack(anchor="w")
        value = label(right, "—", strong=True, size=18, color=INK)
        value.pack(anchor="w")
        values.append(value)
    return values


def table(parent, columns, *, indicators=False):
    frame = tk.Frame(parent, bg=WHITE)
    frame.pack(fill="both", expand=True, padx=1)
    frame.columnconfigure(0, weight=1)
    frame.rowconfigure(0, weight=1)
    tree = ttk.Treeview(frame, columns=[item[0] for item in columns if item[0]!="#0"],
                        show="tree headings" if indicators else "headings",
                        style="Ledger.Treeview", selectmode="browse", height=4, takefocus=True)
    for key, title, width in columns:
        tree.heading(key, text=title, anchor="center")
        tree.column(key, width=width, minwidth=width, anchor="center", stretch=key!="#0")
    tree.tag_configure("shade", background="#f8fafd")
    tree.grid(row=0, column=0, sticky="nsew")
    for axis, orient, pos in (("y","vertical",(0,1)), ("x","horizontal",(1,0))):
        scroll = ttk.Scrollbar(frame, orient=orient, command=getattr(tree, axis+"view"))
        scroll.grid(row=pos[0], column=pos[1], sticky="ns" if axis=="y" else "ew")
        scroll.grid_remove()

        def toggle(first, last, bar=scroll):
            visible = float(first)>0 or float(last)<1
            if visible != bool(bar.winfo_manager()):
                bar.grid() if visible else bar.grid_remove()
            bar.set(first, last)
        tree.configure(**{axis+"scrollcommand":toggle})
    tree.blank = label(tree, "", size=10, color=MUTED, justify="center")
    tree.sort_key = None
    tree.reverse = False
    tree.titles = {key:title for key,title,_ in columns}
    tree.hidden_rows = []
    tree.query = tk.StringVar(master=tree)
    for key in tree.titles:
        tree.heading(key,command=lambda k=key:order_table(tree,k))
    tree.query.trace_add("write",lambda *_:order_table(tree))
    return tree


def search(parent, tree, width=14):
    label(parent,"本页搜索",size=9,color=MUTED).pack(side="left",padx=(0,6))
    field=ttk.Entry(parent,textvariable=tree.query,width=width,style="Ledger.TEntry")
    field.pack(side="left",padx=(0,8))
    field.bind("<Escape>",lambda _:tree.query.set(""))
    return field


def reset_table(tree):
    tree.delete(*tree.get_children(),*tree.hidden_rows)
    tree.hidden_rows.clear()


def order_table(tree,column=None):
    if column is not None:
        tree.reverse=not tree.reverse if tree.sort_key==column else False
        tree.sort_key=column
        for key,title in tree.titles.items():
            tree.heading(key,text=title+((" ↓" if tree.reverse else " ↑") if key==column else ""))
    rows=[*tree.get_children(),*tree.hidden_rows]
    if not rows:
        return
    query=tree.query.get().strip().casefold()
    def matches(i):
        return not query or query in " ".join([i,str(tree.item(i,"text")),*map(str,tree.item(i,"values"))]).casefold()
    def value(i):
        raw=str(tree.item(i,"text") if tree.sort_key=="#0" else tree.set(i,tree.sort_key))
        try:
            if raw.count(":")==2 and " " not in raw:
                h,m,s=map(int,raw.split(":"))
                return (0,h*3600+m*60+s)
            return (0,float(raw))
        except ValueError:
            return (1,raw.casefold())
    if tree.sort_key:
        rows.sort(key=value,reverse=tree.reverse)
    shown=[i for i in rows if matches(i)]
    visible=set(shown)
    tree.hidden_rows=[i for i in rows if i not in visible]
    for i in tree.selection():
        if i not in visible:
            tree.selection_remove(i)
    tree.set_children("",*shown)
    for index,i in enumerate(shown):
        tree.item(i,tags=row_tags(index))
    empty(tree,None if shown else "本页没有匹配结果，请修改搜索条件")


def empty(tree, text=None):
    if text:
        tree.blank.configure(text=text)
        tree.blank.place(relx=.5, rely=.5, y=15, anchor="center")
    else:
        tree.blank.place_forget()


def row_tags(index):
    return ("shade",) if index%2 else ()


def state_indicator(tree, state):
    text, foreground, background = {
        "running": ("求解中", "#047857", "#daf7ec"),
        "present": ("已发现", "#a25c06", "#fff0d6"),
        "paused": ("已暂停", "#a25c06", "#fff0d6"),
        "stopped": ("已停止", "#596c83", "#e8eef5"),
        "starting": ("准备中", BLUE, PALE),
        "loading": ("加载中", BLUE, PALE),
        "ready": ("待求解", BLUE, PALE),
    }.get(state, ("待核实", "#a25c06", "#fff0d6"))
    cache = getattr(tree, "_indicators", {})
    tree._indicators = cache
    if text not in cache:
        try:
            face = ImageFont.truetype("msyh.ttc", 26)
        except OSError:
            return {"text":text}
        badge = _shape(154, 52, 25, background)
        draw = ImageDraw.Draw(badge)
        draw.ellipse((18, 20, 30, 32), fill=foreground)
        draw.text((91, 24), text, font=face, fill=foreground, anchor="mm")
        cache[text] = ImageTk.PhotoImage(badge.resize((77,26),Image.Resampling.LANCZOS), master=tree)
    return {"image":cache[text], "text":""}


def short_code(value):
    """Compact display only. Actions, clipboard and tree iids always use full IDs."""
    raw = value.split(":", 1)[-1]
    return "#"+raw[:8].upper() if len(raw)>8 else value


def fit(text, face, width):
    text = str(text)
    if face.measure(text) <= width:
        return text
    left, right = 0, len(text)
    while left < right:
        mid = (left+right+1)//2
        if face.measure(text[:mid]+"…")<=width:
            left = mid
        else:
            right = mid-1
    return text[:left]+"…"
