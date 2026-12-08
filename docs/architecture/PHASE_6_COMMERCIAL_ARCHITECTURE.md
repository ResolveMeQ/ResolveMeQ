# Phase 6 — Commercial architecture (design only)

**Status:** Design document — **no implementation in this phase.**  
**Depends on:** Phase 1 resolution ledger, Phase 2 verified closes, existing `Plan` / `Subscription` / Dodo Payments stack, MSP team kinds (`msp` / `msp_client`).  
**Audience:** Founder, product, engineering, finance.

---

## 1. Goals

1. **Per-resolution billing** — Charge (or credit against a pool) for *proven* AI resolutions, not for “AI said done.”
2. **MSP white-label** — Let MSPs present ResolveMeQ under their brand to client workspaces without forking the product.
3. **Auditability** — Every charge traces to ledger events a customer can dispute with evidence.

Non-goals for a future implementation phase (not this doc’s delivery): shipping code, changing Dodo SKUs live, or marketing “verified resolution” before the billable rules below are coded and tested.

---

## 2. Current foundation (as-built)

| Piece | Role in Phase 6 |
|-------|-----------------|
| `ResolutionEvent` (`ai_closed`, `user_confirmed`, `auto_confirmed_by_silence`, `reopened`, `human_closed`, `escalated`) | Source of truth for “what happened” |
| `pending_verification` + team `verification_window_hours` | Gate between AI close and confirmation |
| `AgentUsageMonthly` + `Plan.max_agent_operations_per_month` | Today’s metering is **operations**, not resolutions |
| `Subscription` + Dodo (`PlanGatewayProduct`, invoices) | Seat/plan subscription rails |
| `Team.team_kind` = `msp` / `msp_client` + `msp_parent` | Tenant hierarchy for white-label + usage roll-up |

Phase 6 design **adds** a resolution-metered commercial layer beside (not replacing) plan subscriptions unless a SKU explicitly says otherwise.

---

## 3. Per-resolution billing

### 3.1 Billable resolution event

Introduce a conceptual record **`BillableResolution`** (name TBD in implementation):

| Field | Meaning |
|-------|---------|
| `id` | Stable UUID |
| `ticket_id` | ResolveMeQ ticket |
| `team_id` / `billing_account_id` | Who pays (see §3.6) |
| `qualification` | `user_confirmed` \| `silence_confirmed` |
| `ai_closed_at` / `confirmed_at` | Timestamps from ledger |
| `confidence` | Snapshot from `ai_closed` |
| `amount` / `currency` | Settled unit price or pool debit |
| `status` | `pending` → `billable` → `invoiced` \| `credited` \| `void` |
| `idempotency_key` | e.g. `br:{ticket_id}:{ai_closed_event_id}` |
| `ledger_refs` | IDs of `ResolutionEvent` rows that qualify this charge |

**Derivation rule (normative):**

1. There exists an `ai_closed` event for the ticket.
2. The **next terminal confirmation** after that `ai_closed` (ignoring non-terminal noise) is either:
   - `user_confirmed` (explicit), or
   - `auto_confirmed_by_silence` (silence),
   and **no** `reopened` appears between that `ai_closed` and that confirmation.
3. Exactly **one** `BillableResolution` may be created per `(ticket_id, ai_closed_event_id)`.

Human-only closes (`human_closed` without a preceding billable AI path) are **not** billable under the AI resolution SKU.

### 3.2 Explicit confirmation vs silence

| Path | When billable | Commercial posture |
|------|---------------|--------------------|
| **Explicit** (`user_confirmed`) | Immediately when confirmed | Full unit price (or 1.0 pool unit) |
| **Silence** (`auto_confirmed_by_silence`) | When silence job fires after window | **Discounted** unit (recommended default **0.5×**) *or* excluded on “proof-only” plans |

**Product decision (recommended default):**

- Bill **both**, with silence at a reduced rate.
- Surface both rates on the invoice line item (`qualification` column).
- Enterprise contracts may set `silence_billable=false`.

Silence is **not** marketed as “user verified success”; invoice copy must say “auto-confirmed after verification window.”

### 3.3 Reopen rules

| Scenario | Effect on `BillableResolution` |
|----------|--------------------------------|
| `reopened` **before** confirmation | No billable event is created for that `ai_closed` |
| `reopened` **after** `user_confirmed` / silence, within **credit window** (default **7 days**) | Status → `credited`; issue credit note / restore pool unit |
| `reopened` after credit window | No automatic credit; support may void manually with audit note |
| New `ai_closed` after reopen | New potential billable cycle with new idempotency key |

