import importlib

TABLE: dict[str, float] = {}
for index in range(1, 25):
    module = importlib.import_module(f"rates.r{index:02d}")
    TABLE[module.CODE] = module.PER_USD
