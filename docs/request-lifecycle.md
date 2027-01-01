# Request Lifecycle

All Telegram routing is assembled in `build_dispatcher` in
[`telegram_bot.py`](../src/honeybuy_tg/telegram_bot.py). Every dispatcher
gets fresh routers and provides a `TelegramContext` to handlers through the
`honeybuy` workflow data key. All commands precede `F.voice`, then `F.text`.
Typed callbacks including inline capture precede the invalid-button fallback.
Dispatcher-level inner middleware records metrics once per matched message
or callback, including requests rejected by access middleware.

## Concurrent Updates

Each dispatcher serializes messages, chat callbacks and bot membership updates
by chat ID across all senders. The outer middleware uses aiogram’s event chat.
Updates without a chat, including inline queries, bypass that lock.

For inline confirmations the handler resolves a live requester-bound intent,
acknowledges the callback and then takes the destination chat’s lock. Both
access checks, normalization and atomic apply run under that lock. The card
edit runs after release. Idle locks are reclaimed when no holder or waiter
remains. This coordination is local to one dispatcher.

## Access Control

The configured owner is identified by a matching `OWNER_USER_ID` or a
case-insensitive `OWNER_USERNAME`. If both are configured, either match is
accepted. `ALLOWED_USER_IDS` adds people who may use the bot in private chats.
Group authorization is stored by `chat_id`.

| Context | Who can use ordinary stateful features? | Result |
| --- | --- | --- |
| Private chat | Owner or a user in `ALLOWED_USER_IDS` | Uses that private chat's list |
| Authorized group | Any group member represented by `from_user` | All members share the group's list |
| Unauthorized group | Nobody until the owner runs `/authorize` | Owner receives an authorization hint; other requests are ignored |
| Bot added to a chat | Addition must be performed by the owner | The bot leaves when the actor is not the owner |

After filters match, `AccessMiddleware` checks chat access by default for
messages and callbacks. Handler flags select the exceptions and owner checks.

- `/whoami` is public so an operator can discover IDs. The malformed-button
  fallback is also public and only acknowledges the invalid request.
- `/authorize` checks the owner before the chat has been authorized.
- `/clear`, `/text_parse_mode` and their buttons require the owner first, then
  chat access. Confirmation handlers also check the stored requester.
- Inline capture checks its stored destination separately. Inline queries
  and bot membership updates have their own handlers and access rules.

For the generic text route, `prepare_text` runs inside metrics and before
access checks. It quietly drops irrelevant chatter and can return a public
voice reanalysis hint when there is no voice to process. Both a real voice
reply and a direct voice message require chat access before downloading audio.

Authorization is evaluated before list or recipe state is read or mutated. For
tenant-scoped service and storage operations, the tenant key is the Telegram
`chat_id`; category and identity caches are the intentional global exception.

## Cross-Chat Inline Capture

Inline capture lets an eligible user type one item after the bot username in
any Telegram chat, choose a Honeybuy destination, send a generic card, and add
the item only by tapping its explicit confirmation button.

