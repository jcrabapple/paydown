# VISION_ALIGN: Aligning Paydown with the Card-Payoff + Safe-to-Spend Vision

Status: Proposed specification (pre-implementation).
Supersedes nothing; extends `docs/PLAN.md`, `docs/CASH.md`, `docs/SAFE.md`, `docs/SUBSCRIPTIONS.md`, and `docs/API1.md`. All existing semantic invariants and Android `API1` contracts remain intact.

---

## 1. Vision & Current Gaps

Paydown's core purpose is:
1. **Focus first on paying down credit card balances.**
2. **Total outstanding balances across all cards** and **total minimum monthly payments** across every card.
3. **Give clear per-card guidance** on which cards get **minimum payment only** vs. which card(s) get **extra** under the user's strategy (`avalanche`, `snowball`, or `custom`).
4. **Compute all of this inside the user's monthly budget** (paychecks, bills, everyday spending, subscriptions, goals, buffer).
5. **Show what is truly "Safe to Spend"** after accounting for all of those commitments.

### Where the current app drifts
1. **Safe-to-Spend ignores budgeted everyday spending and planned extra card payments (`app/sts.py`)**:
   `safe_to_spend_cents` reserves `cash_total - pending_out - bills - card_minimums - goals - cash_floor`. Both `planned_spending_cents` (groceries, gas, etc. prorated until payday) and `planned_extra_cents` (the extra card payment your budget chose) are excluded from the headline number and tucked away as notes.
2. **Today breakdown preview disagrees with its own headline (`app/static/views/today.js`)**:
   The collapsed `<summary>` prints `$4,120.00 cash - $1,960.00 reserved` while the hero says `$610.00`, because goals and cash floor are omitted from the preview subtraction.
3. **Converted subscriptions vanish from Safe-to-Spend and Upcoming (`app/main.py`, `app/sts.py`)**:
   Converting a bill into a subscription keeps it in `compute_budget`, but drops its upcoming due date from `sts.py` and `/api/upcoming`.
4. **Card guidance is too subtle (`app/static/views/month.js`, `accounts.js`, `today.js`)**:
   - `Accounts` has no `Total Minimums` KPI and no payoff-target / minimum-only badge.
   - `Budget` merges card minimums into `SPENDING & MINS`, hiding the minimum total.
   - `Month` rows omit each card's `Balance`, `APR`, and `Minimum` (forcing the user to compute `Recommended - extra`), give minimum-only cards no explicit label, and do not explain *why* the target card was picked.
   - `Today` has no card payoff summary unless debt *increased* last month (`growthNote`), sorts already-paid items above due items in `Before payday`, styles `Log payment` as low-affordance text next to `Mark paid` buttons, and uses the same green pill styling for `min paid` (extra still planned) and `paid`.

---

## 2. Design Tradeoff: Pre-Payday Cash vs. Monthly Budget Extra

Paydown answers two related but distinct Safe-to-Spend questions:
- **Cash Safe-to-Spend (Today, until next payday)**: How much cash currently in checking/savings can be spent before the next paycheck without missing a bill, minimum, goal, or floor.
- **Monthly Budget Surplus (`Leftover`)**: How much monthly income remains unallocated after bills, spending, subscriptions, goals, buffer, minimums, and planned extra debt payments.

Blindly subtracting an entire month's `planned_extra_cents` from current checking before mid-month paychecks land creates false negative ("Short by $X") alerts even when the monthly budget is balanced.

### Resolution
1. **Keep `safe_to_spend_cents` backward-compatible by default** (so existing S1 invariants and Android `API1` clients continue to receive the exact cash-until-payday figure), **or** let the user opt into strict plan reservation via `settings.sts_reserve_mode`:
   - `'minimums'` (default): reserves cash bills, cash subscriptions, card minimums, pending card payments, goals, and cash floor.
   - `'with_spending'`: also reserves `planned_spending_cents` (prorated everyday spending until payday).
   - `'with_plan'`: reserves `planned_spending_cents` AND `planned_extra_cents` (extra card payments still owed in the window).