Credit window is configurable per plan (`resolution_credit_days`).

### 3.4 Refund / credit rules

1. **Automatic credit** — reopen within credit window (§3.3).
2. **Manual credit** — staff/MSP admin voids with reason codes: `customer_dispute`, `duplicate`, `qa_fail`, `goodwill`.
3. **Partial credits** — not in v1; whole unit only.
4. **Cash refunds** — only when the period was already invoiced and paid; otherwise adjust open invoice / pool balance.
5. Credits never delete ledger history; they append compensating commercial rows.

### 3.5 Duplicate billing prevention

| Guard | Mechanism |
|-------|-----------|
| Idempotency key | Unique on `(billing_account, idempotency_key)` |
| One charge per AI close | Key includes `ai_closed` event PK |
| Replay-safe jobs | Celery “materialize billable” task uses `get_or_create` |
| Invoice lines | Reference `billable_resolution_id`; gateway metadata carries same id |
| Cross-SKU | Resolution charges never double-count as “agent operations” unless plan explicitly says “hybrid” |

### 3.6 Metering model

**Recommended v1 packaging (hybrid):**

| Component | Meter | Who pays |
|-----------|-------|----------|
| Platform subscription | Seats / clients / connectors (existing `Plan`) | Workspace owner or MSP hub |
| AI resolution overage **or** included pool | `BillableResolution` count (weighted: explicit=1, silence=`silence_weight`) | Same billing account |
| Agent ops (analyze/chat) | Keep `AgentUsageMonthly` as soft/hard cap for abuse | Same |

**MSP roll-up:** Meter at **MSP hub** billing account; attribute usage to `msp_client` team for reporting. Client workspaces do not pay ResolveMeQ directly in white-label mode (§4).

**Period:** Align resolution meters to `Subscription.current_period_*` when present; else calendar month UTC.

### 3.7 Invoice generation

1. **Materialize** billable rows throughout the period (near real time).
2. **Close period** job: freeze billable set → create `Invoice` (or Dodo usage report) with line items grouped by qualification and client team.
3. **Subscription base fee** remains on existing Dodo subscription product.
4. **Usage component** options (pick one SKU strategy per plan):
   - **A.** Included N resolutions + overage price via Dodo metered component.
   - **B.** Pure pre-paid resolution packs (debit pool; invoice when pack purchased).
   - **C.** Enterprise invoice-outside-gateway (export CSV + manual AR).

Recommended launch: **A** for self-serve; **C** allowed for MSP annual contracts.

### 3.8 Billing reconciliation

Monthly (or on dispute):

1. Export `BillableResolution` for period.
2. Join to `ResolutionEvent` chain; assert qualification still holds (no late reopen that should have credited).
3. Diff vs gateway usage records / invoice lines by `billable_resolution_id`.
4. Exception queue: missing gateway id, orphan invoice line, credited-but-charged.

Dashboard surfaces: billable count, credit rate, silence share, reopen-after-bill rate (health of AI).

### 3.9 Historical auditability

Immutable chain:

```
Ticket → ResolutionEvent* → BillableResolution → InvoiceLine / CreditNote
```

Requirements:

- Never update `ResolutionEvent` (already append-only).
- `BillableResolution` status transitions append `BillableResolutionEvent` (or status history JSON with actor).
- Exports retain ≥ **7 years** for enterprise (configurable retention policy).
- Customer-facing “Why was I charged?” deep-link shows ticket + confirmation type + timestamps.

### 3.10 Evaluation of alternatives

| Approach | Pros | Cons | Verdict |
|----------|------|------|---------|
| Bill on `ai_closed` | Simple | Overcharges unreproduced “fixes” | Reject |
| Bill only `user_confirmed` | Strong proof | Under-monetizes silent success; gaming via non-response | Offer as enterprise option |
| Bill confirmed + discounted silence | Aligns with Phase 2 semantics | Slightly more complex SKUs | **Default** |
| Replace seat plan entirely with pure resolution pricing | Simple story | Unpredictable MSP cashflow; still need platform fee | Defer |
| Keep ops-only metering | Already built | Doesn’t match “pay for outcomes” narrative | Insufficient alone |

---

## 4. MSP white-label architecture

### 4.1 Tenant model