| Stage | Implemented behavior and boundary |
| --- | --- |
| Query validation | Collapse surrounding and repeated whitespace. A blank query or raw/clean query longer than 256 characters returns no results and creates no state. The complete query is one literal item; recipe and shopping parsers are not called and words such as `and` or `и` are not split. |
| Private candidate | Offer `Add to my Honeybuy list` only when the requester currently matches the owner or `ALLOWED_USER_IDS`. The destination is the requester's numeric user ID, not the chat displaying the inline query. When allowed, this is the first result and consumes one of the 50 total result slots. |
| Group candidates | Consider only the first 50 stored authorized groups in stable title/ID order; groups later in that order are not capability-checked or offered even when earlier candidates are ineligible. Stop checking the prefix earlier once the combined picker reaches 50 results. For each considered group, first require the bot's current Telegram status to be administrator, then require the requester to be creator, administrator, member, or a restricted user whose membership flag is true. Failed Telegram lookups exclude the group. |
| Intent batch | Offer no more than 50 destinations in total. An allowed private destination is first, so it can be accompanied by at most 49 groups. Generate a separate opaque token per offered destination and create the complete five-minute intent batch atomically. Persistence caps pending intents at 100 per requester and trims older ones when necessary. A batch failure returns no results and leaves no partial new batch. |
| Picker response | Return personal results with `cache_time=0`. Destination titles are picker metadata only. The sent card contains the literal item and a generic `Confirm add` button, but no destination name, chat ID, or existing list contents. |
| Selection | Sending a result and receiving an optional `chosen_inline_result` update do not mutate a list. There is no chosen-result handler that applies an item. |
| Explicit callback | Require a syntactically valid opaque token, the original requester, and a callback for an inline message rather than an ordinary chat message. Ignore `chat_instance` and visible card text for destination selection. Unknown, expired, wrong-requester, and replayed tokens cannot apply. |
| Initial capability gate | Before normalization, check current private authorization or, for a group, stored authorization, bot administrator status, and requester membership. A failed check leaves an otherwise live intent retryable until it expires. |
| Normalize and final gate | Normalize the single literal item through the ordinary item-identity service. Immediately afterward, repeat the same private/group capability check; loss of access during asynchronous normalization prevents application and leaves an otherwise live intent retryable. |
| Atomic apply | After the final capability gate, take a fresh time and start one storage transaction that rereads the live intent, rechecks its expiry and target, marks it applied, redacts `item_text`, and inserts the shopping item. Expiry during normalization therefore prevents insertion; insert failure rolls back the claim and redaction. |
| Post-commit response | Record an `add`/`inline_capture` shopping metric and edit the inline card to generic success text after the database commit. If that Telegram edit fails, the item stays committed and the applied token still prevents replay. |

This flow does not use `pending_confirmations`, which remains the chat-scoped
store for ambiguous voice and recipe-overwrite callbacks. Inline capture has no
trusted source-chat identity: the expiring intent, requester ID, and current
destination checks carry the authority.

## Direct Shopping Commands

A normal command follows this path:

```mermaid
sequenceDiagram
    participant T as Telegram
    participant H as aiogram handler
    participant A as access check
    participant S as ShoppingListService
    participant DB as Storage / SQLite

    T->>H: command update
    H->>A: require_allowed(message)
    A-->>H: allowed
    H->>S: domain operation(chat_id, user_id, input)
    S->>DB: read or write
    DB-->>S: domain model(s)
    S-->>H: result
    H->>T: answer or edit message
    H->>DB: save response context when applicable
```

Important details:

- `/add milk` treats the entire argument after the command as one item. It does
  not split commas or the word `and`; multi-item splitting belongs to natural
  text and voice parsing.
- Add creates a new active row. It does not synchronously enforce an
  active-item uniqueness constraint.
- Remove and bought-by-name operations resolve every name against the active
  rows in the chat before writing. They accept normalized equality or a shared
  canonical identity. A partial name alone is insufficient. If any name fails,
  the bot asks for exact names without recording an item result. Otherwise,
  it updates each matching ID once in request order.
- ID-based button and reply actions update only a row that is still `active`.
  Repeating the same action therefore returns no updated item.
- Item result messages are saved in `bot_messages` with their row IDs. That is
  what later makes `this`, `это`, and undo replies resolvable.

## Natural Text

The effective parse mode is the chat override from `chat_settings`, or the
`TEXT_PARSE_MODE` environment default:

- `off` ignores all non-command text.
- `mention` parses text containing the bot's username and removes the mention.
- `all` parses every non-command text message.

If a mention-only message replies to an ordinary text message, the replied text
becomes the command source. The bot adds an eyes reaction to handled source and
command messages when Telegram permits it; reaction failure is logged but does
not cancel the action.

Once text passes the gate, processing order is significant:

1. Try deterministic recipe learning, reuse, and alias phrases.
2. If none matches and the text looks recipe-related, optionally ask the AI
   recipe-command parser.
3. If it is not handled as a recipe, try the AI shopping parser when configured.
4. If the AI recognizes an action but requests confirmation, send a plain-text
   clarification and stop.
5. Check the deterministic parse. A repeated action supplies the complete item
   list, even if the AI suggested a different action. Mixed, negated, alternative
   or speculative commands require clarification. So does a conflict between
   one explicit action and a confident AI result, including substitutions
   between named products and reply or undo references. A choice or speculative
   phrase without a verb stays silent in text and prompts for clarification in
   voice. These checks stop processing before undo, list changes, voice buttons
   or a successful action event.
