# Desktop pets

The pets Familiar shows while its window is minimized (see `src/familiar/server/pet.py`). Each folder
holds a `spritesheet.png` in the Codex pet layout (192×208 cells, eight columns; row 0 idle, 3 waving,
4 jumping, 5 failed, 6 waiting, 7 running = coding at a laptop, 8 review = thinking) and a `pet.json` with
its `name`, `family` (the models it stands for) and `states` (the rows it has). The idle acts add rows:
1 running-right and 2 running-left (walking), 11 stretch, 12 fidget (the pet's own little habit), 13 sleep,
14 poke (clicked), 15 dragged (carried); rows 9 and 10 stay empty. A pet whose `pet.json` does not list a
row shows idle instead.

The art was generated with Codex's image generation from reference drawings (the extra rows with Gemini's,
from the pet's own sheet), then cut out of its chroma-key background and laid out by script; nothing here
was drawn by hand. The references for Claude, Gemini, GPT
and Qwen are the AI character design sheets that 上善无形 (https://space.bilibili.com/4456176) posted on
Bilibili; DeepSeek's sources are listed in [deepseek/NOTICE.md](deepseek/NOTICE.md). A folder of the same name in `data/pets/`
(or in a folder chosen in Settings → Desktop pet) takes precedence over these.

Licensing: **none of the pet artwork in `assets/pets/` is covered by the project's Apache License 2.0.**
`deepseek` adapts community art licensed under CC BY-NC-SA 4.0 and is itself licensed under CC BY-NC-SA 4.0
(non-commercial); see [deepseek/NOTICE.md](deepseek/NOTICE.md). The other four (`claude`, `gemini`, `gpt`,
`qwen`) are unofficial fan adaptations drawn from 上善无形's character design sheets and are included for
non-commercial personal use only; rights to the underlying character designs remain with their creators
(and any model names/marks with their respective owners). Leave `assets/pets/` out for commercial use or
redistribution — Familiar runs without it.
