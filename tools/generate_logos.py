"""
Generates the 20 team icon/logos (from tools/robot_roster.json's logo_description field) via
gpt-image-1.5 - square 1024x1024, transparent background, flat esports-badge style (distinct
from the robots' isometric 3D render style - a team logo should read as a clean flat mark, not
a 3D object).

Run from the backend venv:
    cd backend && source venv/bin/activate && python ../tools/generate_logos.py

Output lands in tools/generated_logos/<team-slug>.png.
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
OUT_DIR = TOOLS_DIR / "generated_logos"

STYLE_SUFFIX = (
    ", flat vector esports team badge logo, bold clean silhouette, high contrast, "
    "simple limited color palette, centered composition, no text, no lettering, "
    "no gradients, no photographic detail, transparent background"
)


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def main():
    roster = json.loads(ROSTER_PATH.read_text())["robots"]
    client = OpenAI()
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    for robot in roster:
        slug = slugify(robot["team_name"])
        prompt = robot["logo_description"] + STYLE_SUFFIX
        print(f"Generating logo for {robot['team_name']}...")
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

    print(f"\nDone - {len(roster)} logos in {OUT_DIR}")


if __name__ == "__main__":
    main()
