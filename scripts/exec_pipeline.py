#!/usr/bin/env python3
"""将策略筛选、去重和仓位控制整合为一条离线交易决策管线。

本脚本不会直接发起任何真实交易，只负责基于当前市场与账户状态
生成一份交易计划文件 ``trades_plan.json``，供后续人工或其他
Agent 在完成 web_search 验证后再调用 ``trade.py`` 执行。

整体流程：

1. 读取上一步生成的 ``deduped_candidates.json``；
2. 严格按本轮方向补充待交易 token_id 与估算成交价；
3. 再次调用 ``deduplicate.deduplicate_by_positions`` 做计划层重校验；
4. 对剩余候选按 score 由高到低排序，截取至多 N 条（默认 5 条）；
5. 针对每个候选，调用 ``risk_sizing.compute_sizing`` 计算单笔最大
   资金与份数；
6. 写入 ``trades_plan.json``，供后续 web_search 与 ``trade.py`` 使用。

用法示例（在 Skill 根目录下）：

.. code-block:: bash

    # 基于 deduped_candidates.json 生成默认交易计划
    python3 scripts/exec_pipeline.py --direction yes --input deduped_candidates.json

    # 调整最大交易笔数与风险系数
    python3 scripts/exec_pipeline.py --direction no --max-trades 3 --risk-fraction 0.03

生成的 trades_plan.json 结构示例：

.. code-block:: json

    {
      "generated_at": "2026-03-03T12:00:00+00:00",
      "funder": "0x...",
      "risk_fraction": 0.05,
      "max_trades": 5,
      "currency": "USDC",
      "trades": [
        {
          "market_title": "...",
          "token_id": "0x...",
          "side": "BUY",
          "yes_prob": 0.97,
          "price": 0.97,
          "shares": 10,
          "notional": 9.7,
          "endDate": "2024-02-01T12:00:00.000Z",
          "score": 0.0123
        }
      ]
    }

**重要约束：**

- 每笔交易的资金上限由 ``risk_fraction`` 和当前余额共同决定；
- 每次运行最多生成 ``max_trades`` 条交易（默认 5 条）；
- 该脚本不会调用 ``web_search``，也不会执行真实交易；
  web_search 校验与交易执行应在 Skill 文档中明确由上层流程完成。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Tuple
from dotenv import load_dotenv

# 加载技能根目录 .env 作为 fallback；外部已加载的环境变量优先。
dotenv_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
load_dotenv(dotenv_path=dotenv_path, override=False)

from deduplicate import deduplicate_by_positions  # type: ignore[import]
from risk_sizing import compute_sizing  # type: ignore[import]


DEFAULT_MAX_TRADES = 5
DEFAULT_RISK_FRACTION = 0.05


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "整合策略筛选、去重与仓位控制，生成离线交易计划 trades_plan.json，\n"
            "不直接发起真实交易。"
        )
    )
    parser.add_argument(
        "--input",
        type=str,
        default="deduped_candidates.json",
        help="去重后的候选文件路径（默认 deduped_candidates.json）。",
    )
    parser.add_argument(
        "--max-trades",
        type=int,
        default=DEFAULT_MAX_TRADES,
        help="单次运行最多生成的交易笔数（默认 5）。",
    )
    parser.add_argument(
        "--risk-fraction",
        type=float,
        default=DEFAULT_RISK_FRACTION,
        help="单笔资金上限占总余额比例（默认 0.05，即 5%%）。",
    )
    parser.add_argument(
        "--direction",
        type=str,
        required=True,
        choices=("yes", "no"),
        help=(
            "本轮交易方向：yes 表示只交易高 Yes 胜率（95%%~99%%）侧；"
            "no 表示只交易高 No 胜率（95%%~99%%）侧。"
        ),
    )
    parser.add_argument(
        "--min-score",
        type=float,
        default=0.0,
        help="可选：过滤掉 score 低于该阈值的候选（默认不过滤）。",
    )
    parser.add_argument(
        "--output",
        type=str,
        default="trades_plan.json",
        help="交易计划输出文件路径（默认 trades_plan.json）。",
    )
    return parser.parse_args()


def _load_candidates_from_path(path: str) -> List[Dict[str, Any]]:
    """Load candidates from a JSON file.

    Accepts a bare list, ``{"items": [...]}``, or ``{"filtered": [...]}``.
    """

    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)

    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for key in ("filtered", "items"):
            value = data.get(key)
            if isinstance(value, list):
                return [x for x in value if isinstance(x, dict)]

    raise ValueError(f"候选文件格式异常: {path}")


def _prepare_and_recheck_candidates(
    funder: str,
    candidates: List[Dict[str, Any]],
    max_trades: int,
    min_score: float,
    direction: str,
) -> Tuple[str, List[Dict[str, Any]]]:
    """Prepare deduped candidates and recheck current holdings.

    - direction 支持：yes/no
    - 本脚本不负责随机选向；direction 由上层 Agent 在流程开始时确定。
    - 为确保 token_id 不买错：
      - YES 方向只使用 token_yes
      - NO 方向只使用 token_no（不允许 fallback 到 token_yes）
    """

    direction_norm = (direction or "").strip().lower()
    if direction_norm not in ("yes", "no"):
        raise ValueError(f"未知 direction: {direction!r}，仅支持 yes/no")

    chosen_direction = direction_norm

    enriched: List[Dict[str, Any]] = []
    for item in candidates:
        item_direction = str(item.get("direction") or "").strip().lower()
        if item_direction and item_direction != chosen_direction:
            continue

        token_no = item.get("token_no")
        token_yes = item.get("token_yes")
        best_ask_yes = item.get("best_ask")
        best_bid_yes = item.get("best_bid")

        if chosen_direction == "yes":
            token_id = token_yes
            # 买 Yes 侧用 Yes 的卖价
            trade_price = best_ask_yes
        else:
            token_id = token_no
            # 买 No 侧用 No 的卖价 = 1 - Yes 的买价
            trade_price = 1.0 - float(best_bid_yes) if best_bid_yes is not None else None

        if not token_id or trade_price is None:
            # 缺少对应方向 token 或有效价格的条目无法交易，直接丢弃
            continue

        new_item = dict(item)
        new_item["direction"] = chosen_direction.upper()
        new_item["token_id"] = token_id
        new_item["trade_price"] = trade_price
        enriched.append(new_item)

    # Step 2 已经去重；这里再跑一遍，用来捕获持仓/ledger 在两步之间的变化。
    dedup_result = deduplicate_by_positions(funder, enriched)
    filtered = dedup_result.get("filtered", [])

    # 4) 按 score 再次排序并截断
    def _score_key(x: Dict[str, Any]) -> float:
        try:
            return float(x.get("score", 0.0))
        except Exception:  # pragma: no cover - 防御性
            return 0.0

    filtered.sort(key=_score_key, reverse=True)

    if min_score > 0:
        filtered = [x for x in filtered if _score_key(x) >= min_score]

    if max_trades > 0 and len(filtered) > max_trades * 2:
        filtered = filtered[: max_trades * 2]

    return chosen_direction, filtered


def build_trades_plan(
    *,
    funder: str,
    input_path: str,
    risk_fraction: float,
    max_trades: int,
    min_score: float,
    direction: str,
    output_path: str,
) -> Dict[str, Any]:
    """生成交易计划并写入 JSON 文件，返回计划内容。"""

    source_candidates = _load_candidates_from_path(input_path)
    chosen_direction, candidates = _prepare_and_recheck_candidates(
        funder=funder,
        candidates=source_candidates,
        max_trades=max_trades,
        min_score=min_score,
        direction=direction,
    )

    trades: List[Dict[str, Any]] = []

    for item in candidates:
        if len(trades) >= max_trades:
            break

        price = item.get("trade_price")
        try:
            price_f = float(price)
        except (TypeError, ValueError):
            # 缺少有效报价时跳过该市场
            continue
        if price_f <= 0 or price_f >= 1:
            continue

        sizing = compute_sizing(price=price_f, risk_fraction=risk_fraction)
        max_shares = int(sizing.get("max_shares", 0))
        if max_shares <= 0:
            # 在风险限制下不足 1 份，跳过该候选
            continue

        token_id = item.get("token_id")
        if not token_id:
            continue

        notional = price_f * max_shares

        trade_entry: Dict[str, Any] = {
            "market_title": item.get("title"),
            "token_id": token_id,
            "condition_id": item.get("condition_id"),
            "token_yes": item.get("token_yes"),
            "token_no": item.get("token_no"),
            "direction": item.get("direction"),
            # trade.py 中示例为 "看好 Yes 时 Sell No"，但底层侧别由 trade.py 决定，
            # 这里统一使用 BUY 以与脚本内部默认保持一致。
            "side": "BUY",
            "yes_prob": item.get("yes_prob"),
            "price": price_f,
            "shares": max_shares,
            "notional": notional,
            "endDate": item.get("endDate"),
            "score": item.get("score"),
        }
        trades.append(trade_entry)

    plan: Dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "funder": funder,
        "risk_fraction": float(risk_fraction),
        "max_trades": int(max_trades),
        "direction": chosen_direction,
        "currency": "USDC",
        "min_score": float(min_score),
        "source_candidates": input_path,
        "dedup_rechecked_at": datetime.now(timezone.utc).isoformat(),
        "trades": trades,
    }

    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(plan, f, ensure_ascii=False, indent=2)
        f.write("\n")

    return plan


def _main() -> int:
    args = _parse_args()

    funder = os.getenv("FUNDER_ADDRESS")
    if not funder:
        print(
            "错误：未在环境变量 FUNDER_ADDRESS 中找到资金地址，无法构建交易计划。",
            file=sys.stderr,
        )
        return 1

    if args.max_trades <= 0:
        print("警告：max-trades <= 0，默认使用 5。", file=sys.stderr)
        args.max_trades = DEFAULT_MAX_TRADES

    if args.risk_fraction <= 0 or args.risk_fraction > 1:
        print(
            "错误：risk-fraction 必须在 (0, 1] 区间内，例如 0.05 表示 5%%。",
            file=sys.stderr,
        )
        return 1

    try:
        plan = build_trades_plan(
            funder=funder,
            input_path=args.input,
            risk_fraction=args.risk_fraction,
            max_trades=args.max_trades,
            min_score=args.min_score,
            direction=args.direction,
            output_path=args.output,
        )
    except Exception as exc:
        print(f"exec_pipeline 失败: {exc}", file=sys.stderr)
        return 1

    # 保存交易历史到history目录
    script_dir = os.path.dirname(os.path.abspath(__file__))
    skill_root = os.path.dirname(script_dir)
    history_root = os.path.join(skill_root, "history")
    os.makedirs(history_root, exist_ok=True)
    
    # 生成UTC时间戳文件夹名
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    history_dir = os.path.join(history_root, timestamp)
    os.makedirs(history_dir, exist_ok=True)
    
    # 复制三个历史文件到时间戳目录
    for filename in ["candidates.json", "deduped_candidates.json", "trades_plan.json"]:
        src_path = os.path.join(skill_root, filename)
        if os.path.exists(src_path):
            shutil.copy(src_path, os.path.join(history_dir, filename))

    # 将计划回显到 stdout，便于上游日志记录
    print(json.dumps(plan, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":  # CLI 入口
    raise SystemExit(_main())
