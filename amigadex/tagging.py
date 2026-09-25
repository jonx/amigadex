"""Keyword rules that tag news and projects with the Amiga platforms they concern.

Rules are deliberately simple and readable so the community can correct them.
"""

import re

# tag -> patterns (matched case-insensitively on word boundaries)
PLATFORMS = {
    "aros": [r"aros", r"icaros", r"aros\s*one", r"aeros"],
    "morphos": [r"morphos"],
    "amigaos4": [r"amigaos\s*4(\.\d)?", r"os\s*4(\.\d)?", r"aos4", r"amigaone", r"sam4[46]0", r"x5000", r"a1222"],
    "amigaos3": [r"amigaos\s*3(\.\d+)?", r"os\s*3\.\d", r"aos3", r"kickstart", r"workbench\s*[123]\.\d", r"680[0-6]0", r"68k", r"m68k"],
    "classic-hw": [r"a500", r"a600", r"a1200", r"a2000", r"a3000", r"a4000", r"cd32", r"cdtv", r"aga", r"ocs", r"ecs", r"vampire", r"apollo\s*68080", r"pistorm", r"accelerator"],
    "emulation": [r"uae", r"winuae", r"fs-uae", r"amiberry", r"emulat\w*"],
}

# Rough category; first match wins, and author-chosen topics are tried before
# the free-text description (see category()).
CATEGORIES = [
    ("emulator", [r"emulator", r"uae", r"winuae", r"fs-uae", r"amiberry"]),
    ("game", [r"game", r"games", r"demake", r"platformer", r"shoot.?em.?up", r"adventure"]),
    ("demo", [r"demo", r"demoscene", r"intro", r"cracktro", r"megademo"]),
    ("hardware", [r"pcb", r"kicad", r"fpga", r"verilog", r"vhdl", r"gerber", r"hardware", r"pistorm", r"accelerator"]),
    ("dev-tool", [r"compiler", r"assembler", r"toolchain", r"gcc", r"vbcc", r"vasm", r"sdk", r"debugger", r"cross.?compil\w*", r"build\s+system"]),
    ("driver", [r"driver", r"\w+\.device", r"usb", r"network\s+stack", r"sana-?ii", r"ahi", r"rtg", r"picasso96", r"p96",
                r"cybergraphics", r"file\s*system", r"filesystem", r"handler"]),
    ("port", [r"port\s+(?:of|for|to)", r"ported\s+(?:to|from)"]),
    ("library", [r"library", r"\w+\.library", r"framework", r"bindings", r"sdl2?"]),
    ("utility", [r"tool", r"tools", r"utility", r"utilities", r"commodity", r"file\s*manager", r"editor", r"player", r"browser"]),
]


def _compile(patterns):
    return re.compile(r"(?<![a-z0-9])(?:" + "|".join(patterns) + r")(?![a-z0-9])", re.I)


_PLATFORM_RE = {tag: _compile(p) for tag, p in PLATFORMS.items()}
_CATEGORY_RE = [(cat, _compile(p)) for cat, p in CATEGORIES]


def platforms(*texts):
    blob = " ".join(t for t in texts if t)
    return sorted(tag for tag, rx in _PLATFORM_RE.items() if rx.search(blob))


def category(*texts):
    """`texts` in priority order, e.g. (topics, description, name)."""
    for text in texts:
        for cat, rx in _CATEGORY_RE:
            if text and rx.search(text):
                return cat
    return "other"
