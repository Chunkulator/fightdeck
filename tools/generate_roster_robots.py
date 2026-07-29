"""
Generates the 20 robot renders (from tools/robot_roster.json's description field) via
gpt-image-1.5 - square 1024x1024, transparent background, front-top-left isometric view -
matching the style used for the earlier 9-robot test batch (see generate_robots.py).

Run from the backend venv:
    cd backend && source venv/bin/activate && python ../tools/generate_roster_robots.py

Output lands in tools/generated_robots/<robot-slug>.png.
"""
import base64
import json
import re
from pathlib import Path

from dotenv import load_dotenv
from openai import OpenAI

BACKEND_DIR = Path(__file__).resolve().parent.parent / "backend"
load_dotenv(BACKEND_DIR / ".env")

TOOLS_DIR = Path(__file__).resolve().parent
ROSTER_PATH = TOOLS_DIR / "robot_roster.json"
OUT_DIR = TOOLS_DIR / "generated_robots"

STYLE_SUFFIX = (
    ", isometric 3D render, front-top-left isometric view, video game asset style, "
    "dramatic studio lighting, high detail, matte plastic and brushed metal materials, "
    "centered composition, no ground shadow, no floor, transparent background"
)


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def main():
    roster = json.loads(ROSTER_PATH.read_text())["robots"]
    client = OpenAI()
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    for robot in roster:
        slug = slugify(robot["robot_name"])
        prompt = robot["description"] + STYLE_SUFFIX
        print(f"Generating {robot['robot_name']}...")
        result = client.images.generate(
            model="gpt-image-1.5",
            prompt=prompt,
            size="1024x1024",
            background="transparent",
            n=1,
        )
        image_bytes = base64.b64decode(result.data[0].b64_json)
        out_path = OUT_DIR / f"{slug}.png"
        out_path.write_bytes(image_bytes)
        print(f"  saved {out_path}")

    print(f"\nDone - {len(roster)} robots in {OUT_DIR}")


if __name__ == "__main__":
    main()
