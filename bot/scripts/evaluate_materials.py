#!/usr/bin/env python3
"""Explicit opt-in paid LLM sample generation; inspect quality by a human afterwards."""

import argparse
import asyncio
import json
from pathlib import Path
from time import perf_counter

from english_bot.config import Settings
from english_bot.domain import UserError
from english_bot.services.llm import LLMClient


async def run(cases, output):
    if output.exists():
        raise ValueError("Choose a new output file")
    client = LLMClient(Settings())
    try:
        with output.open("x", encoding="utf-8") as f:
            for case in json.loads(cases.read_text()):
                start = perf_counter()
                try:
                    card = await client.prepare_card(case["expression"], case["level"])
                    result = {"card": card.model_dump(), "valid_structure": True}
                except UserError as e:
                    result = {"valid_structure": False, "error": str(e)}
                f.write(
                    json.dumps(
                        {**case, **result, "seconds": round(perf_counter() - start, 3)},
                        ensure_ascii=False,
                    )
                    + "\n"
                )
                f.flush()
    finally:
        await client.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--generate",
        action="store_true",
        required=True,
        help="Authorize up to 100 billable API requests",
    )
    parser.add_argument("--cases", type=Path, default=Path("fixtures/quality_cases.json"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    asyncio.run(run(args.cases, args.output))
