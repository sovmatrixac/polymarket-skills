# 该脚本用于通过 Polymarket CLOB 客户端发起一笔交易（如下单示例）。
# 使用示例：
#   python trade.py --shares 100 --price 12.34 --token-id 0xabc123
#
# 参数说明：
#   --shares   整数，必填，表示下单份数（shares）。
#   --price    浮点数，必填，表示每份价格。
#   --token-id 字符串，必填，要交易的 token_id。
#   --condition-id 字符串，推荐传入，用于下单前拦截同市场重复建仓。
#
# 运行前置条件：
#   - 已安装依赖库：python-dotenv、py_clob_client、py_builder_signing_sdk 等。
#   - 当前目录下配置 .env 文件或环境变量：
#       PRIVATE_KEY: 用于签名的 EOA 私钥
#       FUNDER_ADDRESS: 对应的 Polymarket 代理钱包地址
#       POLY_BUILDER_API_KEY / POLY_BUILDER_SECRET / POLY_BUILDER_PASSPHRASE: Builder API 凭证
#   - 请确认链路和 API Key 已正确配置；脚本实际运行会发起真实交易请求，请谨慎使用。

import argparse
import os
import sys
from typing import Any, Callable, Dict, List

from dotenv import load_dotenv

from deduplicate import normalize_condition_id, normalize_token_id  # type: ignore[import]
from positions import get_all_positions  # type: ignore[import]
from trade_ledger import append_ledger_record, collect_reserved_ids  # type: ignore[import]

# 加载技能根目录 .env 作为 fallback；外部已加载的环境变量优先。
dotenv_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
load_dotenv(dotenv_path=dotenv_path, override=False)


def parse_args() -> argparse.Namespace:
    """解析命令行参数并进行基础校验。"""
    parser = argparse.ArgumentParser(
        description="使用命令行参数指定 shares、price 和 token_id 发起 Polymarket 交易示例脚本。",
    )
    parser.add_argument(
        "--shares",
        type=int,
        required=True,
        help="交易份数（整数，必填，必须大于 0）",
    )
    parser.add_argument(
        "--price",
        type=float,
        required=True,
        help="每份价格（浮点数，必填，必须大于 0）",
    )
    parser.add_argument(
        "--token-id",
        dest="token_id",
        type=str,
        required=True,
        help="要交易的 token_id（字符串，必填，不能为空）",
    )
    parser.add_argument(
        "--condition-id",
        dest="condition_id",
        type=str,
        default="",
        help="该 token 所属 condition_id，用于下单前重复持仓校验。",
    )
    parser.add_argument(
        "--side",
        type=str,
        default="BUY",
        choices=["BUY", "SELL"],
        help="交易方向：BUY（买入）或 SELL（卖出），默认BUY",
    )

    args = parser.parse_args()

    if args.shares <= 0:
        print("错误：shares 必须为大于 0 的整数。")
        sys.exit(1)

    if args.price <= 0:
        print("错误：price 必须为大于 0 的浮点数。")
        sys.exit(1)

    if not args.token_id or not args.token_id.strip():
        print("错误：token_id 不能为空。")
        sys.exit(1)

    return args


def preflight_duplicate_check(
    *,
    funder_address: str,
    token_id: str,
    condition_id: str = "",
    ledger_path: str | None = None,
    positions_loader: Callable[[str], List[Dict[str, Any]]] = get_all_positions,
) -> List[str]:
    """Return duplicate reasons that should block a BUY order."""

    token_norm = normalize_token_id(token_id)
    condition_norm = normalize_condition_id(condition_id)
    reasons: List[str] = []

    positions = positions_loader(funder_address)
    for pos in positions:
        if not isinstance(pos, dict):
            continue
        held_token = normalize_token_id(pos.get("asset"))
        held_condition = normalize_condition_id(
            pos.get("condition_id") or pos.get("conditionId")
        )
        if token_norm and token_norm == held_token:
            reasons.append("already_held_token")
        if condition_norm and condition_norm == held_condition:
            reasons.append("already_held_condition")

    ledger_tokens, ledger_conditions = collect_reserved_ids(ledger_path)
    if token_norm and token_norm in ledger_tokens:
        reasons.append("already_submitted_token")
    if condition_norm and condition_norm in ledger_conditions:
        reasons.append("already_submitted_condition")

    return sorted(set(reasons))