2. **Always return all three tiers on `GET /api/safe-to-spend`** (and `GET /api/mobile/home.safe_to_spend`) regardless of `sts_reserve_mode`, so the Today hero can always show the full picture transparently:
   - `safe_to_spend_cents`: the active headline figure (governed by `sts_reserve_mode`, defaulting to `'minimums'` for full backward compatibility).
   - `after_spending_cents`: `base_safe - planned_spending_cents` (what remains after prorated groceries/gas until payday).
   - `after_plan_cents`: `base_safe - planned_spending_cents - planned_extra_cents` (what remains after everyday spending AND planned extra card payments).
   - `total_deducted_cents`: exact sum subtracted from `cash_total_cents` to produce `safe_to_spend_cents`, guaranteeing the identity:
     `cash_total_cents - total_deducted_cents == safe_to_spend_cents`.

---

## 3. Data Model Changes (`app/db.py` & `app/models.py`)

All migrations are idempotent (`PRAGMA table_info` guards) and included in `db.export_all` / `db.import_all`.

### 3.1 `settings` table
Add column:
- `sts_reserve_mode TEXT NOT NULL DEFAULT 'minimums'` (`CHECK` / Pydantic enum: `'minimums' | 'with_spending' | 'with_plan'`).

`SettingsIn` and `GET/PUT /api/settings` accept and return `sts_reserve_mode`.

### 3.2 `subscriptions` table
Add column:
- `paid_from TEXT NOT NULL DEFAULT 'cash'` (`'cash' | 'card'`).

`SubscriptionIn` accepts `paid_from: str = "cash"` (validated `in ("cash", "card")`).
`POST /api/subscriptions/from-expense/{expense_id}` copies `exp.get("paid_from") or "cash"` into the created subscription row so converting a card-paid bill preserves `paid_from = 'card'` and converting a checking bill preserves `paid_from = 'cash'`.

---

## 4. Backend & Pure-Module Contract Changes

### 4.1 Pure Safe-to-Spend (`app/sts.py`)

Add optional parameters (with defaults so legacy callers/tests never break):
- `subscriptions: list[dict] = ()` (active subscription rows: `id, name, amount_cents, cycle, next_date, paid_from`)
- `sts_reserve_mode: str = "minimums"`

#### Subscription obligations in `safe_to_spend()`
For each active subscription `s` in `subscriptions`:
1. Generate renewal dates in `[today, bill_end]` (using `subscriptions.next_renewal` and `subscriptions.advance` while `d <= bill_end`; weekly subscriptions can hit multiple times inside a 2-week pay window, monthly/quarterly/yearly at most once).
2. If `(s.get("paid_from") or "cash") == "card"`:
   append `{"kind": "subscription", "id": s["id"], "name": s["name"], "date": d.isoformat(), "amount_cents": s["amount_cents"], "status": "on_card", "reserved": False, "undated": False}`.
3. If `(s.get("paid_from") or "cash") == "cash"`:
   append `{"kind": "subscription", "id": s["id"], "name": s["name"], "date": d.isoformat(), "amount_cents": s["amount_cents"], "status": "due", "reserved": True, "undated": False}`.
4. Sort order for `obligations`: `(o["date"], {"bill": 0, "subscription": 1, "card": 2}.get(o["kind"], 9), o["id"])`.

Note: `subscriptions_due_cents` = sum of `amount_cents` for `kind == "subscription"` and `reserved == True` (also folded into `obligations_total_cents`).

#### Mode & companion totals in `safe_to_spend()`
Let:
- `base_safe = cash_total_cents - pending_out_cents - obligations_total - goals_set_aside_cents - cash_floor_cents`
- `planned_spending_cents = round_half_up_cents(spending_monthly_cents * min(window_days, dim) / dim)`
- `after_spending_cents = base_safe - planned_spending_cents`
- `after_plan_cents = base_safe - planned_spending_cents - planned_extra_cents`

Depending on `sts_reserve_mode`:
- `'minimums'`: `safe = base_safe`, `total_deducted = pending_out_cents + obligations_total + goals_set_aside_cents + cash_floor_cents`
- `'with_spending'`: `safe = after_spending_cents`, `total_deducted = ... + planned_spending_cents`
- `'with_plan'`: `safe = after_plan_cents`, `total_deducted = ... + planned_spending_cents + planned_extra_cents`

Return keys added to `safe_to_spend()` dict (all existing keys unchanged):
```jsonc
{
  "sts_reserve_mode": "minimums",
  "subscriptions_due_cents": 0,
  "total_deducted_cents": 351000,
  "after_spending_cents": 28300,
  "after_plan_cents": -116000
}
```
Invariant pinned by test: `cash_total_cents - total_deducted_cents == safe_to_spend_cents` for every mode.

