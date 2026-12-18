import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

W, H, S = 1280, 720, 2
OUT_W, OUT_H = 1120, 630
FPS_MS = 50
FADE_FRAMES = 4

BG = "#0B1020"
PANEL = "#121931"
CARD = "#1A2342"
LINE = "#2B3660"
TEXT = "#F2F4FA"
MUTED = "#9AA3BF"
ACCENT = "#7C9CFF"
GREEN = "#4ADE80"
AMBER = "#FBBF24"
RED = "#F87171"

FONTS = {
    "regular": [("/System/Library/Fonts/Avenir Next.ttc", 7), ("DejaVuSans.ttf", 0)],
    "medium": [("/System/Library/Fonts/Avenir Next.ttc", 5), ("DejaVuSans.ttf", 0)],
    "bold": [("/System/Library/Fonts/Avenir Next.ttc", 0), ("DejaVuSans-Bold.ttf", 0)],
    "mono": [("/System/Library/Fonts/Menlo.ttc", 0), ("DejaVuSansMono.ttf", 0)],
}

STEPS = ["Ask", "Rules", "Workspace", "Plan", "Approve", "Build loop", "Ship"]


@cache
def font(weight: str, size: int) -> ImageFont.FreeTypeFont:
    for path, index in FONTS[weight]:
        try:
            return ImageFont.truetype(path, size * S, index=index)
        except OSError:
            continue
    return ImageFont.load_default(size=size * S)


