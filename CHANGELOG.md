# Changelog

## 0.1.9 (2026-11-29)

v0.1.9: a security hardening release. Runtime behavior changes; read
"Changes you may notice" before upgrading, and restart the server and any
scheduled keepalive afterwards.

- Version 0.1.9.
- Dependencies: `certifi>=2026.10.19` is now a direct dependency, so
  installing this release also upgrades an older CA bundle. The lock moves
  certifi to 2026.11.20, opentelemetry-api to 1.45.2 and PyJWT to 2.15.1
  (PYSEC-2026-4320, CVE-2026-114603, CVE-2026-126360, PYSEC-2026-4141,
  PYSEC-2026-4183). From a clone, pull and run `uv sync`.
- Network: the API transport connects to its configured host directly and
  uses the certifi CA bundle to verify HTTPS peers. It does not use proxy
  settings (`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, system proxy
  settings), the `SSL_CERT_FILE` and `SSL_CERT_DIR` variables, or
  `SSLKEYLOGFILE`. Both CLIs separately check whether these settings are
  present and print one warning line naming them.
- Text in results: in JSON results, a free-text value (names, memos,
  notes, descriptions, file names, emails, invoice, PO and check numbers)
  keeps its first 5,000 code points, and disallowed code points come back
  as visible text (`\u202e`, `\U000e0041`). The object holding a cut
  value lists it in `truncated_fields`; the result counts cut values in
  `truncated_field_count` and escapes in `escaped_characters`. These keys
  appear only when something changed. This filter never changes ids,
  amounts, dates, enums, links or keys: a result with such a value
  containing a disallowed code point, or longer than 1,000 code points,
  fails with a fixed error naming the field. Grouping, joins and searches
  use the original text. PDFs stay verbatim.
- Numbers: JSON reals still come back as floats, so a real with more
  significant digits than a float holds comes back as the nearest float.
  `reportable_totals` reads the exact source amounts, rounds each one half
  up to cents and keeps every sum exact; its `threshold` argument is
  already a float when the server receives it and is then rounded to
  cents.
- `--env-file` applies token bindings (`MERCURY_TOKEN_*`) and the
  optional registry path (`MERCURY_ENTITIES_FILE`), reads values
  literally, keeps `PYTHON_DOTENV_DISABLED` (`1`, `true`, `t`, `yes` or `y`
  in any case turns the file off; `0` leaves it on), and ignores every
  other key with a warning. On POSIX both CLIs warn when the file has group
  or other permission bits, or when another user owns it. A token binding
  that cannot be applied leaves every entity using that variable without a
  token; other parsed token bindings still apply.
- Tokens: after surrounding whitespace is trimmed, a token with a space, a
  control character or a non-ASCII character gets a startup warning, which
  takes the place of the prefix warning, and a fixed per-entity error
  naming its environment variable, and is never sent. The keepalive visits
  each entity in order; an unusable token or a client that cannot be set up
  gives a FAIL line for that entity only, and with no token at all it
  still prints one aggregate line.
- Errors: an entity whose client cannot be set up gets a fixed tool error;
  any status outside 2xx is an error, redirects included (they are still
  not followed): a 307 that reaches the client names 307 in the tool error
  and in the keepalive line. JSON nested too deeply to parse, or holding
  NaN, Infinity, a real number beyond the float range or one beyond the
  exact-decimal limits, is a fixed error raised before any row is
  classified; nesting too deep for a later step of the same call has its
  own fixed error. A declared length above a cap is refused without quoting
  it; `Retry-After` is clamped to 0 to 60 seconds, with NaN on the normal
  backoff; `reportable_totals` treats a non-string `kind` or `status`, and
  a quoted amount that is not a finite number, as missing, and withholds
  the report when a status key cannot be returned unchanged or two
  different statuses would share one `excluded_summary` key. A webhook URL
  that cannot be encoded gives a null fingerprint.
- Reports: payments without a counterparty id or usable name stay
  separate. Distinct id groups with the same normalized source name can
  be flagged together, including a genuine name spelled
  `(unknown counterparty)`. A recipient and an attachment link through a
  matching non-empty string id. Duplicate rows compare JSON types and
  exact numeric values. Computed totals preserve source cents. When an
  existing numeric output cannot carry a computed total in cents, the
  entire report is withheld. A copied numeric amount on an unclassified
  row must also keep its source value or the report is withheld. The
  reference report fixtures keep their values and order.
- Docs: README gains "Agentic clients" (keeping tokens away from agents
  that have shell, file or web tools) and a reminder beside each client
  example. The security model, `.env.example`, docs/tools.md,
  docs/keepalive.md and `server.json` match the code.
- Changes you may notice:
  - A network that needs a proxy or a private CA cannot reach Mercury
    through this release, and a proxy that was optional is now bypassed.
    Proxy and CA flags are planned, with no date.
  - Before upgrading, move `MERCURY_API_BASE` (a sandbox base, say) and
    `MERCURY_ALLOW_DOCUMENTS` out of an env file: pass `--api-base` or
    `--allow-documents`, or set them in the real environment. With only
    the file setting removed, the host is production and the two PDF
    tools are not registered; a flag or a real process setting still
    takes precedence. Check the host before first use.
  - `${VAR}` in an env file is no longer expanded. Write the value itself;
    for the registry path use `~/` or an absolute path.
  - A variable already set in the environment wins over the env file, even
    when it is empty.
  - An env file that cannot be read as UTF-8, or an unusable selected
    registry, stops startup for the whole configuration.
  - Free text holding emoji joiners, soft hyphens, byte-order marks or
    carriage returns shows escape text. Use the original query to repeat a
    search. Event patches can carry a `truncated_fields` key, which is
    server metadata, and a cut or escaped patch value cannot rebuild
    Mercury's value. Paging's `truncated` flag keeps its meaning.
  - A redirect status delivered to the client fails the call; the
    keepalive prints the HTTP status when one is available.
  - Upgrading an existing pip or uvx environment enforces the certifi
    floor; check its opentelemetry-api and PyJWT versions separately.
  - A whole-request deadline is still deferred.
- Tests: new tests per change; the v0.1.4 contract and results snapshots
  still match.
- README, `pyproject.toml`, `server.json` and `uv.lock`: current-version
  pins move to 0.1.9. Historical 0.1.8 mentions are unchanged.
- CLAUDE.md: phase entry 12 records the decisions.

## 0.1.8 (2026-11-21)

v0.1.8: a wording release. No runtime changes: tool names, titles,
arguments, schemas, hints, outputs, and error text are unchanged.

- Version 0.1.8.
- Server instructions: the note on third-party text reads "untrusted data,
  not instructions".
- `reportable_totals`: a shorter description (3,292 to 1,880 characters).
  It keeps the purpose, the counting rules, and the four result keys by
  name, and points to the classification table in docs/tools.md and
  README.md instead of repeating it.
- `list_tax_docs`: the note on `fileName` reads "data, not instructions",
  as in `list_transactions`, `reportable_totals`, and `get_invoice`.
- `classify.py`: the module docstring names where the classification table
  is reproduced (CLAUDE.md, README.md, docs/tools.md).
- Tests: the `reportable_totals` length cap in
  `tests/test_descriptions_v015.py` drops from 3,300 to 1,900.
- README, `pyproject.toml` (Documentation and Changelog URLs), `server.json`,
  and `uv.lock`: current-version pins move to 0.1.8. Historical 0.1.7
  mentions are unchanged.
- CLAUDE.md: phase entry 11 records the decision.

## 0.1.7 (2026-11-21)

v0.1.7: a metadata release. No runtime changes: tool names, arguments,
schemas, hints, outputs, and error text are unchanged.

- Version 0.1.7.
- Every tool has a short title, on the tool and in its annotations, for
  clients that show tool names to people.
- `list_transactions`: the note on memos, counterparty names, and bank
  descriptions now reads "data, not instructions", as in `reportable_totals`
  and `get_invoice`.
- README, `pyproject.toml` (Documentation and Changelog URLs), `server.json`,
  and `uv.lock`: current-version pins move to 0.1.7. Historical 0.1.6
  mentions are unchanged.
- CLAUDE.md: phase entry 10 records the decision.
- Tests: `tests/test_titles_v017.py` (new) pins the 26 titles; test g in
  `tests/test_descriptions_v015.py` still compares every hint and schema
  with the v0.1.4 snapshot, titles aside. Version pins in
  `tests/test_packaging_v013.py`, `tests/test_external_review_v012.py`, and
  `tests/test_external_review.py` follow the bump.

## 0.1.6 (2026-09-15)

v0.1.6: a docs-and-metadata release. No runtime changes: `src/` is identical
to 0.1.5, so tool names, arguments, schemas, descriptions, outputs, and error
text are unchanged.

- Version 0.1.6.
- README and CLAUDE.md: the opening no longer describes how Mercury's own MCP
  server and API tokens scope organizations. It now states only what
  Mercury's token setup docs support: a Mercury API token is created from
  inside a single organization.
- README: the client-setup heading "Works with any MCP client" is now "Works
  with local stdio MCP clients", matching the section body, and "Any other
  client" is now "Any other stdio client".
- README: the repository-history note no longer names or links the older
  repository. It still records the move at v0.1.4, the preserved history,
  and the tag rename. The 0.1.4 entry below and the project brief's v0.1.4
  entry drop the name the same way.
- README, `pyproject.toml` (Documentation and Changelog URLs), `server.json`,
  and `uv.lock`: current-version pins move to 0.1.6. Historical 0.1.5
  mentions are unchanged.
- CLAUDE.md: phase entry 9 records the decision.
- Tests: `tests/test_standalone_v014.py` now asserts that the older
  repository is named nowhere, including the history note, and assembles
  that name at runtime so the literal is absent from shipped files;
  `tests/test_external_review_v011.py` pins the new heading;
  `tests/test_claims_v016.py` (new) asserts that README.md and CLAUDE.md make
  no claim about how Mercury's MCP server scopes organizations and keep the
  token sentence. Version pins in `tests/test_packaging_v013.py`,
  `tests/test_external_review_v012.py`, and `tests/test_external_review.py`
  follow the bump.

## 0.1.5 (2026-09-14)

v0.1.5 — tool descriptions gained usage guidance naming sibling tools and
parameter semantics. No runtime changes: tool names, arguments, types,
defaults, bounds, schema metadata, annotations, outputs, and error text are
identical to 0.1.4, and the server and keepalive logic is unchanged.

- Version 0.1.5.
- `src/mercury_multiorg_mcp/server.py`: every tool docstring now carries a
  "Use this ..." sentence naming at least one sibling tool and the condition
  that routes to it, plus the parameter facts the input schema cannot hold
  (which field a date filters on, what an unknown enum value does, when a
  filter forces a full walk, how `limit` interacts with a filter, where an id
  comes from). Behaviour sentences state only what the code proves: full-list
  tools walk every page, `list_credit_accounts` and `list_invoice_attachments`
  are unpaginated, and `list_entities` and `server_info` make no Mercury
  request. Masking and untrusted-text sentences are unchanged. Two
  `Field(description=...)` strings gained a missing id source: `list_cards`
  `account_id` (from `list_accounts`) and `get_card` `card_id` (also a
  non-null `cardId` on a `list_transactions` row); the shared `entity`
  description now says to pass the exact `entity` key from `list_entities`,
  not its `display_name`. A default-tool description names a document tool
  only followed by "(when enabled)". Descriptions were then tightened and
  qualified: repeated arity and value lists the schema already carries were
  removed, and the claims about `categoryData` presence, request counts,
  deleted customers, dashboard dates, and the invoice PDF slug fallback
  state only what the code and Mercury's docs support.
- `docs/tools.md`: a "Choosing a tool" table with one row per tool (all 26)
  matching the usage sentences, plus per-tool notes for the unpaginated and
  no-request tools and for `list_cards` `account_id`.
- README, `pyproject.toml` (Documentation and Changelog URLs), `server.json`,
  and `uv.lock`: current-version pins move to 0.1.5. Historical 0.1.4
  mentions (this changelog's 0.1.4 entry, the README repository-history note,
  the project brief's v0.1.4 entry) are unchanged.
- CLAUDE.md: phase entry 8 records the decision.
- Tests: `tests/test_descriptions_v015.py` (new) pins, over both the 24-tool
  and 26-tool servers, that every description has a usage sentence naming a
  registered sibling, that every tool name mentioned is registered (a
  document tool only with "(when enabled)" on the 24-tool server), that no AI
  model or client vendor name appears in any description, Field description,
  or the server instructions, that the required phrases stay, that the length
  budget holds, that every `*_id` argument names its source tool, that the
  docs "Choosing a tool" table lists each tool once, that no description or
  docs row claims `categoryData` is always present, that no description,
  Field description, or docs sentence makes a bare request-count claim, and
  that names, annotations, description-stripped input schemas, and live tool
  results are equal to the committed 0.1.4 snapshots
  (`tests/fixtures/tool_contract_v014.json`,
  `tests/fixtures/tool_results_v014.json`). Version pins in
  `tests/test_packaging_v013.py`, `tests/test_external_review_v012.py`, and
  `tests/test_external_review.py` follow the bump.

## 0.1.4 (2026-09-13)

v0.1.4 — moved to a dedicated repository (https://github.com/dkaleganov/mercury-multiorg-mcp) with full history; metadata, links and docs only; no runtime changes

Server and keepalive code are identical to 0.1.3.

- Version 0.1.4.
- Tag rename for earlier releases: 0.1.0 through 0.1.3 were tagged
  `mercury-v0.1.0` … `mercury-v0.1.3` in the monorepo this package came from
  and are tagged `v0.1.0` … `v0.1.3` here. The history was rewritten to
  this repository's layout, so commit SHAs differ from the monorepo's; pin
  SHAs from this repository. The entries below keep the tag names as they
  were released. Release tags are `vX.Y.Z` from now on.
- `pyproject.toml` `[project.urls]`: Homepage, Source, and Issues point at
  this repository; Documentation and Changelog at tag `v0.1.4`.
- `server.json`: version 0.1.4; `repository` is this repository, with no
  `subfolder`.
- README: every repository link at tag `v0.1.4`; install and every client
  snippet use `mercury-multiorg-mcp@0.1.4`; the clone and pinned-commit
  forms use this repository with no `#subdirectory=`; the hygiene note no
  longer refers to the monorepo, and a repository-history note records the
  move and the tag rename.
- docs/keepalive.md: the pinned-commit install uses this repository.
- CLAUDE.md and AGENTS.md: standalone-repository framing, a decision note
  for the move, and gitleaks run from this repository's root.
- `.gitleaks.toml` at the repository root, identical to the monorepo's
  (default rules plus the `mercury-api-token` rule).
- Tests: version, URL, and snippet pins follow the new links; no test reads
  a file outside this repository; the gitleaks self-tests use
  `./.gitleaks.toml` and run instead of skipping;
  `tests/test_standalone_v014.py` asserts that README.md, docs/,
  `pyproject.toml`, and `server.json` name the monorepo only inside the
  README repository-history note.

## 0.1.3 (2026-09-13)

v0.1.3 — packaging for PyPI and the official MCP Registry (no runtime
changes). Server and keepalive code are identical to 0.1.2.

- Version 0.1.3.
- `pyproject.toml`: the description now starts with "Unofficial";
  `[project.urls]` adds Documentation (`docs/tools.md`) and Changelog
  (`CHANGELOG.md`), both at tag `mercury-v0.1.3`, and Issues. License,
  classifiers, and authors are unchanged.
- README: the MCP Registry ownership marker (an `mcp-name` HTML comment,
  read by the registry from the PyPI long description) and the disclaimer
  "Unofficial. Not affiliated with or endorsed by Mercury." near the top.
- README links: PyPI renders the README out of context, so every relative
  link (`CHANGELOG.md`, `docs/tools.md`, `docs/keepalive.md`) is now an
  absolute GitHub URL at tag `mercury-v0.1.3`; the `CLAUDE.md` link moves
  from `main` to the tag; `entities.example.yaml`, `.env.example`, and
  `LICENSE` are linked the same way.
- Install: PyPI is the primary install, `uvx mercury-multiorg-mcp@0.1.3`.
  Every client snippet (Claude Code, Claude Desktop, Codex CLI, Cursor /
  Windsurf legacy Cascade, VS Code with `servers` and `"type": "stdio"`,
  Gemini CLI) uses it. The clone and git+SHA forms move to a "From source /
  pinned commit" subsection. The keepalive example uses
  `uvx --from 'mercury-multiorg-mcp==0.1.3' mercury-multiorg-mcp-keepalive`.
- `server.json` for the official MCP Registry (schema `2025-12-11`): PyPI
  package, `uvx` runtime hint, stdio transport, repository subfolder,
  `--entities` (required) and `--env-file` arguments, the optional
  `MERCURY_ENTITIES_FILE`, `MERCURY_API_BASE`, and
  `MERCURY_ALLOW_DOCUMENTS` variables, and one secret, not-required token
  example whose description gives the naming rule (token variable names are
  defined by your registry). Tracked in git; not shipped in the sdist or
  wheel.
- Tests: `tests/test_packaging_v013.py` pins the marker (exactly once), the
  absence of relative links in README.md, tag-pinned repository links, the
  pinned PyPI form in every client snippet (each parsed as JSON or TOML),
  and `server.json` name, version, and package identifier/version against
  `pyproject.toml`. The version and snippet pins in earlier review tests
  follow the new text.

## 0.1.2 (2026-09-13)

Documentation accuracy and schema metadata, from the third external review
(published-tag validation of `mercury-v0.1.1`; no runtime changes). The
review found the runtime client-neutral and B1-B8 closed on the tag; what
remained was claim wording and machine-readable argument schemas.

### Documentation corrections (reviewer wording applied)

- README security model: the tool-error row now says upstream HTTP-status
  errors contain the status, a masked endpoint label and a fixed hint,
  validation and configuration errors use their own actionable formats,
  and resolved known-token values of at least eight characters are
  scrubbed.
- Compression and caps: JSON/PDF reads reject nonidentity encoding before
  reading, keepalive closes bodies unread, and the limits are stated as
  10 MiB (10,485,760 bytes) for PDF and 32 MiB (33,554,432 bytes) for JSON.
- Pagination completeness: walks stop at the requested limit or API end;
  missing/wrong `page` objects fail; optional terminal `nextPage` may be
  absent or null; exact duplicate ids are dropped and counted; conflicting
  contents fail; a page with no fresh usable rows while more are
  advertised fails.
- Hygiene: both deliberate exceptions are stated (the maintainer's name in
  package metadata and the monorepo README; the public routing-number
  fixture replaced in the next commit, absent from tagged trees but present
  in their ancestry) and the scan claim is scoped to "this release passed
  a full-history gitleaks scan".
- Client compatibility: scoped to clients that support local stdio servers
  and the negotiated protocol version, on a host that can read the private
  files; the example `.mcp.json` is described as a discovery configuration
  that other clients may also read; Claude Desktop wording no longer
  asserts placeholder behaviour; a separate VS Code section uses the
  `servers` root and `"type": "stdio"`; Cursor and Windsurf legacy Cascade
  file locations; Gemini CLI discovery paths.
- Tool inventory: `count` and `truncated` are scoped to the seven tools
  with a `limit` argument; unwindowed transactions, statements, treasury
  transactions, and events are described as Mercury API `desc` order, with
  local sorting only for windowed treasury (`canonicalDay`) and events
  (`occurredAt`); `duplicates_dropped` appears in every returned-field
  inventory, including the two tax-doc counters and the transaction and
  recipient counters under `reportable_totals.totals`.
- 1099 threshold: the default is for nonemployee services and certain MISC
  payments; supply the applicable category/year threshold.
- PDF envelope: the MIME/header/EOF checks validate the envelope only; a
  passing document may still be malformed or incomplete internally.
- Keepalive: the token inactivity clock is named separately from
  unused-permission expiry; one logical ping per token-bearing entity with
  bounded retries; one aggregate failure line when no tokens exist.
- Entity rule everywhere (server instructions, README, docs/tools.md,
  CLAUDE.md, AGENTS.md): every tool that accesses Mercury requires an
  explicit `entity` and identifies it in its successful result;
  `list_entities` and `server_info` require no entity argument.
- AGENTS.md links the build brief by its public GitHub URL (the filename is
  historical); the `reportable_totals` docstring points to the
  classification table in docs/tools.md and README.md, and docs/tools.md
  now carries that table.
- The 0.1.1 re-validation entry miscounted the previous findings: it was
  two new majors and six minors.

### Schema metadata (no change to accepted values)

- JSON-Schema `enum` published for `list_cards.status`,
  `list_invoices.status`, `list_treasury_statements.document_type`, and
  `list_events.resource_type`, re-verified against the live reference
  pages; `format: date` on the arguments that accept exactly YYYY-MM-DD
  (`list_statements`, `list_treasury_transactions`, `list_invoices`
  `start`/`end`). Both are attached with `json_schema_extra`, so the
  server keeps passing values through as before (invoice status stays
  case-insensitive; `list_transactions` `start`/`end` and `list_events`
  `since`, which also accept ISO 8601 timestamps, carry no format hint).

## 0.1.1 (2026-09-13)

Fixes from an independent external review of 0.1.0 (six majors, four
minors, plus threat-model hardening). No new endpoints; the tool surface
shrinks by two tools unless `--allow-documents` is passed.

### Majors

- **Tool-error boundary (M1).** Every tool error is now fixed text: an HTTP
  status, an endpoint label with ids replaced by `{id}`, and a hint from a
  table. Upstream response bodies are never read on an error status, header
  values (including `Content-Type`) and httpx exception reprs are never
  quoted, and caller-supplied ids and other arguments are never echoed
  ("invalid id format"). Every message is scrubbed for the entity's own
  token value at the boundary, independent of the logging filter.
- **Webhook receiver URLs (M2).** `list_webhooks` no longer returns `url`
  or `path_fingerprint`: the hostname itself can be the capability. It
  returns `url_fingerprint` (first 8 hex chars of sha256 of the full URL)
  with id, status, `enabled`, event types, filter paths, and timestamps.
- **Documents are opt-in (M3).** `get_statement_pdf` and `get_invoice_pdf`
  are registered only with `--allow-documents` or
  `MERCURY_ALLOW_DOCUMENTS=1` (24 tools by default, 26 with the flag);
  `server_info` reports `documents_enabled` and the PDF metadata block
  carries `redacted: false`. A download must arrive as `application/pdf`
  or `application/octet-stream`, start with `%PDF-`, and carry a `%%EOF`
  marker in its last 2 KB; anything else is a clean error without echo.
- **Byte caps on wire bytes (M4).** Every request sends
  `Accept-Encoding: identity`; a response with any other
  `Content-Encoding` is refused before its body is read; the 10 MB PDF cap
  and a new 32 MB JSON cap are enforced on raw wire bytes while streaming.
  A 32 KB gzip body that expanded to 32 MB (peaking near 81 MB) is now
  rejected on the header alone.
- **Windowed feeds walk in full (M5).** `since` on `list_events` and
  `start`/`end` on `list_treasury_transactions` no longer early-stop on
  the first out-of-window row. The whole bounded feed is walked, filtered,
  and sorted newest first before `limit` applies, so `truncated` is exact.
  `order_verified` is gone.
- **Stalled pagination fails loudly (M6).** In every cursor walk, a page
  that contributes no fresh rows, yields no usable cursor, or does not
  advance the cursor while the API still advertises more raises
  `IncompletePaginationError` (a `MercuryAPIError`). `reportable_totals`
  can no longer return a total built on a stalled walk.

### Minors

- **Allowlists at every level (m1).** Projection is recursive with explicit
  sub-allowlists for the eleven nested shapes (transaction merchant,
  category data, currency exchange info; organization DBAs; treasury net
  returns, dividends, and transaction details; card spend limit, budgets,
  merchant lock; invoice line items) and for event patches. Unknown nested
  keys are dropped; a canary test plants them and asserts none survive.
- **Threshold validation (m2).** `reportable_totals` rejects a non-finite,
  negative, or > 1,000,000,000 threshold with a fixed error; an
  unrepresentable value is never coerced to zero.
- **History note (m3).** The README hygiene statement records that the
  first Phase 1 commit's fixtures used a real, public ABA routing number as
  sample data (replaced in the next commit; no history rewrite).
- **Startup errors (m4).** A registry with a non-string top-level key, a
  non-mapping entry, an unreadable or non-UTF-8 file, or a bad `--env-file`
  exits 2 with one line on stderr for both CLIs; the redacting exception
  hooks are installed before the registry loads.

### Hardening

- `token_env` must match `^MERCURY_TOKEN_[A-Z0-9_]+$`; a registry cannot
  name an arbitrary environment variable.
- `--api-base` / `MERCURY_API_BASE` is restricted to
  `https://api.mercury.com`, `https://api-sandbox.mercury.com`, and
  loopback unless `--allow-custom-api-base` is passed on the command line
  (server and keepalive).
- Both CLIs warn at startup, per entity, when a configured token does not
  carry the documented `secret-token:` prefix (last four characters only).
- The README links to CLAUDE.md on GitHub (the sdist does not ship it).

### Docs

README security model rewritten around four classes of output
(structured fields, tool errors, free-text fields, documents);
docs/tools.md updated for every changed tool; CLAUDE.md brief updated.

### Re-validation fixes (second commit, same version)

The reviewer re-validated the first 0.1.1 commit: eight of ten findings
closed, two partial (M1, m1), two new majors and six minors (B1-B8, all
listed below), and several documentation corrections. All addressed before
release:

- **B1 (regression, major).** A missing or non-object `page`, or a
  `nextPage` that is neither null nor an id, is `malformed pagination
  metadata` (an `IncompletePaginationError`), never "the last page".
  Terminal null cursors and empty final pages still complete normally.
- **B2 (major).** Rows are deduplicated as each one is accepted, so a row
  repeated inside a single page is dropped once (it was counted twice);
  exact duplicates are counted in `duplicates_dropped` on every paginated
  result and in `reportable_totals.totals` (with
  `recipient_duplicates_dropped`); the same id with different content is a
  `conflicting duplicate rows` error.
- **B3 (M1 partial).** The server subclasses the SDK's `MCPServer` and
  overrides its public `call_tool` so an argument-validation failure is
  rendered as field path and expected type only (`year: expected an
  integer (int_parsing)`); the SDK's own text, which quoted the caller's
  value (including a pasted token), never reaches the client. A test pins
  the SDK behaviour this relies on. A non-identifier tool name is no
  longer echoed in "Unknown tool".
- **B4 (m1 partial).** Derived outputs are scalar-projected: `list_tax_docs`
  joins names and statuses from projected recipient objects,
  `reportable_totals.display_name` uses the recipient name only when it is
  a string, `unclassified` rows and sample transaction ids null any value
  that arrives as an object or array.
- **B5.** A negative treasury `cursor` is rejected (schema minimum 0); zero
  and decreasing non-negative cursors still work.
- **B6.** `token_env` and entity keys are validated with `fullmatch`, so a
  trailing newline is rejected.
- **B7.** A malformed registry YAML is one stderr line with the parser's
  problem and line/column, exit 2, on both CLIs; no source snippet.
- **B8.** The PDF envelope check ignores trailing PDF whitespace before
  looking for `%%EOF` in the last 2 KiB and is documented as an envelope
  check, not parsing; the bytes are returned as received.
- **Docs.** Unwindowed events and treasury results are the API's `desc`
  order, chronological order is guaranteed only for windowed calls; the
  caller's invoice id appears in `get_invoice_pdf` success metadata and
  URI (only the slug stays internal); the monorepo README qualifies the
  masking claim for opt-in PDFs; the routing-number fixture was replaced
  in the next commit; literal known-token scrubbing applies to values of
  8+ characters.
- **Vendor neutrality.** README gains "Works with any MCP client" with
  configuration for Claude Code, Claude Desktop, Codex CLI, Cursor /
  Windsurf / VS Code, Gemini CLI, and any stdio MCP client; `AGENTS.md`
  at the package root points to `CLAUDE.md` as the build brief; server
  instructions and tool descriptions are client-neutral.

## 0.1.0 (2026-09-12)

Initial release: Phases 1-4 (core, 1099 cross-check, holistic read
surface, release pass). See the tag `mercury-v0.1.0`.