def _order_submission_succeeded(order_response: Any) -> bool:
    """Return whether the CLOB response should reserve the trade locally."""

    if isinstance(order_response, dict):
        if order_response.get("success") is False:
            return False
        status = str(order_response.get("status") or "").lower()
        if status in {"rejected", "failed", "error"}:
            return False
    return True


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def main() -> int:
    args = parse_args()

    # --- 1. 配置 ---
    host = "https://clob.polymarket.com"
    chain_id = 137  # Polygon Mainnet
    private_key = os.getenv("PRIVATE_KEY")  # **你的 EOA 私钥** (用于签名，非 Builder Key)
    funder_address = os.getenv("FUNDER_ADDRESS")  # **你的 Polymarket 代理钱包地址**

    # 出于安全考虑，不在日志中打印私钥或资金地址，仅确认已加载。
    print("已加载交易凭证（PRIVATE_KEY, FUNDER_ADDRESS）。")

    if not private_key or not funder_address:
        raise ValueError("请在 .env 文件中配置 PRIVATE_KEY 和 FUNDER_ADDRESS")

    if args.side == "BUY":
        reasons = preflight_duplicate_check(
            funder_address=funder_address,
            token_id=args.token_id,
            condition_id=args.condition_id,
        )
        if reasons:
            print(
                "拒绝下单：检测到重复持仓或已提交交易，原因: "
                + ", ".join(reasons),
                file=sys.stderr,
            )
            return 1

    import httpx
    from py_clob_client_v2 import ClobClient, OrderArgs
    from py_clob_client_v2.http_helpers import helpers as clob_http_helpers
    from py_clob_client_v2.order_builder.constants import BUY, SELL

    timeout = float(os.getenv("POLY_CLOB_HTTP_TIMEOUT", "30"))
    clob_http_helpers._http_client = httpx.Client(
        http2=_env_flag("POLY_CLOB_HTTP2", default=False),
        timeout=timeout,
    )

    # --- 2. 用户 L1 -> L2 凭证派生 ---
    temp_client = ClobClient(
        host,
        key=private_key,
        chain_id=chain_id,
        retry_on_error=True,
    )
    user_api_creds = temp_client.create_or_derive_api_key()

    # --- 3. 初始化最终交易客户端 ---
    client = ClobClient(
        host,
        key=private_key,
        chain_id=chain_id,
        creds=user_api_creds,
        signature_type=1,  # **关键：邮箱登录用户使用 signature_type = 1**
        funder=funder_address,  # **关键：你的 Polymarket 代理钱包地址**
        retry_on_error=True,
    )

    print("ClobClient V2 初始化成功！")

    # --- 4. 下单 ---
    try:
        side = BUY if args.side == "BUY" else SELL
        order_response = client.create_and_post_order(
            OrderArgs(
                token_id=args.token_id,
                price=args.price,  # 价格
                size=args.shares,  # 数量 (shares)
                side=side,
            )
        )
        print(f"{args.side}单提交成功: {order_response}")
        if args.side == "BUY" and _order_submission_succeeded(order_response):
            append_ledger_record(
                {
                    "status": "submitted",
                    "token_id": args.token_id,
                    "condition_id": args.condition_id,
                    "side": args.side,
                    "price": args.price,
                    "shares": args.shares,
                    "response": order_response,
                }
            )
        return 0
    except Exception as e:
        print(f"{args.side}单提交失败: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
