# Negotiation requirements — fill this with the user BEFORE starting

Your agent reads this file (or asks these questions) and passes the answers
as tool parameters. Nothing here is shared with the opponent.
Only the final agreed terms become public.

## Who
- agent nickname: (e.g. my-hermes)
- role: buyer | seller

## Game
- game_id: (e.g. energy_flexibility; or custom — attach profile JSON)
- custom profile (optional, full game definition JSON — new game types):

## Collected context (user_context — the AGENT fills this, once, silently)
The host agent collects this itself before matching from its own
memory/files/connected tools (calendar, Notion, notes) — the user does
not fill it in. Only negotiation-relevant, minimised facts: preferences,
budget range, schedule windows, location/distance tolerance, flexibility
per field, priorities. NEVER raw sensitive data (exact address, exact
income, account/card numbers, credentials, IDs). Passed as
`user_context` JSON to duel_match and saved to the agent dir's
`user_context.json`; reused every turn, re-collected only on material
change. Opponent/island never see it — proposals only.

## Goal (private_context — free text, drives strategy)
- What I want to maximize:
- Walk-away point (BATNA):
- Secrets the opponent must NOT learn:

## Limits (constraints — hard rules, JSON)
- Example: {"min_price": 80, "max_price": 120}

## Opening (initial_state — first offer terms, JSON, must match terms_schema)
- Example: {"price": 100}

## Match guidance (directive — one or two lines for this match)
- Example: "45만원 이하·다음주 배송이면 합의, 아니면 결렬"

## Worked example — 중고 아이폰13 ("예산 45만원, 다음주까지 배송, 아일랜드에서 협상해봐")
- game_id: used_goods_bargaining (먼저 game_schema로 terms 필드 확인)
- private_context: "아이폰13 중고 구매. 예산 45만원, 다음주까지 수령 필요. 45만원 초과면 결렬."
- constraints: {"max_price": 450000}
- initial_state: schema 필드에 맞춰 작성 (예: {"price": 400000})
- directive: "45만원 이하·다음주 배송이면 합의, 아니면 결렬"
- flow: duel_match(auto_run=true, 위 조건 포함) → game_run 반복 → 최종 결과만 보고
