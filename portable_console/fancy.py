"""Rounded, anti-aliased buttons with an icon, drawn with Pillow (Tk has no rounded widgets)."""
from pathlib import Path
import tkinter as tk

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageTk

FONTS = Path(r"C:\Windows\Fonts")
SCALE = 3  # Supersampling for smooth corners and glyphs.
VARIANTS = {
    "primary": {"fill": ("#1d4ed8", "#3b82f6"), "hover": ("#1e40af", "#2563eb"), "text": "#ffffff", "shadow": (37, 99, 235, 90)},
    "soft": {"fill": ("#e6efff", "#eef4ff"), "hover": ("#d6e4ff", "#e2ecff"), "text": "#1d4ed8", "shadow": None},
    "plain": {"fill": ("#ffffff", "#ffffff"), "hover": ("#f1f5f9", "#f1f5f9"), "text": "#0f1f36", "shadow": (15, 31, 54, 28), "border": "#e2e8f0"},
}


def _font(names, size):
    for name in names:
        try:
            return ImageFont.truetype(str(FONTS/name), size)
        except OSError:
            continue
    return ImageFont.load_default(size)


def draw(text, glyph, variant, hover=False, height=40, pad=18, disabled=False):
    spec = VARIANTS[variant]
    s = SCALE
    text_font = _font(["msyhbd.ttc", "msyh.ttc"], 14*s)
    icon_font = _font(["SegoeIcons.ttf", "segmdl2.ttf"], 16*s)
    probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    text_w = probe.textlength(text, font=text_font)
    icon_w = 16*s + 9*s if glyph else 0
    margin = 6*s  # Room for the shadow.
    w = int(pad*2*s + icon_w + text_w) + margin*2
    h = height*s + margin*2
    image = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    box = (margin, margin, w-margin, h-margin-s)
    radius = 10*s
    if spec["shadow"] and not disabled:
        shadow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        ImageDraw.Draw(shadow).rounded_rectangle((box[0]+2*s, box[1]+4*s, box[2]-2*s, box[3]+2*s), radius=radius, fill=spec["shadow"])
        image = Image.alpha_composite(image, shadow.filter(ImageFilter.GaussianBlur(4*s)))
    left, right = spec["hover" if hover else "fill"]
    if disabled:
        left = right = "#cbd5e1" if variant == "primary" else "#f1f5f9"
    gradient = Image.new("RGBA", (w, h))
    a, b = Image.new("RGBA", (w, h), left), Image.new("RGBA", (w, h), right)
    ramp = Image.linear_gradient("L").rotate(90).resize((w, h))
    gradient = Image.composite(b, a, ramp)
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle(box, radius=radius, fill=255)
    image.paste(gradient, (0, 0), mask)
    pen = ImageDraw.Draw(image)
    if spec.get("border"):
        pen.rounded_rectangle(box, radius=radius, outline=spec["border"], width=s)
    color = "#94a3b8" if disabled else spec["text"]
    x = margin + pad*s
    middle = (box[1]+box[3])/2
    if glyph:
        pen.text((x, middle), glyph, font=icon_font, fill=color, anchor="lm")
        x += icon_w
    pen.text((x, middle), text, font=text_font, fill=color, anchor="lm")
    return image.resize((w//s, h//s), Image.LANCZOS)


class ImageButton(tk.Label):
    def __init__(self, parent, text, command, glyph="", variant="primary", bg="#f4f7fb", height=40):
        self.command, self.enabled = command, True
        self.images = {state: ImageTk.PhotoImage(draw(text, glyph, variant, hover=state == "hover", height=height, disabled=state == "disabled"))
                       for state in ("normal", "hover", "disabled")}
        super().__init__(parent, image=self.images["normal"], bg=bg, bd=0, cursor="hand2", takefocus=1)
        self.bind("<Enter>", lambda _e: self.enabled and self.configure(image=self.images["hover"]))
        self.bind("<Leave>", lambda _e: self.enabled and self.configure(image=self.images["normal"]))
        self.bind("<Button-1>", lambda _e: self.enabled and self.command())
        self.bind("<Return>", lambda _e: self.enabled and self.command())

    def set_enabled(self, enabled):
        self.enabled = enabled
        self.configure(image=self.images["normal" if enabled else "disabled"], cursor="hand2" if enabled else "arrow")