```
MSP Hub Team (team_kind=msp)
  ├── Client A (msp_client, msp_parent=Hub)
  ├── Client B (msp_client)
  └── Billing account → Hub owner subscription
```

White-label **does not** create separate ResolveMeQ deployments per MSP in v1. It is **logical multi-tenant branding** on the shared SaaS.

### 4.2 Branding surfaces

| Surface | White-label fields (hub-owned) |
|---------|--------------------------------|
| Web app (client users) | Logo, primary color, product display name, favicon |
| Login / invite emails | From display name + optional custom reply-to (Phase 4 sender identity) |
| Ticket notifications | Same brand pack |
| Public ticket portal (if enabled) | Custom subdomain `client.mspbrand.resolvemeq.net` or custom domain CNAME |
| PDF / invoice | MSP legal name + logo; ResolveMeQ remains processor footnote where required |

**Hard rule:** Platform admin and trust badges still identify ResolveMeQ where legally required (ToS, privacy, security questionnaires).

### 4.3 Domain & auth

1. **Subdomain (v1):** `{msp_slug}.app.resolvemeq.net` serves branded shell; workspace still selected after login.
2. **Custom domain (v2):** CNAME → platform edge; TLS via managed certs; map host → `msp` team.
3. SSO (optional later): MSP IdP for hub staff; client IdP per `msp_client` if sold.

### 4.4 Data isolation

Reuse existing team scoping:

- Client members see only their `msp_client` tickets/KB.
- Hub operators with MSP permissions see cross-client dashboards.
- Connectors / PSA mappings (§Phase 5) attach at hub or client as configured today.
- No cross-client AI RAG leakage: retrieval filters `team_id` (and optional hub-shared KB flag).

### 4.5 Commercial modes

| Mode | End customer sees | Who pays ResolveMeQ |
|------|-------------------|---------------------|
| **Reseller (default)** | MSP brand; no ResolveMeQ checkout | MSP hub subscription + resolution meters |
| **Co-brand** | “Powered by ResolveMeQ” | Same |
| **Direct** (non-MSP) | ResolveMeQ brand | Workspace owner |

Reseller contracts: MSP commits to minimum monthly resolution pool; overage billed to MSP.

### 4.6 Configuration object (design)

`WhiteLabelProfile` (1:1 with MSP hub team):

- `display_name`, `logo_url`, `favicon_url`, `primary_color`
- `custom_domain`, `domain_status`
- `email_from_name`, `support_url`
- `hide_resolvemeq_branding` (bool; requires reseller agreement)
- `resolution_pricebook` overrides (silence weight, credit days)

### 4.7 Risks & mitigations

| Risk | Mitigation |
|------|------------|
| Brand confusion in incidents | Status page + emails retain legal entity line |
| MSP underprices silence-heavy usage | Silence weight + included pool + alerting |
| Custom domain TLS ops burden | Start with subdomains only |
| Client wants direct billing later | Allow “graduate” client to standalone workspace with data export |

---

## 5. Implementation sketch (future phases — not Phase 6)

Ordered delivery when coding is authorized:

1. `BillableResolution` model + materializer from ledger (read-only consumers first).
2. Admin / Billing UI: period usage, credits, “why charged.”
3. Dodo metered component or pack SKU.
4. `WhiteLabelProfile` + subdomain branding in webapp shell.
5. MSP roll-up invoice PDF.
6. Custom domains.

**Acceptance for a later “billing complete” bar:** A pilot MSP can explain every resolution line item from ledger events; a reopen within the credit window automatically removes the charge; silence lines are labeled distinctly from explicit confirms.

---

## 6. Open decisions (product)

1. Default silence weight: **0.5** vs **0** (exclude)?
2. Credit window: **7** vs **14** days?
3. Launch SKU: included pool size for Starter / Pro / MSP?
4. Is `human_closed` after AI assist ever billable (e.g. “AI-assisted” SKU)?
5. Reseller agreement required before `hide_resolvemeq_branding=true`?

---

## 7. Phase 6 exit criteria

- [x] Written design covering billable resolution, confirmation vs silence, reopen/credit, dedupe, metering, invoicing, reconciliation, auditability.
- [x] MSP white-label tenant, branding, domain, isolation, and commercial modes described.
- [x] Alternatives evaluated; defaults recommended.
- [x] **No application code** shipped under Phase 6.

Stop here. Implementation requires an explicit later phase.
