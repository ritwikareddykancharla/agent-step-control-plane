"""Generates doc/architecture.excalidraw. Run from the repository root:

    python doc/make_architecture.py

The file it writes opens and edits normally at excalidraw.com. doc/architecture.svg is the
rendered copy shown in the README.
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from excal import BG_BLUE, BG_GRAY, BG_RED, BG_YELLOW, RED, STROKE_BLUE, STROKE_YELLOW, Diagram  # noqa: E402

d = Diagram()
d.title("Agent step control plane",
        "Black arrows: path of one step.   Red dashed arrows: a runner stops (pause, crash, kill -9) and a new one "
        "rebuilds from the log.")

# agent backends
d.group(40, 300, 270, 390, "Agent backends")
d.box("agentA", 60, 340, 230, 80, "Agent backend A\nmessage + tool-use blocks", size=15)
d.box("agentB", 60, 450, 230, 80, "Agent backend B\nJSON lines, shell strings", size=15)
d.box("llm", 60, 590, 230, 80, "LLMClient (both backends)\nScripted or Bedrock", size=15, dashed=True)
d.arrow([(175, 590), (175, 530)], start="llm", end="agentB", label="model calls", label_at=(187, 550))

# adapters and runner
d.box("adapters", 400, 380, 190, 130, "Adapters\nnext_step,\nsubmit_outcome,\nrestore", bg=BG_GRAY, size=15)
d.arrow([(290, 380), (345, 380), (345, 420), (400, 420)], start="agentA", end="adapters")
d.arrow([(290, 490), (345, 490), (345, 470), (400, 470)], start="agentB", end="adapters")
d.box("runner", 700, 360, 240, 170,
      "Session runner\n1 log proposal\n2 gate decision\n3 log exec_started\n4 run tool, log result", bg=BG_BLUE,
      stroke=STROKE_BLUE, size=15)
d.arrow([(590, 445), (700, 445)], start="adapters", end="runner", both=True, label="steps", label_at=(626, 420))
d.text(612, 454, "outcomes", size=14, color="#495057")

# gate, tools, effects
d.box("gate", 1020, 300, 210, 80, "Gate\nbreakpoints, review-all,\npolicy rules", size=15)
d.box("tools", 1020, 430, 210, 100, "Tool executor\nworkspace commands,\napply diff, publish", size=15)
d.arrow([(940, 400), (980, 400), (980, 340), (1020, 340)], start="runner", end="gate", both=True)
d.arrow([(940, 480), (1020, 480)], start="runner", end="tools", both=True)
d.box("ws", 1320, 380, 230, 80, "Workspace directory\ninitial repo + logged deltas", bg=BG_YELLOW,
      stroke=STROKE_YELLOW, size=15)
d.box("ledger", 1320, 500, 230, 80, "External ledger\npublish, idempotency key", bg=BG_YELLOW,
      stroke=STROKE_YELLOW, size=15)
d.arrow([(1230, 460), (1275, 460), (1275, 420), (1320, 420)], start="tools", end="ws")
d.arrow([(1230, 500), (1275, 500), (1275, 540), (1320, 540)], start="tools", end="ledger")

# log, API, reviewer
d.box("log", 700, 640, 240, 100, "Event log\nSQLite, append-only,\nhash-chained per session", bg=BG_YELLOW,
      stroke=STROKE_YELLOW, size=15)
d.arrow([(820, 530), (820, 640)], start="runner", end="log", label="append", label_at=(760, 600))
d.box("api", 1020, 640, 210, 100, "REST + SSE API\nsession manager:\npause, decide,\nresume, repair", bg=BG_GRAY,
      size=14)
d.arrow([(940, 690), (1020, 690)], start="log", end="api", both=True)
d.arrow([(1060, 640), (1060, 585), (880, 585), (880, 530)], start="api", end="runner", label="start runner",
        label_at=(900, 592))
d.box("reviewer", 1320, 650, 230, 80, "Reviewer\nperson in the UI,\nor a program", size=15, dashed=True)
d.arrow([(1230, 690), (1320, 690)], start="api", end="reviewer", both=True, label="HTTP", label_at=(1258, 652))

# failure and recovery
d.box("fail", 700, 150, 240, 90, "Runner stops\npause, waiting for a decision,\ncrash or kill -9", bg=BG_RED,
      stroke=RED, size=15)
d.box("replay", 400, 640, 190, 100, "Replay\nverify hash chain,\nfold log to state,\nno tool runs", bg=BG_RED,
      stroke=RED, size=15)
d.arrow([(820, 360), (820, 240)], start="runner", end="fail", color=RED, dashed=True)
d.arrow([(700, 195), (20, 195), (20, 720), (400, 720)], start="fail", end="replay", color=RED, dashed=True,
        label="a new runner starts from the log", label_at=(250, 168))
d.arrow([(700, 670), (590, 670)], start="log", end="replay", color=RED, dashed=True, label="load", label_at=(628, 644))
d.arrow([(495, 640), (495, 510)], start="replay", end="adapters", color=RED, dashed=True,
        label="restore agent\nhistory", label_at=(508, 556))
d.arrow([(495, 740), (495, 800), (1590, 800), (1590, 420), (1550, 420)], start="replay", end="ws", color=RED,
        dashed=True, label="rebuild files from logged deltas; an unlogged change of a crashed step is discarded",
        label_at=(640, 808))

d.save(str(pathlib.Path(__file__).resolve().parent / "architecture.excalidraw"))