### 4.2 Pure Payoff Guidance Metadata (`app/engine.py`)

Enrich `this_month_plan()` output rows (additive fields only; existing keys unchanged):
- `balance_cents`: card's start-of-month balance passed to `this_month_plan`
- `apr`: card's effective APR
- `priority`: card's `priority`
- `priority_rank`: 1-based rank in `_strategy_order` (`1` for top priority open card; `null` if balance == 0)
- `action`:
  - `"pay_extra"` if `extra_cents > 0`
  - `"minimum_only"` if `extra_cents == 0 and minimum_cents > 0`
  - `"paid_off"` if `recommended_cents == 0`
- `reason`: deterministic short explanation based on `strategy` and `action`:
  - `avalanche` + `pay_extra`: `"Highest APR (${apr:.2f}%)"` (or `"Top payoff target (${apr:.2f}% APR)"` if rank > 1 receiving rollover)
  - `snowball` + `pay_extra`: `"Smallest balance"` (or `"Next smallest balance"` if rank > 1 receiving rollover)
  - `custom` + `pay_extra`: `"Custom priority #${rank}"`
  - `minimum_only`: `"Minimum only — extra goes to ${first_target_name}"` (or `"Minimum only — no extra in budget"` if `first_target_name` is None)
  - `paid_off`: `"Paid off"`

### 4.3 API Endpoints (`app/main.py`)

All changes are additive so `docs/API1.md` and `paydown-android` stay 100% compatible.

1. **`_plan_rows(conn, month)`** (used by `/api/month/{month}`, `/api/safe-to-spend`, `/api/reminders`, `/api/mobile/home`):
   - Attaches live `current_balance_cents` (from `cards` table), `apr` (effective), `apr_effective_source`, `min_source`, `credit_limit_cents` alongside the `this_month_plan()` fields (`balance_cents` [month-start], `priority_rank`, `action`, `reason`).
   - Preserves `minimum_cents`, `extra_cents`, `recommended_cents`, `paid_cents`, `remaining_cents`, `min_remaining_cents`, `due_day`, `next_due_date`, `bank_overdue`, `sync`, `name`.

2. **`GET /api/month/{month}`** (and `GET /api/mobile/home`):
   Add top-level `cards_summary`:
   ```jsonc
   "cards_summary": {
     "open_count": 4,
     "total_balance_cents": 2075000,            // sum of live balances across open cards
     "month_start_balance_cents": 2090000,      // sum of month-start balances
     "total_minimums_cents": 58000,             // budget.minimums_total_cents
     "total_credit_limit_cents": 3200000,       // sum across open cards with credit_limit_cents != null (null if none)
     "utilization_pct": 64.8,                   // null if total_credit_limit_cents is null or 0
     "weighted_apr": 19.1,                      // balance-weighted APR across open cards with balance > 0
     "target_card_id": 3,                       // card_id of rank-1 card with action == 'pay_extra', else null
     "target_card_name": "Store Card",
     "overpaid_off_plan_cents": 0               // sum of max(0, paid - recommended) on cards where extra_cents == 0
   }
   ```

