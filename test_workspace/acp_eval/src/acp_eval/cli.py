"""Command-line entry point for the offline ACP evaluation runner."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from acp_eval.batch_runner import run_batch
from acp_eval.resources import DEFAULT_MIN_FREE_DISK_BYTES


def _positive_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed) or parsed <= 0:
        raise argparse.ArgumentTypeError("must be finite and greater than zero")
    return parsed


def _positive_int(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be at least one")
    return parsed


def _non_negative_int(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be non-negative")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="acp-eval",
        description="Capture self-contained offline Box-Agent ACP evaluations.",
    )
    parser.add_argument("--repo-root", type=Path, required=True)
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--case-id", action="append", default=[])
    parser.add_argument("--timeout-seconds", type=_positive_float,
                        help="explicit attempt deadline; default covers runtime wait/recovery policy (at least 2700s)")
    parser.add_argument("--parallelism", type=_positive_int, default=1)
    parser.add_argument("--min-free-disk-mb", type=_non_negative_int,
                        default=DEFAULT_MIN_FREE_DISK_BYTES // 1024**2,
                        help="minimum free MiB before starting each ACP attempt (default: 2048)")
    parser.add_argument("--rate-limit-retries", type=int, choices=range(6), default=2,
                        help="retry a pre-tool provider 429 with new attempts (default: 2)")
    parser.add_argument("--rate-limit-backoff-seconds", type=_positive_float, default=120.0,
                        help="batch-wide exponential cooldown, capped at 600s (default: 120)")
    parser.add_argument(
        "--retry-terminal",
        action="store_true",
        help="create a new immutable attempt even when the latest is terminal",
    )
    parser.add_argument(
        "--effect-eval-url",
        default=os.environ.get("BOX_AGENT_EFFECT_EVAL_URL"),
        help="optional agents-eval service URL (or BOX_AGENT_EFFECT_EVAL_URL)",
    )
    parser.add_argument(
        "--effect-eval-timeout-seconds",
        type=_positive_float,
        default=float(os.environ.get("BOX_AGENT_EFFECT_EVAL_TIMEOUT_SECONDS", "180")),
    )
    parser.add_argument(
        "--model",
        help="bind every selected ACP session to this tested model",
    )
    parser.add_argument(
        "--model-max-tokens",
        type=_positive_int,
        help="optional maxTokens capability for the selected model",
    )
    parser.add_argument(
        "--model-binding-json",
        help="complete ACP llm_binding JSON for automatic or advanced routing",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        model_binding = None
        if args.model_binding_json is not None:
            if args.model is not None:
                raise ValueError("model_binding_json cannot be combined with model")
            model_binding = json.loads(args.model_binding_json)
            if not isinstance(model_binding, dict):
                raise ValueError("model_binding_json must be a JSON object")
        return run_batch(
            dataset=args.dataset,
            output_dir=args.run_dir,
            repo_root=args.repo_root,
            timeout_seconds=args.timeout_seconds,
            parallelism=args.parallelism,
            case_ids=args.case_id,
            retry_terminal=args.retry_terminal,
            effect_eval_url=args.effect_eval_url,
            effect_eval_timeout_seconds=args.effect_eval_timeout_seconds,
            model=args.model,
            model_max_tokens=args.model_max_tokens,
            model_binding=model_binding,
            rate_limit_retries=args.rate_limit_retries,
            rate_limit_backoff_seconds=args.rate_limit_backoff_seconds,
            min_free_disk_bytes=args.min_free_disk_mb * 1024**2,
        )
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(f"acp-eval: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