6. For an explicit remove or bought command with multiple names, pass all
   locally parsed names to the service for matching before any change.
   Otherwise use the recognized AI action, falling back to the deterministic
   parse on AI failure or an AI `unknown` result.
7. Resolve undo or pronoun-based reply context.
8. Apply add, remove, bought, or show-list behavior. Ordinary unknown text
   without a matching reply-context action stays silent.

The deterministic shopping parser recognizes selected Russian and English
prefixes, bought suffixes, and show-list phrases. It splits item lists on commas
and on `и` or `and`, normalizes whitespace and `ё`, and filters known politeness
or filler fragments. Single and repeated verbs use the same punctuation and
whitespace boundaries so `удали: хлеб` retains the named product.

## Voice

Voice processing is entered by a direct voice message or by replying to a voice
message with a bot mention, `/reanalyze`, or the unadvertised `/voice` alias.
Telegram may supply the reply target through either `reply_to_message` or
`external_reply`; the code supports both.

```mermaid
flowchart TD
    V[Voice processing request] --> Auth{Allowed?}
    Auth -- no --> Ignore[Ignore or show authorization hint]
    Auth -- yes --> Limits{Duration and Telegram file size within limits?}
    Limits -- no --> Reject[Reject and record reason]
    Limits -- yes --> Key{OpenAI transcriber configured?}
    Key -- no --> RejectKey[Explain missing API key]
    Key -- yes --> Download[Download OGG to temporary directory]
    Download --> Convert[ffmpeg converts to WebM, 30 second timeout]
    Convert --> Transcribe[OpenAI transcription]
    Transcribe --> TextLimit{Transcript within character limit?}
    TextLimit -- no --> Reject
    TextLimit -- yes --> Recipe[Try recipe command]
    Recipe --> Parse[Parse shopping command]
    Parse --> Check{Clarification required?}
    Check -- yes --> Ask[Ask for clarification without buttons]
    Check -- no --> Reply{Undo or pronoun reference?}
    Reply -- yes --> Context[Handle reply context]
    Reply -- no --> Bare{Bare item list?}
    Bare -- yes --> Confirm[Persist Buy / Bought / Cancel confirmation]
    Bare -- no --> Apply[Apply parsed action]
```

The configured pre-transcription checks are duration and Telegram-reported file
size. Transcript length is checked after the paid transcription request. The
temporary audio files are removed on scope exit.

The same clarification check applies if the first parse is unknown and the
bot retries with a default add action to identify candidate items.

A transcript such as `яйца и масло` has plausible items but no safe action. The
bot stores a pending confirmation and offers `Buy`, `Bought`, and `Cancel`.
Only the original requester may resolve it, and the storage update from
`pending` makes a successful resolution single-use. For `Bought`, the bot
checks all names before claiming the confirmation. An unresolved name triggers
an alert and leaves the buttons available. Only the callback that successfully
claims the confirmation may mark the resolved IDs bought.

Voice commands can use the reply target of the original voice note. This keeps
`это куплено` or an undo request attached to the bot message that the user
actually replied to, even when a later text message asks the bot to reanalyze
the voice.

## Reply Context

Responses for added, removed, bought, list, and shop results may carry tracked
shopping-item IDs. Context commands use those IDs rather than reparsing the
display text.

- Only a reply target from the same chat can identify a tracked message.
  An external reply alone or a message from another chat cannot supply item
  IDs or trigger a lookup of the latest addition.
- The deterministic parser matches undo phrases against the whole request.
  It asks for clarification on named negations such as `хлеб не надо` and on
  combinations of undo, list and item commands. This check runs before reply
  lookup even if the AI suggested removing the latest addition.
- An undo reply requires a tracked `added` result on the exact message.
  Replying to an untracked message leaves the list unchanged.
- Each delivered page tracks only its displayed items. An undo without a
  reply affects the last tracked `added` page. Replying to a different page
  undoes the items on that page as a batch.
- `this` or `это` may remove or mark bought a tracked single item.
- A non-`added` message with multiple tracked items is ambiguous, so the user
  must name the item.
- Missing or empty tracking data produces an explanatory response instead of a
  name-based guess.

Tracked context is chat-scoped but not user-scoped. Any permitted member of an
authorized group can act on a tracked bot response in that group.

