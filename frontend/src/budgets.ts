// Per-step budgets grow with the context window: the same rule as src/familiar/models/window.py, so the
// model settings can show what a number will actually be. tests/test_window_budgets.py keeps the two in step.

export const REFERENCE_CONTEXT = 100_000;
export const MAX_SCALE = 4.0;
export const ROUND = 256;

/** How much larger than the registry's numbers a window of `context` tokens allows: 1 up to 100K. */
export function windowScale(context: number): number {
  return Math.min(MAX_SCALE, Math.max(1.0, context / REFERENCE_CONTEXT));
}

/** Python's round(): halves go to the even neighbour (Math.round would send 8.5 to 9, Python to 8). */
function roundHalfEven(x: number): number {
  const floor = Math.floor(x);
  const rest = x - floor;
  if (rest > 0.5) return floor + 1;
  if (rest < 0.5) return floor;
  return floor % 2 === 0 ? floor : floor + 1;
}

/** `value` grown in proportion to the window; 0 (no bound) stays 0. */
export function scaledBudget(value: number, context: number): number {
  const factor = windowScale(context);
  if (!(value > 0) || factor === 1.0) return value;
  return Math.max(value, roundHalfEven((value * factor) / ROUND) * ROUND);
}