class Canvas:
    def __init__(self) -> None:
        self.image = Image.new("RGB", (W * S, H * S), BG)
        self.draw = ImageDraw.Draw(self.image)

    def box(self, x0, y0, x1, y1, fill=CARD, outline=None, radius=14, width=2, dashed=False):
        rect = [x0 * S, y0 * S, x1 * S, y1 * S]
        if dashed:
            self.draw.rounded_rectangle(rect, radius * S, fill=fill)
            self._dashes(x0, y0, x1, y1, outline or LINE)
            return
        line_width = width * S if outline is not None else 0
        self.draw.rounded_rectangle(rect, radius * S, fill=fill, outline=outline, width=line_width)

    def _dashes(self, x0, y0, x1, y1, colour, dash=10, gap=7):
        for x in range(int(x0), int(x1), dash + gap):
            for y in (y0, y1):
                self.line(x, y, min(x + dash, x1), y, colour, 2)
        for y in range(int(y0), int(y1), dash + gap):
            for x in (x0, x1):
                self.line(x, y, x, min(y + dash, y1), colour, 2)

    def line(self, x0, y0, x1, y1, colour=LINE, width=2):
        self.draw.line([x0 * S, y0 * S, x1 * S, y1 * S], fill=colour, width=width * S)

    def arrow(self, x0, y0, x1, y1, colour=MUTED, width=3, head=12):
        self.line(x0, y0, x1, y1, colour, width)
        length = max(((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5, 1)
        ux, uy = (x1 - x0) / length, (y1 - y0) / length
        points = [
            (x1, y1),
            (x1 - head * ux - head * 0.6 * uy, y1 - head * uy + head * 0.6 * ux),
            (x1 - head * ux + head * 0.6 * uy, y1 - head * uy - head * 0.6 * ux),
        ]
        self.draw.polygon([(px * S, py * S) for px, py in points], fill=colour)

    def circle(self, cx, cy, r, fill=None, outline=None, width=2):
        box = [(cx - r) * S, (cy - r) * S, (cx + r) * S, (cy + r) * S]
        self.draw.ellipse(box, fill=fill, outline=outline, width=width * S)

    def text(self, x, y, value, size=18, weight="regular", colour=TEXT, anchor="la"):
        self.draw.text((x * S, y * S), value, font=font(weight, size), fill=colour, anchor=anchor)

    def width_of(self, value, size, weight="regular"):
        return font(weight, size).getlength(value) / S

    def wrap(self, x, y, value, width, size=18, weight="regular", colour=TEXT, leading=1.45):
        line, lines = "", []
        for word in value.split():
            candidate = f"{line} {word}".strip()
            if self.width_of(candidate, size, weight) > width and line:
                lines.append(line)
                line = word
            else:
                line = candidate
        lines.append(line)
        for index, text in enumerate(lines):
            self.text(x, y + index * size * leading, text, size, weight, colour)
        return y + len(lines) * size * leading

    def pill(self, x, y, label, colour=ACCENT, filled=True, size=15):
        width = self.width_of(label, size, "medium") + 28
        height = size + 16
        self.box(
            x,
            y,
            x + width,
            y + height,
            fill=colour if filled else None,
            outline=colour,
            radius=height / 2,
        )
        self.text(x + 14, y + height / 2, label, size, "medium", BG if filled else colour, "lm")
        return x + width

    def check(self, cx, cy, colour=GREEN, r=11):
        self.circle(cx, cy, r, fill=colour)
        points = [(cx - r * 0.45, cy), (cx - r * 0.1, cy + r * 0.35), (cx + r * 0.5, cy - r * 0.35)]
        self.draw.line([(px * S, py * S) for px, py in points], fill=BG, width=3 * S)

    def cross(self, cx, cy, colour=RED, r=11):
        self.circle(cx, cy, r, fill=colour)
        d = r * 0.4
        self.line(cx - d, cy - d, cx + d, cy + d, BG, 3)
        self.line(cx - d, cy + d, cx + d, cy - d, BG, 3)

    def lock(self, cx, cy, colour=ACCENT):
        arc = [(cx - 12) * S, (cy - 24) * S, (cx + 12) * S, (cy + 4) * S]
        self.draw.arc(arc, 180, 360, fill=colour, width=4 * S)
        self.line(cx - 12, cy - 10, cx - 12, cy - 2, colour, 4)
        self.line(cx + 12, cy - 10, cx + 12, cy - 2, colour, 4)
        self.box(cx - 18, cy - 4, cx + 18, cy + 22, fill=colour, radius=5)

    def finish(self) -> Image.Image:
        return self.image.resize((OUT_W, OUT_H), Image.Resampling.LANCZOS)


@dataclass
class Scene:
    step: int | None
    title: str
    lines: list[str]
    visual: Callable[[Canvas, int], None]
    beats: int
    holds: list[int] = field(default_factory=list)

    def hold(self, beat: int) -> int:
        if beat < len(self.holds):
            return self.holds[beat]
        return 2800 if beat == self.beats - 1 else 1700


def stepper(c: Canvas, current: int) -> None:
    left, right, y = 90, 1190, 46
    gap = (right - left) / (len(STEPS) - 1)
    c.line(left, y, right, y, LINE, 2)
    c.line(left, y, left + gap * current, y, ACCENT, 2)
    for index, label in enumerate(STEPS):
        x = left + gap * index
        if index < current:
            c.check(x, y, ACCENT, 10)
        elif index == current:
            c.circle(x, y, 11, fill=ACCENT)
            c.circle(x, y, 17, outline=ACCENT, width=2)
        else:
            c.circle(x, y, 9, fill=BG, outline=LINE, width=2)
        colour = TEXT if index == current else MUTED
        c.text(x, y + 26, label, 14, "medium" if index == current else "regular", colour, "ma")


def column(c: Canvas, scene: Scene, beat: int) -> None:
    x = 800
    c.text(x, 150, f"STEP {scene.step + 1} OF {len(STEPS)}", 14, "bold", ACCENT)
    y = c.wrap(x, 176, scene.title, 420, 36, "bold", TEXT, 1.2) + 18
    for line in scene.lines[: beat + 1]:
        c.circle(x + 5, y + 13, 4, fill=ACCENT)
        y = c.wrap(x + 22, y, line, 400, 19, "regular", MUTED) + 16


def panel(c: Canvas) -> None:
    c.box(60, 120, 750, 670, fill=PANEL, radius=22)


def title_visual(c: Canvas, beat: int) -> None:
    c.box(560, 150, 720, 310, fill=PANEL, radius=36)
    c.line(600, 270, 600, 230, ACCENT, 6)
    c.line(600, 230, 680, 230, ACCENT, 6)
    c.line(680, 230, 680, 190, ACCENT, 6)
    c.circle(600, 270, 12, fill=ACCENT)
    c.circle(680, 190, 12, fill=GREEN)
    c.text(640, 380, "Epochvane", 76, "bold", TEXT, "ma")
    if beat >= 1:
        c.text(640, 478, "Durable agents. Governed execution.", 30, "medium", ACCENT, "ma")
    if beat >= 2:
        c.text(
            640,
            532,
            "Turn a one-line request into a reviewed pull request,",
            22,
            "regular",
            MUTED,
            "ma",
        )
        c.text(640, 564, "using AI agents that follow your rules.", 22, "regular", MUTED, "ma")
    if beat >= 3:
        chips = ["Durable: survives restarts", "Governed: you approve", "Isolated: sandboxed"]
        widths = [c.width_of(chip, 15, "medium") + 28 for chip in chips]
        x = 640 - (sum(widths) + 16 * (len(chips) - 1)) / 2
        for chip in chips:
            x = c.pill(x, 622, chip, ACCENT, filled=False) + 16


def ask_visual(c: Canvas, beat: int) -> None:
    c.box(100, 165, 710, 470, fill=CARD, radius=18)
    for i, colour in enumerate((RED, AMBER, GREEN)):
        c.circle(128 + i * 20, 192, 6, fill=colour)
    c.text(200, 192, "Paseo  ·  Epochvane", 15, "medium", MUTED, "lm")
    c.line(100, 218, 710, 218, LINE, 1)
    c.pill(124, 240, "project: demo", ACCENT, filled=False, size=14)
    c.box(260, 300, 686, 420, fill=ACCENT, radius=18)
    c.wrap(
        284,
        318,
        "Add an optional maxLength to slugify and cover it with tests.",
        380,
        21,
        "medium",
        BG,
    )
    if beat >= 1:
        c.text(100, 512, "or start it from", 16, "regular", MUTED)
        x = c.pill(100, 545, "CLI   epochvane run", ACCENT, filled=False)
        c.pill(x + 14, 545, "HTTP   POST /runs", ACCENT, filled=False)


RULE_CARDS = [
    ("Project", "repo, tests, branch rules"),
    ("Profile", "planner · implementer · reviewer"),
    ("Models", "any OpenAI-compatible model"),
    ("Policies", "tools default-deny, approvals"),
]


def rules_visual(c: Canvas, beat: int) -> None:
    for index, (name, detail) in enumerate(RULE_CARDS):
        y = 160 + index * 120
        c.box(100, y, 400, y + 96, fill=CARD, radius=14)
        c.text(124, y + 22, name, 20, "bold")
        c.text(124, y + 56, detail, 15, "regular", MUTED)
    if beat >= 1:
        for index in range(len(RULE_CARDS)):
            c.line(400, 208 + index * 120, 440, 400, LINE, 2)
        c.arrow(440, 400, 470, 400, ACCENT, 3)
        c.box(480, 290, 715, 510, fill=CARD, outline=ACCENT, radius=18)
        c.lock(597, 350)
        c.text(597, 400, "Run snapshot", 22, "bold", TEXT, "ma")
        c.text(597, 436, "sha256 3a45...08ce", 14, "mono", MUTED, "ma")
        c.text(597, 466, "frozen for this run", 15, "regular", ACCENT, "ma")


def workspace_visual(c: Canvas, beat: int) -> None:
    c.text(100, 160, "Git", 15, "bold", MUTED)
    c.line(110, 210, 700, 210, MUTED, 3)
    for x in (140, 260, 380):
        c.circle(x, 210, 8, fill=MUTED)
    c.text(110, 230, "main", 14, "mono", MUTED)
    c.draw.arc([340 * S, 210 * S, 420 * S, 290 * S], 270, 360, fill=ACCENT, width=3 * S)
    c.line(420, 250, 700, 250, ACCENT, 3)
    c.circle(560, 250, 8, fill=ACCENT)
    c.text(440, 266, "epochvane/slugify-truncate", 14, "mono", ACCENT)
    if beat >= 1:
        c.box(100, 320, 710, 640, fill=PANEL, outline=ACCENT, radius=18, dashed=True)
        c.text(124, 344, "Sandbox  ·  Docker container", 16, "bold", ACCENT)
        c.box(124, 384, 400, 470, fill=CARD, radius=12)
        c.text(146, 404, "/workspace", 18, "mono")
        c.text(146, 438, "your branch, mounted", 14, "regular", MUTED)
        c.arrow(690, 258, 404, 420, ACCENT, 2)
    if beat >= 2:
        badges = ["No host access", "CPU & memory limits", "Read-only system", "No git credentials"]
        for index, badge in enumerate(badges):
            c.pill(124 + (index % 2) * 270, 500 + (index // 2) * 56, badge, GREEN, filled=False)


def plan_visual(c: Canvas, beat: int) -> None:
    c.box(100, 165, 710, 285, fill=CARD, radius=16)
    c.circle(158, 225, 32, fill=ACCENT)
    c.text(158, 225, "P", 28, "bold", BG, "mm")
    c.text(210, 200, "Planner", 22, "bold")
    c.text(210, 236, "your model  ·  via gateway", 15, "regular", MUTED)
    c.pill(570, 209, "read-only", AMBER, filled=False, size=14)
    if beat >= 1:
        c.box(100, 315, 710, 620, fill=CARD, radius=16)
        c.text(124, 340, "Plan", 20, "bold")
        c.wrap(
            124,
            378,
            "Truncate after normalising and strip any trailing hyphen.",
            560,
            16,
            "regular",
            MUTED,
        )
        for index, task in enumerate(
            ["Add maxLength option to slugify", "Add tests for maxLength"]
        ):
            y = 450 + index * 70
            c.box(124, y, 686, y + 54, fill=PANEL, radius=10)
            c.box(144, y + 15, 168, y + 39, fill=None, outline=MUTED, radius=6)
            c.text(186, y + 27, task, 17, "medium", TEXT, "lm")


def approve_visual(c: Canvas, beat: int) -> None:
    c.box(100, 165, 710, 600, fill=CARD, radius=18)
    c.circle(130, 200, 7, fill=AMBER)
    c.text(148, 200, "Decision needed  ·  plan-1", 18, "bold", TEXT, "lm")
    c.wrap(
        124,
        240,
        "Add an optional maxLength to slugify that truncates without a trailing hyphen.",
        560,
        17,
        "regular",
        MUTED,
    )
    for index, task in enumerate(["Add maxLength option to slugify", "Add tests for maxLength"]):
        c.text(140, 330 + index * 34, f"{index + 1}.  {task}", 16, "regular", TEXT)
    pressed = beat >= 2
    c.box(124, 500, 300, 556, fill=GREEN, outline=TEXT if pressed else None, radius=12, width=3)
    c.text(212, 528, "Approve", 18, "bold", BG, "mm")
    c.box(316, 500, 480, 556, fill=None, outline=LINE, radius=12)
    c.text(398, 528, "Reject", 18, "medium", MUTED, "mm")
    if beat >= 1:
        c.box(430, 132, 740, 204, fill=PANEL, outline=AMBER, radius=14)
        c.text(452, 152, "Epochvane", 14, "bold", AMBER)
        c.text(452, 177, "slugify-truncate needs a decision", 14, "regular", TEXT)
    if pressed:
        c.check(512, 528, GREEN, 14)
        c.text(536, 528, "Approved by you", 16, "medium", GREEN, "lm")


LOOP = {"implement": (405, 230), "validate": (590, 470), "review": (220, 470)}
LOOP_LABELS = {"implement": "Implement", "validate": "Run tests", "review": "Review"}
LOOP_STATES = [
    {"implement": (ACCENT, "editing code")},
    {"implement": (MUTED, "done"), "validate": (RED, "1 test failing")},
    {
        "implement": (MUTED, "done"),
        "validate": (RED, "1 test failing"),
        "review": (RED, "changes requested"),
    },
    {"implement": (AMBER, "repair round 1 of 3"), "validate": (MUTED, ""), "review": (MUTED, "")},
    {"implement": (MUTED, "done"), "validate": (GREEN, "7 tests passing")},
    {
        "implement": (MUTED, "done"),
        "validate": (GREEN, "7 tests passing"),
        "review": (GREEN, "approved"),
    },
]


def loop_visual(c: Canvas, beat: int) -> None:
    state = LOOP_STATES[beat]
    (ix, iy), (vx, vy), (rx, ry) = LOOP["implement"], LOOP["validate"], LOOP["review"]
    c.arrow(ix + 70, iy + 45, vx - 30, vy - 50, MUTED, 3)
    c.arrow(vx - 102, vy, rx + 102, ry, MUTED, 3)
    repairing = beat == 3
    c.arrow(
        rx + 30, ry - 50, ix - 70, iy + 45, AMBER if repairing else MUTED, 4 if repairing else 3
    )
    if repairing:
        c.text(200, 330, "feedback", 15, "medium", AMBER)
    for name, (cx, cy) in LOOP.items():
        colour, note = state.get(name, (LINE, ""))
        active = colour not in (LINE, MUTED)
        c.box(
            cx - 100,
            cy - 44,
            cx + 100,
            cy + 44,
            fill=CARD,
            outline=colour,
            radius=16,
            width=3 if active else 2,
        )
        c.text(cx, cy - 10, LOOP_LABELS[name], 20, "bold", TEXT, "mm")
        if note:
            c.text(cx, cy + 20, note, 14, "medium", colour if active else MUTED, "mm")
        if colour == GREEN:
            c.check(cx + 100, cy - 44)
        if colour == RED:
            c.cross(cx + 100, cy - 44)
    c.text(405, 610, "all inside the sandbox", 15, "regular", MUTED, "ma")


def ship_visual(c: Canvas, beat: int) -> None:
    c.box(100, 160, 710, 220, fill=CARD, radius=14)
    c.check(130, 190)
    c.text(152, 190, "publish-1  ·  approved by you", 17, "medium", TEXT, "lm")
    if beat >= 1:
        c.box(100, 245, 710, 520, fill=CARD, outline=GREEN, radius=18)
        c.pill(124, 268, "Draft pull request", GREEN, filled=True, size=14)
        c.text(124, 322, "epochvane: slugify-truncate", 24, "bold")
        c.text(124, 360, "epochvane/slugify-truncate  into  main   ·   2 files", 15, "mono", MUTED)
        checks = ["Tests passing", "Agent review approved", "Plan and publish approved by a person"]
        for index, label in enumerate(checks):
            c.check(138, 412 + index * 34, GREEN, 10)
            c.text(158, 412 + index * 34, label, 16, "regular", TEXT, "lm")
    if beat >= 2:
        c.box(100, 545, 710, 650, fill=CARD, radius=14)
        logs = [
            "10:22  phase        Planning",
            "10:24  decision     plan-1 approved",
            "10:31  publication  branch pushed",
        ]
        for index, log in enumerate(logs):
            c.text(124, 562 + index * 26, log, 13, "mono", MUTED)


CATEGORIES = [
    ("Interfaces", "HTTP API + event stream", [("Paseo", True), ("CLI", True), ("HTTP API", True)]),
    (
        "Models",
        "ModelProvider resource",
        [("OpenAI-compatible", True), ("Anthropic", False), ("OpenAI", False)],
    ),
    ("Configuration", "ConfigurationProvider", [("YAML", True), ("Kubernetes CRDs", False)]),
    (
        "Sandboxes",
        "SandboxProvider",
        [("Local", True), ("Docker", True), ("K8s Agent Sandbox", False)],
    ),
    (
        "Agent runtimes",
        "RuntimeAdapter",
        [("OpenCode", True), ("Claude Code", False), ("Codex", False)],
    ),
    ("Git delivery", "scm publisher", [("Git", True), ("GitHub", True), ("GitLab", True)]),
]


def modular_scene(c: Canvas, beat: int) -> None:
    c.text(640, 40, "Every layer is swappable", 40, "bold", TEXT, "ma")
    c.text(
        640,
        100,
        "A small, durable core with ports. Bring your own interface, agents, models, "
        "sandbox and Git host.",
        18,
        "regular",
        MUTED,
        "ma",
    )
    c.box(470, 330, 810, 470, fill=CARD, outline=ACCENT, radius=20, width=3)
    c.text(640, 362, "Epochvane core", 24, "bold", TEXT, "ma")
    c.text(640, 404, "Temporal workflow  ·  policies", 15, "regular", MUTED, "ma")
    c.text(640, 430, "snapshots  ·  live events", 15, "regular", MUTED, "ma")
    for index, (name, port, options) in enumerate(CATEGORIES):
        if beat < 1 + index // 2:
            continue
        right = index % 2 == 1
        x0, y0 = (850 if right else 60), 150 + (index // 2) * 175
        c.line(x0 if right else x0 + 370, y0 + 72, 810 if right else 470, 400, LINE, 2)
        c.box(x0, y0, x0 + 370, y0 + 145, fill=PANEL, radius=16)
        c.text(x0 + 20, y0 + 18, name.upper(), 13, "bold", ACCENT)
        c.text(x0 + 350, y0 + 18, port, 12, "mono", MUTED, "ra")
        x, y = x0 + 20, y0 + 52
        for label, available in options:
            if x + c.width_of(label, 14, "medium") + 28 > x0 + 350:
                x, y = x0 + 20, y + 42
            colour = ACCENT if available else MUTED
            x = c.pill(x, y, label, colour, filled=available, size=14) + 10
    if beat >= 4:
        x = c.pill(500, 676, "available today", ACCENT, filled=True, size=13)
        c.pill(x + 20, 676, "planned", MUTED, filled=False, size=13)


SCENES = [
    Scene(None, "", [], title_visual, 4, [1000, 1200, 2000, 2800]),
    Scene(
        0,
        "Ask for a change",
        [
            "Describe what you want in plain language.",
            "Send it from Paseo, the CLI or the HTTP API. Epochvane takes it from there.",
        ],
        ask_visual,
        2,
    ),
    Scene(
        1,
        "Lock in the rules",
        [
            "Your config says which repo, models, tools and approvals apply.",
            "It is frozen into a snapshot, so later edits never change a running job.",
        ],
        rules_visual,
        2,
    ),
    Scene(
        2,
        "Prepare a safe workspace",
        [
            "A trusted worker clones the repo onto a fresh branch.",
            "Agents only ever run inside an isolated sandbox.",
            "Credentials and git push never enter the sandbox.",
        ],
        workspace_visual,
        3,
    ),
    Scene(
        3,
        "Plan the work",
        [
            "A planner agent reads the code and proposes small, checkable tasks.",
            "It is read-only, and its answer is validated by Epochvane.",
        ],
        plan_visual,
        2,
    ),
    Scene(
        4,
        "You approve the plan",
        [
            "The run pauses until a person decides. Minutes or days, nothing is lost.",
            "Paseo notifies you with the plan and Approve / Reject.",
            "Approved: the agents get to work.",
        ],
        approve_visual,
        3,
    ),
    Scene(
        5,
        "Build, test, review",
        [
            "The implementer edits the code.",
            "Your project's tests run in the sandbox.",
            "A reviewer agent checks the change against the goal.",
            "Failures feed back automatically, for a limited number of rounds.",
            "Your tests run again.",
            "Done only when tests pass and the reviewer approves.",
        ],
        loop_visual,
        6,
    ),
    Scene(
        6,
        "Ship it",
        [
            "A second approval before anything leaves your machine.",
            "A trusted publisher pushes the branch and opens a draft pull request.",
            "Every step was streamed live and is fully auditable.",
        ],
        ship_visual,
        3,
    ),
    Scene(None, "", [], modular_scene, 5, [1200, 1000, 1000, 1000, 4500]),
]


def render(scene: Scene, beat: int) -> Image.Image:
    c = Canvas()
    if scene.step is not None:
        stepper(c, scene.step)
        panel(c)
        column(c, scene, beat)
    scene.visual(c, beat)
    return c.finish()


def frames() -> tuple[list[Image.Image], list[int]]:
    images, durations = [], []
    previous = Image.new("RGB", (OUT_W, OUT_H), BG)
    for scene in SCENES:
        for beat in range(scene.beats):
            current = render(scene, beat)
            for step in range(1, FADE_FRAMES):
                images.append(Image.blend(previous, current, step / FADE_FRAMES))
                durations.append(FPS_MS)
            images.append(current)
            durations.append(scene.hold(beat))
            previous = current
    return images, durations


def main(output: Path, stills: Path | None = None) -> None:
    images, durations = frames()
    output.parent.mkdir(parents=True, exist_ok=True)
    quantized = [image.quantize(colors=64, method=Image.Quantize.MEDIANCUT) for image in images]
    quantized[0].save(
        output,
        save_all=True,
        append_images=quantized[1:],
        duration=durations,
        loop=0,
        optimize=True,
    )
    if stills:
        stills.mkdir(parents=True, exist_ok=True)
        holds = [
            image for image, duration in zip(images, durations, strict=True) if duration > FPS_MS
        ]
        for index, image in enumerate(holds):
            image.save(stills / f"{index:02d}.png")


if __name__ == "__main__":
    main(
        Path(sys.argv[1] if len(sys.argv) > 1 else "docs/assets/flow.gif"),
        Path(sys.argv[2]) if len(sys.argv) > 2 else None,
    )
