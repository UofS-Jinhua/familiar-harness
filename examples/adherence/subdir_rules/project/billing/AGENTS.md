# billing/

Money in this package is always an integer number of cents. Never use float for money here (use integer
arithmetic or decimal.Decimal), and give every public function full type hints.
