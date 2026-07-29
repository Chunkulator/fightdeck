"""
Generates 9 standalone combat-robot renders via gpt-image-1.5 (OpenAI Images API) - square
1024x1024, transparent background, front-top-left isometric view - for use as fresh demo/
placeholder robot art (see backend/app/services/demo.py).

Run from the backend venv (it already has python-dotenv installed, and .env holds the API key):
    cd backend && source venv/bin/activate && python ../tools/generate_robots.py

Output lands in tools/generated_robots/<slug>.png.
"""
import base64
from pathlib import Path

from dotenv import load_dotenv
from openai import OpenAI

BACKEND_DIR = Path(__file__).resolve().parent.parent / "backend"
load_dotenv(BACKEND_DIR / ".env")

OUT_DIR = Path(__file__).resolve().parent / "generated_robots"

STYLE_SUFFIX = (
    ", isometric 3D render, front-top-left isometric view, video game asset style, "
    "dramatic studio lighting, high detail, matte plastic and brushed metal materials, "
    "centered composition, no ground shadow, no floor, transparent background"
)

ROBOTS = [
    ("ravager", "A crimson red combat robot with a wedge-shaped chassis and a exposed spinning drum weapon on the front, black wheels"),
    ("juggernaut", "A heavy industrial orange and black combat robot with thick armor plating and a low front plow blade, black wheels"),
    ("wraith", "A sleek matte black and purple combat robot with a thin vertical spinning saw blade weapon, low profile, black wheels"),
    ("talon", "A silver and blue combat robot with a hydraulic pincer claw weapon raised at the front, angular chassis, black wheels"),
    ("meltdown", "An orange and yellow combat robot with a molten lava paint scheme and a hot glowing front plate weapon, black wheels"),
    ("vortex", "A teal and white combat robot shaped like a full-body horizontal spinning disc, smooth rounded shell, black wheels"),
    ("bonecrusher", "A bone-white and gray combat robot with a large overhead pneumatic hammer weapon raised up, heavy build, black wheels"),
    ("static", "An electric blue and white combat robot with exposed tesla-coil style spark weapon on top, sleek chassis, black wheels"),
    ("marauder", "A dark green and tan camouflage combat robot with a front wedge and a small side-mounted flipper arm, black wheels"),
]


def main():
    client = OpenAI()
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    for slug, description in ROBOTS:
        prompt = description + STYLE_SUFFIX
        print(f"Generating {slug}...")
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

    print(f"\nDone - {len(ROBOTS)} images in {OUT_DIR}")


if __name__ == "__main__":
    main()
