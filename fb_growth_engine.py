#!/usr/bin/env python3
"""
Facebook Page Growth & Monetization Engine (Meta Graph API v27.0)
-----------------------------------------------------------------
1. Comment-to-DM Funnel:
   - Monitors recent Page posts & Reels for keyword comments (e.g., PROMPT, TOOLKIT).
   - Posts a natural public reply (boosting comment velocity & algorithmic reach).
   - Sends a compliant Private Reply DM (1 per comment, within 7 days) with your
     lead magnet, affiliate link, or digital product checkout URL.
2. Winner & Earning-Rate Scorer:
   - Scores recent posts/Reels by weighted reach signals (shares, comments,
     keyword-intent conversions) to identify top candidates for repurposing or
     low-budget Meta Ads boosting.

Environment Variables:
  FB_PAGE_ID            Your Facebook Page ID
  FB_PAGE_ACCESS_TOKEN  Long-lived Page Access Token with:
                        pages_read_engagement, pages_manage_engagement,
                        pages_messaging, pages_show_list
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

GRAPH_API_VERSION = "v27.0"
GRAPH_BASE_URL = f"https://graph.facebook.com/{GRAPH_API_VERSION}"

DEFAULT_CONFIG = {
    "posts_to_scan": 15,
    "max_actions_per_run": 25,
    "delay_between_calls_sec": 1.5,
    "max_comment_age_days": 7,
    "rules": [
        {
            "name": "ai_prompt_pack",
            "keywords": ["prompt", "prompts"],
            "public_replies": [
                "Sent it to your Messenger! Check your message requests if you don't see it.",
                "Just DMed you the prompt pack!",
                "Check your inbox—just sent the prompts over."
            ],
            "dm_message": (
                "Hey {first_name}! Here is the AI Prompt Pack you asked for:\n"
                "https://your-link-here.com/prompts\n\n"
                "If you want the full automation toolkit too, reply TOOLKIT anytime."
            ),
        },
        {
            "name": "toolkit_offer",
            "keywords": ["toolkit", "guide", "template", "free"],
            "public_replies": [
                "Just sent the toolkit link to your DMs!",
                "Check your Messenger—just dropped the link for you."
            ],
            "dm_message": (
                "Hey {first_name}! Here's the toolkit & template link:\n"
                "https://your-link-here.com/toolkit\n\n"
                "Let me know if you have any questions setting it up!"
            ),
        },
    ],
    "winner_weights": {
        "shares": 5.0,
        "comments": 3.0,
        "keyword_hits": 4.0,
        "reactions": 1.0,
    },
}


class GraphAPIError(RuntimeError):
    """Raised when the Meta Graph API returns an error payload."""


def graph_request(
    method: str,
    path: str,
    access_token: str,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    query = dict(params or {})
    query["access_token"] = access_token
    url = f"{GRAPH_BASE_URL}/{path.lstrip('/')}"
    if query:
        url = f"{url}?{urllib.parse.urlencode(query)}"

    data = None
    headers = {"User-Agent": "FBGrowthEngine/1.0"}
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            err_payload = json.loads(raw)
            msg = err_payload.get("error", {}).get("message", raw)
        except json.JSONDecodeError:
            msg = raw
        raise GraphAPIError(f"HTTP {exc.code} on {path}: {msg}") from exc


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)


def parse_fb_time(ts: str) -> datetime:
    # Meta returns ISO-8601 like "2026-12-15T04:15:00+0000"
    if ts.endswith("+0000"):
        ts = ts[:-5] + "+00:00"
    return datetime.fromisoformat(ts)


def match_rule(comment_text: str, rules: list[dict[str, Any]]) -> dict[str, Any] | None:
    lowered = comment_text.lower()
    for rule in rules:
        for kw in rule.get("keywords", []):
            if kw.lower() in lowered:
                return rule
    return None


def fetch_recent_posts(page_id: str, token: str, limit: int) -> list[dict[str, Any]]:
    fields = "id,message,created_time,permalink_url,shares,comments.summary(true).limit(0),reactions.summary(true).limit(0)"
    resp = graph_request(
        "GET",
        f"{page_id}/posts",
        token,
        params={"fields": fields, "limit": limit},
    )
    return resp.get("data", [])


def fetch_post_comments(post_id: str, token: str, limit: int = 50) -> list[dict[str, Any]]:
    fields = "id,from,message,created_time,can_reply_privately"
    resp = graph_request(
        "GET",
        f"{post_id}/comments",
        token,
        params={"filter": "stream", "fields": fields, "limit": limit},
    )
    return resp.get("data", [])


def run_comment_funnel(
    page_id: str,
    token: str,
    config: dict[str, Any],
    state_path: Path,
    dry_run: bool,
) -> dict[str, int]:
    state = load_json(state_path, {"replied_comment_ids": []})
    replied_ids: set[str] = set(state.get("replied_comment_ids", []))
    rules = config.get("rules", [])
    max_actions = int(config.get("max_actions_per_run", 25))
    delay_sec = float(config.get("delay_between_calls_sec", 1.5))
    max_age = timedelta(days=int(config.get("max_comment_age_days", 7)))
    now_utc = datetime.now(timezone.utc)

    posts = fetch_recent_posts(page_id, token, int(config.get("posts_to_scan", 15)))
    stats = {"posts_scanned": len(posts), "comments_matched": 0, "dms_sent": 0, "errors": 0}
    actions_taken = 0

    for post in posts:
        if actions_taken >= max_actions:
            break
        post_id = post["id"]
        comments = fetch_post_comments(post_id, token)

        for comment in comments:
            if actions_taken >= max_actions:
                break

            cid = comment.get("id", "")
            if not cid or cid in replied_ids:
                continue

            # Skip comments authored by the Page itself
            author = comment.get("from") or {}
            if author.get("id") == page_id:
                continue

            # Meta allows 1 private reply per comment within 7 days
            created_str = comment.get("created_time")
            if created_str:
                try:
                    if now_utc - parse_fb_time(created_str) > max_age:
                        continue
                except ValueError:
                    pass

            text = (comment.get("message") or "").strip()
            rule = match_rule(text, rules)
            if not rule:
                continue

            stats["comments_matched"] += 1
            first_name = (author.get("name") or "there").split()[0]
            dm_text = rule["dm_message"].format(first_name=first_name)
            public_reply = random.choice(rule["public_replies"])

            if dry_run:
                print(f"[DRY-RUN] Match ({rule['name']}) on comment {cid} by {first_name}: '{text}'")
                print(f"          Public reply -> {public_reply}")
                print(f"          Private DM   -> {dm_text.splitlines()[0]}...")
                actions_taken += 1
                continue

            try:
                # 1. Send Private Reply DM via official Messenger API
                if comment.get("can_reply_privately", True):
                    graph_request(
                        "POST",
                        f"{page_id}/messages",
                        token,
                        json_body={
                            "recipient": {"comment_id": cid},
                            "message": {"text": dm_text},
                        },
                    )
                    stats["dms_sent"] += 1

                # 2. Post public reply to boost comment thread velocity
                graph_request(
                    "POST",
                    f"{cid}/comments",
                    token,
                    json_body={"message": public_reply},
                )

                replied_ids.add(cid)
                actions_taken += 1
                time.sleep(delay_sec)
            except GraphAPIError as exc:
                stats["errors"] += 1
                print(f"[WARN] Failed on comment {cid}: {exc}", file=sys.stderr)

    if not dry_run:
        # Keep the latest 5,000 IDs to prevent unbounded file growth
        state["replied_comment_ids"] = list(replied_ids)[-5000:]
        state["last_run_utc"] = now_utc.isoformat()
        save_json(state_path, state)

    return stats


def run_winner_report(
    page_id: str,
    token: str,
    config: dict[str, Any],
    report_path: Path,
) -> list[dict[str, Any]]:
    weights = config.get("winner_weights", DEFAULT_CONFIG["winner_weights"])
    rules = config.get("rules", [])
    posts = fetch_recent_posts(page_id, token, int(config.get("posts_to_scan", 15)))
    scored: list[dict[str, Any]] = []

    for post in posts:
        post_id = post["id"]
        shares = int((post.get("shares") or {}).get("count", 0))
        comments_count = int(
            (post.get("comments") or {}).get("summary", {}).get("total_count", 0)
        )
        reactions_count = int(
            (post.get("reactions") or {}).get("summary", {}).get("total_count", 0)
        )

        # Count high-intent keyword comments
        comments = fetch_post_comments(post_id, token, limit=100)
        keyword_hits = sum(
            1 for c in comments if match_rule(c.get("message", ""), rules) is not None
        )

        score = (
            shares * float(weights.get("shares", 5.0))
            + comments_count * float(weights.get("comments", 3.0))
            + keyword_hits * float(weights.get("keyword_hits", 4.0))
            + reactions_count * float(weights.get("reactions", 1.0))
        )

        scored.append(
            {
                "post_id": post_id,
                "permalink_url": post.get("permalink_url", ""),
                "created_time": post.get("created_time", ""),
                "snippet": (post.get("message") or "").replace("\n", " ")[:90],
                "shares": shares,
                "comments": comments_count,
                "keyword_hits": keyword_hits,
                "reactions": reactions_count,
                "growth_score": round(score, 1),
                "boost_recommended": score >= 50.0,
            }
        )

    scored.sort(key=lambda x: x["growth_score"], reverse=True)
    save_json(
        report_path,
        {
            "generated_at_utc": datetime.now(timezone.utc).isoformat(),
            "top_posts": scored,
        },
    )
    return scored


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Meta-compliant Facebook Page Growth & Monetization Engine"
    )
    parser.add_argument(
        "--mode",
        choices=["funnel", "report", "all"],
        default="all",
        help="Run comment-to-DM funnel, winner report, or both.",
    )
    parser.add_argument(
        "--config",
        default="growth_rules.json",
        help="Path to keyword & scoring config JSON.",
    )
    parser.add_argument(
        "--state",
        default="growth_state.json",
        help="Path to deduplication state JSON.",
    )
    parser.add_argument(
        "--report-out",
        default="winners_report.json",
        help="Output path for the winner & conversion report.",
    )
    parser.add_argument(
        "--init-config",
        action="store_true",
        help="Write a starter growth_rules.json file and exit.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simulate comment matching without sending replies or DMs.",
    )
    args = parser.parse_args()

    config_path = Path(args.config)
    if args.init_config:
        save_json(config_path, DEFAULT_CONFIG)
        print(f"Created starter config at {config_path.resolve()}")
        return 0

    page_id = os.environ.get("FB_PAGE_ID", "").strip()
    token = os.environ.get("FB_PAGE_ACCESS_TOKEN", "").strip()
    if not page_id or not token:
        print(
            "Error: Set FB_PAGE_ID and FB_PAGE_ACCESS_TOKEN environment variables.",
            file=sys.stderr,
        )
        return 1

    config = load_json(config_path, DEFAULT_CONFIG)

    if args.mode in ("funnel", "all"):
        stats = run_comment_funnel(page_id, token, config, Path(args.state), args.dry_run)
        print(f"Funnel Summary: {json.dumps(stats)}")

    if args.mode in ("report", "all"):
        winners = run_winner_report(page_id, token, config, Path(args.report_out))
        print(f"Top {min(3, len(winners))} Performing Posts:")
        for idx, item in enumerate(winners[:3], start=1):
            print(
                f"  {idx}. Score {item['growth_score']} | "
                f"Shares={item['shares']} Comments={item['comments']} "
                f"KW_Hits={item['keyword_hits']} | {item['permalink_url']}"
            )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
