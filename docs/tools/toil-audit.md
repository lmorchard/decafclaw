# Toil Audit

`uv run decafclaw toil audit` scans conversation archives for recurring manual command patterns and proposes candidates for promotion into reusable skills or `toolsmith` scripts.

## How it works

`decafclaw toil audit` parses conversation archives for recurring manual command sequences, scores them, and reports the strongest candidates for promotion into reusable skills or toolsmith scripts.

## Configuration

No bespoke config; see the [Configuration Reference](../setup/config.md).

## See also

- [Toolsmith](../skills/toolsmith.md)
- [Work Item Adapters](../behavior/work-items.md)
- Tests: [`tests/test_toil.py`](../../tests/test_toil.py)
