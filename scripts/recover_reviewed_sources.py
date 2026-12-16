"""Preview or apply an operator-reviewed P3 recovery on an existing task."""

from __future__ import annotations

import argparse
import getpass
import json
import os
from pathlib import Path
import sys
import uuid
import warnings

from production_task_queue import (
    FreeEntitlementUnavailable,
    PostgresTaskQueue,
    TaskNotRetryable,
    _valid_digest,
    _valid_recovery_task_id,
    _validate_source_review,
)


_DSN_ENV = "RESEARCHDESK_RECOVERY_DATABASE_URL"


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        # Unknown parameters may contain a connection string pasted by mistake.
        self.exit(2, "参数无效。请使用 --help 查看运行方式。\n")


def _unique_keys(pairs):
    item = dict(pairs)
    if len(pairs) != len(item):
        raise ValueError("审阅文件含有重复字段")
    return item


def _load_review(path):
    with path.open("rb") as stream:
        encoded = stream.read(16385)
    if len(encoded) > 16384:
        raise ValueError("审阅文件过长")
    review = json.loads(encoded, object_pairs_hook=_unique_keys)
    _validate_source_review(review)
    return review


def _connect(dsn):
    import psycopg

    return psycopg.connect(dsn, connect_timeout=8, application_name="researchdesk-reviewed-source-recovery")


def _read_dsn(*, from_stdin=False, from_prompt=False):
    environment_value = os.environ.pop(_DSN_ENV, "")
    if from_stdin:
        if environment_value or sys.stdin.isatty():
            raise ValueError("仅从一个来源提供连接串，标准输入须通过私密管道")
        dsn = sys.stdin.readline(8193).strip()
    elif from_prompt:
        if environment_value:
            raise ValueError("隐藏提示输入不能与专用环境变量同时提供")
        if not sys.stdin.isatty():
            raise ValueError("隐藏提示输入需要交互式终端")
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", getpass.GetPassWarning)
            dsn = getpass.getpass("Neon DSN: ")
        if any(issubclass(item.category, getpass.GetPassWarning) for item in caught):
            raise ValueError("隐藏提示无法保证无回显，已拒绝输入")
    else:
        dsn = environment_value
    if not dsn or len(dsn) > 8192 or any(char.isspace() for char in dsn):
        raise ValueError("缺少有效的 PostgreSQL 连接串")
    return dsn


def main(argv=None):
    parser = _ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--review", type=Path)
    mode.add_argument("--inspect-task")
    dsn_source = parser.add_mutually_exclusive_group()
    dsn_source.add_argument("--dsn-stdin", action="store_true")
    dsn_source.add_argument("--dsn-prompt", action="store_true",
                            help="Read the Neon DSN with terminal echo disabled.")
    parser.add_argument("--owner-unlimited-fast-user-id", type=uuid.UUID,
                        help="Only supply an operator-verified unlimited fast account ID.")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--expect-preview-sha256")
    args = parser.parse_args(argv)
    if args.inspect_task is not None and (
        not _valid_recovery_task_id(args.inspect_task) or args.apply
        or args.expect_preview_sha256 is not None or args.owner_unlimited_fast_user_id is not None
    ):
        parser.error("Inspection requires only the task ID and connection options.")
    if (args.apply and not _valid_digest(args.expect_preview_sha256)
            or not args.apply and args.expect_preview_sha256 is not None):
        parser.error("A preview digest is required only with --apply.")
    if args.review is not None:
        try:
            review = _load_review(args.review)
        except (ValueError, OSError):
            print("无法读取审阅文件或文件格式无效。", file=sys.stderr)
            return 2
    try:
        dsn = _read_dsn(from_stdin=args.dsn_stdin, from_prompt=args.dsn_prompt)
    except (ValueError, OSError):
        print("无法从指定的私密输入读取数据库连接串。", file=sys.stderr)
        return 2
    try:
        connection = _connect(dsn)
    except Exception as exc:
        print(f"数据库连接失败（{type(exc).__name__}）。", file=sys.stderr)
        return 1
    finally:
        del dsn
    owner_ids = [args.owner_unlimited_fast_user_id] if args.owner_unlimited_fast_user_id else []
    try:
        queue = PostgresTaskQueue(connection, owner_unlimited_fast_user_ids=owner_ids)
        if args.inspect_task is not None:
            result = queue.inspect_source_checkpoint(args.inspect_task)
        else:
            result = queue.reviewed_source_recovery(
                review, apply=args.apply, expected_preview_sha256=args.expect_preview_sha256,
            )
    except (FreeEntitlementUnavailable, TaskNotRetryable) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"来源补检操作失败（{type(exc).__name__}）。", file=sys.stderr)
        return 1
    finally:
        try:
            connection.close()
        except Exception:
            pass
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