## List Rendering And Shopping Mode

`/list` and `/shop` first call `list_active_deduplicated`. That call can:

1. derive or fetch identities for rows missing a canonical key, plus unstable
   keys when an AI normalizer is configured;
2. persist those identities;
3. choose one row for each canonical key; and
4. soft-remove the other active rows.

Consequently these two apparent reads can mutate the database. If equivalent
rows differ in detail, the duplicate scorer prefers structured quantity/unit
data, then names containing a number or comma, then the longer name.

After deduplication, category lookup uses the global cache. Uncached items are
sent to the optional categorizer; failures leave cached categories intact and
render the rest without requiring the AI result.

`telegram/pages.py` groups items before pagination, preserving first-seen
category order and item order within each group. A group spanning pages gets
a heading on each page. When only some categories are known, the remaining
items stay under `Другое` even on a checklist page of their own. Each
`/list` page contains complete escaped HTML. A `/shop` page has at most
100 buttons. If an item cannot fit on a fresh page, the display text ends
with an ellipsis and the stored item remains intact.

`/shop` persists a snapshot of item IDs, rendered text, category, and checked
state for the Telegram message. Tapping `Got` first checks that the item
belongs to the snapshot for that chat and message, then performs two updates:

- transition the shopping item from active to bought when still possible;
- mark the item checked in that particular shop-session snapshot.

The same Telegram message is then edited with a checkmark and a keyboard that
omits checked items. Old shop sessions are retained and are not automatically
reconciled with later list edits.

## Confirmations And Callback Safety

Keyboards and handlers share aiogram `CallbackData` classes in
`telegram/callbacks.py`. Item and confirmation IDs must be positive ASCII
decimal integers without leading zeroes and fit in a signed 64-bit integer.
Malformed buttons receive an alert. Chat actions require an accessible
message and no inline message ID.

Two flows use the `pending_confirmations` table:

- ambiguous bare voice items require a nonempty JSON list of nonblank strings;
- recipe overwrite requests store a typed JSON object with extracted recipe
  data and an expected target digest.

Both verify the callback chat, current status, and requester before applying an
action. Recipe overwrite additionally validates every payload field, atomically
claims the confirmation, and checks that the recipe still has the expected ID,
normalized name, and content digest. The owner-only clear-list confirmation is
lighter-weight and exists only in Telegram callback data; it does not create a
pending-confirmation row.

There is no time-based expiry or cleanup job for confirmations. A resolved row
becomes inactive through its status, while an unresolved row remains pending.

## Telegram Delivery

Handlers use `telegram/delivery.py` for outbound messages, edits, reactions,
inline answers and callback acknowledgements. Messages are limited to 4096
characters. Plain replies split at line boundaries where possible, with
confirmation buttons on the final page. Long edits update the first page
and send the remaining pages in the same chat and topic. Delivery stops
after a failed page. Already delivered pages keep their reply context.

A short Telegram flood wait
(up to two seconds) permits one retry of that API call. Only edits and
reactions can retry a network error because a timed-out send may already
have delivered a message. Each call gets at most two attempts. A forbidden
response ends the call. Retries never re-enter the handler or repeat a
database mutation.

Callbacks attempt an acknowledgement of at most 200 characters before the
edit. A failed acknowledgement does not prevent the edit. Telegram's
unchanged-message response counts as success. If an ordinary message is
missing or cannot be edited, the bot attempts a new message in the same chat
and topic. Reply context uses the delivered ID. A replacement checklist gets
a snapshot including checked items. Inline edits have no chat fallback.

## Failure And Fallback Rules

- AI shopping-parse failure is logged and falls back to the deterministic
  parser.
- AI category failure produces a usable list with only cached or no categories.
- AI identity failure falls back to a local identity, allowing shopping and
  recipe persistence to continue.
- Voice has no fallback for missing OpenAI transcription or `ffmpeg`.
- Recipe learning has no fallback for missing OpenAI extraction, an unreadable
  URL, invalid model output, or an empty extracted ingredient list.
- Telegram output errors are logged by method and error class. They do not
  undo a committed action or turn it into a voice processing failure.
- Event rows are written only on selected paths. Consult both journald/process
  logs and `events`; neither by itself is a complete request ledger.
