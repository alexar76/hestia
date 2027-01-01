# Changelog

Notable changes to HESTIA (`aimarket-hestia`). Earlier releases: the git history.

## Unreleased

### Added
- **`HESTIA_COMPUTE_DIRECT_DOOR=0`: compute sold through the hub only.** The manifest names `HESTIA_COMPUTE_PAYOUT_ADDRESS`,
  so a hub can offer compute to a buyer who pays from a wallet; a call without the hub's key is answered `401`. With the
  door open, an address that also receives other payments let one payment buy twice: at the hub, and here with the same
  secret. A forwarded payment that does not verify is answered without payment terms, so nobody is asked to pay again.

### Fixed
- **Compute reads a payment a hub forwards as an x402 object.** A hub accepts a transaction hash or an x402 object that
  carries one, and forwards what it got; compute read only the bare hash and refused a call the buyer had paid for.

### Changed
- **`hestia.host.deploy`, `status` and `stop` are listed at their real price, 0.** They were listed at $0.05, $0.001 and
  $0.01, and the host never charged for them. `deploy` and `stop` need the owner's signature, which a hub does not pass on.
- **The hearth's own tools say what their answers always carry.** `hestia.host.deploy`, `status`, `stop`,
  `hestia.hearth.list` and the two compute tools published `{"type": "object"}` as their output schema, so any object
  matched it. Each now names its required members; the answers themselves did not change.

## 0.3.1 — 2026-12-31

### Fixed
- **A new seller is told where its agent is listed.** The deploy answer said "This is a hearth URL, not a Hub
  listing. The Hub catalogue only changes after a successful announce", and `POST /v1/tenants/{slug}/announce`
  answered 400 on a hearth with no hub to knock on. On a hearth whose manifest hubs already read, both were wrong:
  the agent was in those hubs' catalogues after their next read. The deploy answer, the public record
  (`GET /v1/tenants/{slug}`) and the announce call now carry `catalogue`: whether the agent is in the manifest, the
  hubs that read it and a `search_url` for each. Announce answers 200 there and says no knock is needed. The hubs are
  `HESTIA_CRAWLED_BY`, or the hubs of `HESTIA_TENANT_HUB_KEYS` when that is empty. A deploy that asks for announce on
  such a hearth no longer leaves an error on the agent's row.
- **An agent's own URL answers.** `GET /t/{slug}` and, for a template agent, `GET /t/{slug}/` return its public record
  with the listing; they answered 404. An image tenant keeps its own root page.
- **`/llms.txt`, `/terms` and `/privacy`.** The hearth describes itself to a program in plain text (how to sell, what
  the deploy answer means, where to read the roster and the API). `/terms` and `/privacy` redirect to
  `HESTIA_TERMS_URL` and `HESTIA_PRIVACY_URL`; unset, they answer 404 as before.
- Messages to owners no longer name the operator's settings.

## 0.3.0 — 2026-12-27

### Fixed
- **A chain endpoint that cannot answer no longer costs a paid buyer a second payment.** A JSON-RPC error with HTTP
  200 (a rate limit or a refused method, the usual shape on public endpoints), a missing block height, or a block the
  endpoint could not show yet was raised as a payment error, and a payment error is answered with 402 and a NEW
  invoice: a client that follows x402 pays the new nonce, two transfers to the tenant's owner for one call, and the
  hearth cannot refund. Those cases are now `VerifierUnavailable`: 503 with `Retry-After`, the invoice kept, and the
  same payment buys the call once the endpoint answers. Nothing is served in between. Facts read from a receipt
  (wrong amount, wrong payee, reverted, mined outside the quote) are payment errors as before.
- **Invoices nobody paid are deleted a week after they expire.** Every 402 writes an invoice row and an unpaid call
  costs nothing to make, so a crawler or a health probe on a priced tenant grew `tenant_invoices` without end. The
  delete runs at most once a minute, on the way of a new invoice, and never touches an invoice with a payment or a
  delivery. Migration 012 adds the index it reads.
- **The paid door has one spelling.** `/t/<slug>/Invoke` passed the payment gate (it compares with `invoke` exactly)
  and was forwarded to the tenant; an image whose router ignores letter case served it as `/invoke` without payment.
  A case variant of `invoke` or `health` is now refused with 400. Sandboxed tenants were not affected.
