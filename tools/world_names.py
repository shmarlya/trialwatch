"""Write src/trialwatch/geo/world.json: every country the world map draws (the vendored svgMap), by its ISO 3166
code with the English name svgMap gives it, and the spellings registries use that differ from those names.
Run it again after upgrading svgMap (src/trialwatch/web/static/vendor/README.md):

    uv run python tools/world_names.py
"""

import json
import re
from pathlib import Path

ROOT = Path(__file__).parent.parent
SVGMAP = sorted((ROOT / "src/trialwatch/web/static/vendor").glob("svgmap-*/svgMap.min.js"))[-1]
OUT = ROOT / "src/trialwatch/geo/world.json"
# How CTIS spells countries whose map name differs (prod, 2026-11-28; EU/EEA names are in countries.json)
REGISTRY_SPELLINGS = {
    "Korea, Republic of": "KR",
    "Korea, Democratic People's Republic of": "KP",
    "Russian Federation": "RU",
    "Moldova, Republic of": "MD",
    "North Macedonia": "MK",
    "Iran, Islamic Republic of": "IR",
    "Tanzania, United Republic of": "TZ",
    "Faeroe Islands": "FO",
    "Côte d’Ivoire": "CI",
    "Holy See (Vatican City State)": "VA",
    "Taiwan, Province of China": "TW",
    "Viet Nam": "VN",
    "Venezuela, Bolivarian Republic of": "VE",
    "Bolivia, Plurinational State of": "BO",
    "Syrian Arab Republic": "SY",
    "Lao People's Democratic Republic": "LA",
    "Congo, The Democratic Republic of the": "CD",
    "Palestine, State of": "PS",
}


def main() -> None:
    script = SVGMAP.read_text()
    names = {}
    for code, name in re.findall(r'([A-Z]{2}):"([^"]{3,})"', script):
        # the same table holds each country's flag emoji: not a name
        if any(0x1F1E6 <= ord(character) <= 0x1F1FF for character in name):
            continue
        names.setdefault(code, name)
    data = {
        "about": f"Countries the world map draws ({SVGMAP.parent.name}), by ISO 3166 code, with the English name it "
        "gives them; and registry spellings that differ. Written by tools/world_names.py.",
        "names": dict(sorted(names.items())),
        "spellings": REGISTRY_SPELLINGS,
    }
    OUT.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n")
    print(f"{OUT.relative_to(ROOT)}: {len(names)} countries, {len(REGISTRY_SPELLINGS)} spellings")


if __name__ == "__main__":
    main()
