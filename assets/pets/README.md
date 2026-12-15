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

Licensing: `deepseek` is licensed under CC BY-NC-SA 4.0, not under the project's Apache License, because it
adapts community art under that license; see [deepseek/NOTICE.md](deepseek/NOTICE.md). The others follow
the repository's license.