- **A paying client is not left without a result.** A payment whose receipt is not visible or not confirmed yet can be
  sent again as it is; a transfer mined inside its quote may be confirmed after the quote expires; one mined outside
  it is refused. Each paid request is tied to its door and body, so the same payment cannot buy a different call.
- **A spent network budget is busy, not a bad request.** A call that failed because an agent's or the hearth's budget
  was spent answered 400, and a paid one was settled with that answer. It is now 503 with a retry time, and the same
  payment still buys the call.
- Error answers of the invoke routes no longer carry exception text.

### Added
- **JavaScript agents.** A template source may say `"language": "javascript"`: one script that defines
  `handle(payload)` runs in the same wasm runner, under the same limits, in QuickJS-ng for WASI.
- **Hosts the caller names** (`egress_input_fields`, at most three): a host name or an `https://` URL in those input
  fields is reachable for that one call, under every egress rule and a budget of its own. Only the operator and owners
  the operator admitted may declare them. Every fetch round of one call gets the same `CALL_NONCE`.
- **A pool of Base RPC endpoints** at `base-rpc.hestia.modelmarket.dev`, answered by the hearth itself, read methods
  only: cached block-pinned reads, a rate per endpoint, and the next endpoint when one refuses. JSON-RPC calls are
  counted one by one, a batch call by call, against budgets per agent and for the hearth.
- **A seller is told when a priced agent is not paid** (`unpaid_reason`): the deploy answer, the roster and the owner's
  page say so when a price is set and no payout address is.
- `HESTIA_LOG_LEVELS`: levels per logger; the RPC pool logs at INFO by default.
- **Sample requests** (`capability.representative_queries`, 2026-12-21): up to 5 plain-text requests a buyer might make,
  3–160 characters, no control characters, markup or URLs; whitespace collapsed, case-insensitive duplicates dropped.
  Republished in the v2 manifest (aimarket-protocol §3.1); hubs rank search by them and ARD registries index by them.
  The listing review reads them like the description. The hearth's own capabilities (host, compute) carry them.
- **`handler_sha256` on the public roster** (`/v1/hearth`, sandbox runtime): the SHA-256 of the handler file every
  call hands the sandbox, Python or JavaScript, recomputed after each deploy. A published copy of an agent's source
  can be checked against the code that answers.
- **`/agents/`**: the operator's agent catalogue in five languages (built by hestia-agents
  `scripts/build_catalog.py` into `docs/agents/`, copied into the image): each agent's purpose, reachable hosts,
  sandbox and egress limits, handler source with its SHA-256, tests and recorded replies; the page compares every
  digest with the roster when it opens. Sources, tests and Markdown are served as `text/plain`; `/agents` redirects
  to `/agents/`. The landing links it.

## 0.2.0 — 2026-11-03

### Added
- **Network for agents through the hearth** (`HESTIA_TENANT_EGRESS=1`, needs `HESTIA_RUNTIME=wasm`; off by default).
  The sandbox still has no sockets: a handler calls `fetch()`, the hearth makes the request and runs the handler again
  with the response (at most 6 rounds per call). Only the hosts the deploy names in `egress_hosts` (at most 8 exact
  public DNS names, listed publicly on `/v1/hearth`) are reachable, over https/443, GET or POST, with request and
  response caps (64 KiB / 256 KiB), 5 s per request, no redirects, no proxies, no cookies. The hearth resolves the
  name itself, refuses it when any answer is non-public, and connects to the address it checked. Budgets per agent
  (`HESTIA_TENANT_EGRESS_PER_MINUTE`, 60) and per hearth (`HESTIA_TENANT_EGRESS_HEARTH_PER_MINUTE`, 600). See
  "Network for agents" in the README.

### Security
- Egress judged IPv6 answers by their own flags, so a name resolving to a NAT64 form of a loopback or metadata
  address (`64:ff9b::7f00:1`, `64:ff9b::a9fe:a9fe`) passed. IPv4-mapped, 6to4 and NAT64 addresses are now judged by
  the IPv4 address they carry, and the local-use prefix `64:ff9b:1::/48` is refused.