3. **`GET /api/safe-to-spend`** (and `GET /api/mobile/home.safe_to_spend`):
   - Pass active `subscriptions` and `settings.sts_reserve_mode` into `sts_mod.safe_to_spend(...)`.
   - Attach `payoff_summary` (derived from current month's `_plan_rows` and open cards):
     ```jsonc
     "payoff_summary": {
       "total_card_balance_cents": 2075000,
       "total_minimums_cents": 58000,
       "strategy": "avalanche",
       "month_paid_cents": 83000,
       "month_recommended_cents": 202300,
       "target_card": {
         "card_id": 3,
         "name": "Store Card",
         "balance_cents": 82500,
         "apr": 29.99,
         "recommended_cents": 88149,
         "remaining_cents": 84649,
         "reason": "Highest APR (29.99%)"
       }
     }
     ```
     (`target_card` is `null` if there are no open balances or no card with `extra_cents > 0`).

4. **`GET /api/upcoming`**:
   Include active subscriptions whose renewal dates fall in `[today, end]` with:
   `{"date": iso, "kind": "subscription", "id": s["id"], "name": s["name"], "amount_cents": s["amount_cents"], "status": "on_card" if paid_from == "card" else "due"}`.
   Sort order: `kind_order = {"payday": 0, "bill": 1, "subscription": 2, "card": 3, "goal": 4}`.

---

## 5. Frontend UI & Copy Redesign (`app/static/`)

No build step, no inline `style="..."` attributes (use CSS classes or JS CSSOM), all strings escaped with `esc()`.

### 5.1 Today (`app/static/views/today.js`)
1. **Hero Safe-to-Spend card**:
   - Keep the primary headline number (`Safe to spend`) and daily allowance (`$X/day` shown once in the pill or subtext, not duplicated in both).
   - Directly below the headline (visible without opening `<details>`), show a compact 2-pill / 2-line **After budget check**:
     - If `sts_reserve_mode == 'minimums'`:
       - When `planned_spending_cents > 0`: `"After budgeted spending (${usd(sts.planned_spending_cents)}): ${usd(sts.after_spending_cents)}"`
       - When `planned_extra_cents > 0`: `"After planned extra to cards (${usd(sts.planned_extra_cents)}): ${usd(sts.after_plan_cents)}"` (marked `warn`/`bad` tone if negative, `good` if >= 0).
     - If `sts_reserve_mode == 'with_spending'` or `'with_plan'`, label the hero explicitly (`Safe to spend (after spending)` / `Safe to spend (after full payoff plan)`).
   - Fix the collapsed `<details class="sts-breakdown">` summary text:
     `"${usd(sts.cash_total_cents)} cash - ${usd(sts.total_deducted_cents)} reserved"` so `cash - reserved == safe_to_spend` on sight. Inside the waterfall, list subscriptions due (`Subscriptions before payday`) when > 0, and mark `planned_spending_cents` / `planned_extra_cents` as `subtracted` vs `not subtracted` depending on `sts_reserve_mode`.
2. **Compact Card Payoff Focus strip** (right under the hero, above `Before payday`):
   - Renders when `sts.payoff_summary && sts.payoff_summary.total_card_balance_cents > 0`.
   - Shows:
     - **Total card debt** (`usd(total_card_balance_cents)`)
     - **This month's payoff**: `Paid ${usd(month_paid_cents)} of ${usd(month_recommended_cents)}`
     - **Focus card**: `"Pay extra on ${target_card.name} (${target_card.reason}) — ${usd(target_card.remaining_cents)} left"` with a quick link to `#/month`.
3. **Before payday list (`beforePaydayPanel`)**:
   - **Sort order**: actionable unpaid items (`overdue`, `due`, `spread`) FIRST by date; settled/informational items (`covered`, `paid`, `on_card`) BELOW (or inside a compact `Settled this cycle (N)` disclosure when > 2 settled items).
   - **Action parity**: promote card `Log payment` from a muted `.linklike` to `<a class="btn small" href="#/month/...">Log payment</a>` matching `Mark paid`.
   - **Distinguish `min paid` vs `paid`**: give `covered` (`min paid`) an `info` / `extra` pill (`min paid · extra planned`) instead of the identical green `paid` pill, so users don't mistake a partial-plan card for finished.
   - **Subscription rows**: render `kind === 'subscription'` with a `sub` pill and due date.
4. **Coming up (`upcomingPanel`)**:
   - Fix row flex layout in `pages.css` so long card names and `+$X extra planned` don't break into awkward 2-line pill wraps on desktop.
   - Add `subscription: 2` to `KIND_ORDER`.

### 5.2 Month (`app/static/views/month.js`)
1. **Top KPI strip**:
   - Add **Total card debt** tile (`cards_summary.total_balance_cents` with subnote `${open_count} open cards · ${weighted_apr}% avg APR`) alongside `Income`, `Committed` (show `min ${usd0(...)}` clearly), `Extra to cards`, and `Cash`.
2. **Cash reserve panel copy fix**:
   - Fix the grammatical typo `"and + $550.00 set aside for goals"` -> clean comma/semicolon phrasing (`"Keeps $X for essentials, $Y floor, $Z goals, and $W unpaid extra."`), and add a compact inline note explaining runway (`effective cash minus floor and unpaid extra, divided by 1 month of essentials`).
3. **This month's plan (`planPanel`) — Explicit Card Guidance**:
   - Every card row displays:
     - Header: Card name + **Guidance badge**:
       - `action === 'pay_extra'` and `priority_rank === 1`: `<span class="pill extra">#1 Focus — pay extra</span>`
       - `action === 'pay_extra'` and `priority_rank > 1`: `<span class="pill extra">Rollover — pay extra</span>`
       - `action === 'minimum_only'`: `<span class="pill off">Minimum only</span>`
       - `action === 'paid_off'`: `<span class="pill good">Paid off</span>`
     - Context subline: `"Balance ${usd(row.balance_cents)} · ${Number(row.apr).toFixed(2)}% APR · ${esc(row.reason)}"`
     - Breakdown numbers: explicitly show **Minimum** (`usd(row.minimum_cents)`), **Extra** (`usd(row.extra_cents)`), **Recommended** (`usd(row.recommended_cents)`), **Paid** (`usd(paid)`), and **Remaining** (`usd(remaining)`, emphasized bold).
   - **Overpayment awareness**:
     - If `cards_summary.overpaid_off_plan_cents > 0`, show a non-blocking `note` banner inside `This month's plan`: `"${usd(overpaid)} paid above plan on minimum-only card(s). Remaining targets on other cards stay unchanged unless you adjust extra or cash sweep."`
   - Standardize logged payment dates with `dueDateLabel` / short human format (`Oct 19` instead of raw `2026-10-19`) while preserving full date in `title`.

### 5.3 Budget (`app/static/views/budget.js`)
1. **Top Overview metrics & allocation bar**:
   - Split `Spending & mins` so **Card minimums** gets its own clear metric tile or explicit pair:
     `Monthly income` | `Bills & subs` | `Spending` | `Card minimums` | `Extra to debt` (5-up responsive `.overview-metrics`, or 4 tiles where `Card minimums` is separated from `Spending` and `Bills & subs` + `Spending` share a clean line). Preferred: 5-column responsive grid on desktop (`Income`, `Bills & subs`, `Spending`, `Card minimums`, `Extra to debt`) so minimums are never buried!
   - Reorder legend swatches to match the bar and metrics order (`Bills`, `Subscriptions`, `Spending`, `Card minimums`, `Extra to debt`), and add a muted `Unassigned` swatch when `leftover_cents > 0` so the pale remainder segment on the right edge of the bar is explained.
2. **Bills & Subscriptions forms**:
   - In `subDialog` (`app/static/views/subscriptions.js`), add `Paid from` (`Checking` / `Credit card`) matching `expenseForm`, so users can mark card-paid subscriptions as `on_card` in Safe-to-Spend.

### 5.4 Accounts (`app/static/views/accounts.js`)
1. **Top KPI strip**:
   - Add **Total minimums** tile (`sum(min_payment_cents)` across open cards with balance > 0) and **Overall utilization** (or include utilization as the subnote on `Total card debt`: `${openCards.length} open · ${util}% utilization`). Keep KPI count <= 4 (`Total card debt`, `Total minimums`, `Weighted APR`, `Counted cash`).
2. **Card sorting & payoff badges**:
   - Fetch `/api/month/${todayMonth()}` once (already fetched!) and sort open cards by `priority_rank` (with paid-off/closed cards at the end), or show a `#1 Focus — pay extra` / `Minimum only` badge derived from `plan` on each card header alongside `Payoff <Month>`.
   - Show `Credit limit` explicitly when set (`Limit $8,000.00 · Utilization 58.6%`).
   - Show `Balance updated <relTime>` for manual cards if `balance_log` has a latest entry (`history.at(-1)?.logged_on`), so freshness is visible.
   - Move `Delete` button out of the main `.card-actions` row and place it inside the `Edit` dialog (alongside `Unlink from bank`), eliminating accidental delete taps and visual clutter.
   - For the `.spark-wrap` balance chart (`charts.js`): add a subtle muted caption (`"Balance history (${history.length} pts)"`) or hide the sparkline when `history.length < 2` instead of rendering a misleading flat/single-slope line.

### 5.5 Settings (`app/static/views/settings.js`)
- Under **Cash reserve & automation**, add a clean `<select name="sts_reserve_mode">` (`"Safe-to-Spend reserves"`):
  - `minimums`: `Bills, card minimums, goals & cash floor (default)`
  - `with_spending`: `+ Budgeted everyday spending until payday`
  - `with_plan`: `+ Everyday spending & planned extra card payments`

---

## 6. Verification & Lane Ownership

### 6.1 Required Tests (`uv run pytest -q`)
1. **`tests/test_vision_align.py` (new)**:
   - `sts_reserve_mode`: hand-checked cents proving `'minimums'`, `'with_spending'`, and `'with_plan'` satisfy `cash_total - total_deducted == safe_to_spend` and match `after_spending_cents` / `after_plan_cents`.
   - Subscriptions in STS & `/api/upcoming`: cash-paid subscription due before payday reduces `safe_to_spend_cents` by `amount_cents`; card-paid subscription appears as `status="on_card", reserved=False` and does NOT reduce `safe_to_spend_cents`. Converting a bill (`from-expense`) preserves `paid_from`.
   - Payoff guidance metadata: `this_month_plan` emits `action in ('pay_extra', 'minimum_only', 'paid_off')`, `priority_rank`, and strategy-accurate `reason` for `avalanche`, `snowball`, and `custom` (including rollover case where rank 2 also gets `pay_extra`).
   - `cards_summary` on `/api/month/{month}` and `payoff_summary` on `/api/safe-to-spend`: exact sums for `total_balance_cents`, `total_minimums_cents`, `weighted_apr`, `utilization_pct`, `target_card_id`, `overpaid_off_plan_cents`.
   - `API1` compatibility: `/api/mobile/home` still matches `/api/month/{m}`, `/api/safe-to-spend`, and `/api/upcoming` identically; no existing `test_sts*` or `test_fix5*` assertions broken.
2. **Browser interaction pass (scratch DB + port 8487)**:
   - Emulate `1280x860` and `390x844` (assert zero horizontal overflow).
   - Verify `Today`: Focus strip visible when open cards > 0; breakdown `<summary>` subtraction equals `safe_to_spend_cents`; unpaid `Before payday` rows appear before paid rows; `Log payment` is a clickable `.btn`.
   - Verify `Month`: `Total card debt` KPI present; plan rows display `Balance`, `APR`, `Minimum`, `Extra`, and `Minimum only` vs `#1 Focus — pay extra` badge; `Overpaid` note appears when a min-only card is overpaid.
   - Verify `Accounts`: `Total minimums` KPI present; cards display payoff badge and `Limit`; `Delete` is inside `Edit` modal rather than on card face.
   - Verify `Budget` & `Settings`: 5-metric allocation overview on `Budget`, `sts_reserve_mode` persists on `Settings`, `Paid from` persists on `Subscriptions`.
   - Run the undefined-call sweep + forced mutation error-banner check (`unhandledrejection` empty).

### 6.2 Parallel Lane Ownership (if executed via subagents)
- **Orchestrator (before dispatching)**:
  1. Commit `docs/VISION_ALIGN.md`.
  2. Land `app/db.py` + `app/models.py` migrations (`sts_reserve_mode`, `subscriptions.paid_from`) and `app/static/components.css` / `app/static/app.css` shared token/pill additions (`pill.info`, 5-col `.overview-metrics`, `.payoff-strip`).
- **Lane A (Backend Pure + Engine)**: owns `app/sts.py`, `app/engine.py`, unit tests in `tests/test_vision_align_pure.py`.
- **Lane B (Backend API Wiring)**: owns `app/main.py` (`_plan_rows`, `month_bundle`, `safe_to_spend_route`, `upcoming`, `subscription_from_expense`, `settings`), integration tests in `tests/test_vision_align_api.py`. (Runs after Lane A or against Lane A's frozen signatures above.)
- **Lane C (Frontend — Today & Month)**: owns `app/static/views/today.js`, `app/static/views/month.js`.
- **Lane D (Frontend — Budget, Subscriptions, Accounts, Settings & CSS)**: owns `app/static/views/budget.js`, `app/static/views/subscriptions.js`, `app/static/views/accounts.js`, `app/static/views/settings.js`, `app/static/pages.css`.
- **After lanes**: Orchestrator verifies `uv run pytest -q`, checks `paydown-android` OpenAPI compatibility (`create_app(...).openapi()`), runs scratch-server browser pass, deploys to `budget.service`, and verifies prod via curl + static sha1 check.
