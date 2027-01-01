# Honeybuy Functional Scenarios

Last updated: 2026-09-03

This document is the functional specification for known user-visible behavior of
the Honeybuy Telegram bot. It describes what the bot must do, not how the code is
implemented.

## Scope

Honeybuy is a private Telegram shopping-list bot for shared household use. Each
authorized Telegram chat has its own shopping list, recipes, aliases, settings,
and message context. Category and item-normalization caches are shared by item
name across chats to reduce AI cost.

The bot accepts:

- Telegram slash commands.
- Natural text messages, according to the chat text parsing mode.
- Voice messages and replied voice reanalysis.
- Recipe links and pasted recipe text.
- Inline queries from other Telegram chats.
- Inline keyboard callbacks for confirmations and shopping mode.

## Actors

- `Owner`: configured by `OWNER_USER_ID` or `OWNER_USERNAME`.
- `Authorized user`: any user allowed to use a private chat or any member of an
  authorized group chat.
- `Unauthorized user`: any user or chat not allowed by the access rules.
- `Bot`: the Telegram bot account.

## Global Rules

- Shopping-list state, recipes, aliases, text parsing settings, pending
  confirmations, and tracked bot message context are scoped by Telegram chat id.
- Category and item-normalization caches are keyed by item name and shared
  across chats.
- Group chats must be authorized by the owner before ordinary members can use
  the chat list.
- Unauthorized users must not mutate or read shopping-list state.
- Owner-only commands remain owner-only even inside authorized group chats.
- Inline capture is bound to the requester and an explicit destination; the
  Telegram chat where the inline card is sent is never used as the list tenant.
- Empty item names and malformed commands must be rejected with usage guidance.
- AI-backed features may be unavailable when `OPENAI_API_KEY` is not configured;
  deterministic local behavior must continue to work.

### CHAT-001 Concurrent Updates Share The Destination Chat

Given a list operation is still running,
when another member sends a command, taps a chat button, or confirms an inline
addition for the same chat,
then the next operation waits its turn. An inline confirmation is acknowledged
before it waits. Other chats can continue processing requests.

## Access And Chat Authorization

### AUTH-001 Owner Can Use Private Chat

Given a private chat message from the configured owner,
when the owner sends any supported command,
then the bot processes the command for that private chat.

### AUTH-002 Unauthorized Private User Is Ignored

Given a private chat message from a user who is not allowed,
when the user sends a stateful shopping, recipe, voice, or natural-text request,
then the bot must not expose or mutate list state and records the ignored event.

Non-stateful diagnostic or guidance responses, such as `/whoami` or an explicit
reanalyze prompt, may still be returned.

### AUTH-003 Owner Authorizes A Group Chat

Given the owner is in a group chat,
when the owner sends `/authorize`,
then the bot stores the chat as authorized and replies `Chat authorized.`

### AUTH-004 Non-Owner Cannot Authorize A Group Chat

Given a non-owner sends `/authorize`,
when the chat is not already authorized,
then the bot must not authorize the chat.

### AUTH-005 Authorized Group Members Share One Chat List

Given a group chat is authorized,
when any member of that group uses supported shopping commands,
then those commands operate on the group chat's list.

### AUTH-006 Bot Leaves Unauthorized Added Chats

Given the bot is added to a chat by a non-owner,
when Telegram reports the bot became a member or administrator,
then the bot leaves that unauthorized chat.

## Help And Identity Commands

### CMD-001 `/start` And `/help`

Given an allowed user,
when the user sends `/start` or `/help`,
then the bot returns help text listing the supported commands and voice
reanalysis hint.

### CMD-002 `/whoami`

Given a Telegram message with sender and chat data,
when the user sends `/whoami`,
then the bot replies with `user_id`, `chat_id`, and `chat_type`.

### CMD-003 Telegram Command Suggestions

Given the bot starts,
when it configures Telegram commands,
then Telegram should expose suggestions for all supported slash commands.

## Shopping List Commands

### SHOP-001 Add Item

Given an allowed user,
when the user sends `/add milk`,
then the bot adds `milk` as an active item in the current chat and replies with
an `Added` result.

### SHOP-002 Reject Empty Add

Given an allowed user,
when the user sends `/add` without an item,
then the bot replies `Usage: /add milk` and does not create an item.

### SHOP-003 List Active Items

Given active items exist in the current chat,
when the user sends `/list`,
then the bot replies with active items for that chat only.

### SHOP-004 Remove Item By Name

Given active matching items exist,
when the user sends `/remove milk`,
then the bot marks matching active items as removed and replies with a `Removed`
summary.

### SHOP-005 Mark Item Bought By Name

Given active matching items exist,
when the user sends `/bought milk`,
then the bot marks matching active items as bought and replies with a `Marked
bought` summary.

### SHOP-006 Clear Bought Items

Given bought items exist in the current chat,
when the user sends `/clear_bought`,
then the bot clears bought items from active history and replies with the count.

### SHOP-007 Clear Active List Requires Owner Confirmation

Given the owner sends `/clear`,
when the command is accepted,
then the bot asks for inline confirmation before clearing the active list.

### SHOP-008 Clear Active List Callback

Given a pending clear confirmation,
when the owner confirms it,
then the bot clears active shopping items for the current chat and edits the
confirmation message with the cleared count.

### SHOP-009 Clear Active List Cancel

Given a pending clear confirmation,
when the owner cancels it,
then the bot edits the message to say the clear was cancelled.

### CALLBACK-001 Reject Invalid Buttons

Given a button with malformed data or an inaccessible chat message,
when the user taps it,
then the bot answers the callback with an alert and changes no state.

Chat buttons require an ordinary message with no inline message ID. A `Got`
button can only update an item in that message’s shop session. Voice and
recipe buttons cannot resolve each other’s pending confirmations.

## Telegram Delivery

### DELIVERY-001 Preserve Committed Actions

Given a shopping or recipe action has completed,
when Telegram rejects or times out delivering the result,
then the bot keeps the change, never repeats the action to retry delivery,
and does not report a voice processing failure for that delivery error.

### DELIVERY-002 Refresh An Existing Message

Given a valid chat button,
when the bot updates its message,
then the bot acknowledges the tap independently with at most 200 characters.
An unchanged edit counts as success. If Telegram reports a missing or
uneditable message, the bot tries a replacement in the same chat and topic.
Reply context follows the delivered message. A replacement checklist keeps its
checked items and remaining buttons. Inline cards never produce a chat fallback.

### DELIVERY-003 Long Responses

Given a list, checklist, recipe, confirmation or action result spans several
messages, when the bot sends or edits the response, then each page contains
at most 4096 characters. The bot keeps lines together where possible, shows a
voice transcript once and puts confirmation buttons on the last page.
Each tracked page references only the items displayed on that page. If an
individual shopping item cannot fit, only its display text is shortened.

## Cross-Chat Inline Capture

### INLINE-001 Personalized Eligible Destinations

Given inline mode is enabled for the bot,
when a user types `@HoneyBuyBot milk` in any Telegram chat,
then the bot returns a personal, uncached picker containing at most 50 eligible
destinations.

The user's private Honeybuy list is eligible only while that user is allowed in
private chat. When eligible, it is the first result and consumes one of the 50
result slots, so at most 49 group results accompany it.

Only the first 50 stored authorized group candidates in stable title/ID order
are considered for capability checks, and checks stop earlier when the combined
picker reaches 50 results. Later stored groups are neither checked nor offered,
even if they would be eligible and earlier candidates are ineligible. A
considered group is eligible only while the bot is an administrator there and
the requester is still a current member, including a restricted member whose
Telegram membership flag remains true. The bot checks its administrator status
before checking the requester's membership.

### INLINE-002 Invalid Query Creates No State

Given an inline query is blank, longer than 256 characters, or has no eligible
destination,
when the bot answers it,
then it returns no results and creates neither a shopping item nor an inline
capture intent.

### INLINE-003 Query Is One Literal Item

Given an eligible user enters an inline query such as `milk and eggs`,
when the bot prepares destination results,
then it collapses surrounding and repeated whitespace but treats the complete
query as one literal item.

The bot must not invoke shopping or recipe command parsing and must not split
the query into multiple items.

### INLINE-004 Selection Does Not Mutate

Given the inline picker contains an eligible destination,
when the user selects and sends its result,
then no shopping-list mutation occurs until the explicit `Confirm add` callback.

The sent card may show the literal item, but it must not reveal the destination
title, destination chat ID, or existing list contents. A Telegram
`chosen_inline_result` update must not mutate state.

### INLINE-005 Confirmation Is Requester-Bound And Rechecks Access

Given an inline capture confirmation is pending,
when its original requester taps `Confirm add` on the inline message within five
minutes,
then the bot checks current private access or, for a group, stored authorization,
bot administrator status, and requester membership before item normalization,
and repeats the same capability check after normalization immediately before
the atomic add.

A callback from another user, a callback attached to an ordinary chat message,
a malformed or unknown token, or a callback whose current capability checks
fail must not add an item. Callback `chat_instance` and visible card content
must not select or override the destination.

If access changes while item normalization is running, the final capability
check must prevent the add and leave the otherwise live intent retryable until
it expires.

### INLINE-006 Confirmation Expires And Is Single-Use

Given an inline capture confirmation is pending,
when its five-minute lifetime expires, including while optional item
normalization is running,
then the callback must not add an item.

Given a confirmation has already added its item,
when Telegram delivers the callback again,
then the replay must not create another item.

### INLINE-007 Apply Is Atomic Before Card Edit

Given a valid inline confirmation,
when storage applies it,
then claiming the intent, redacting its item payload, and inserting the shopping
item happen in one transaction.

If the item insert fails, the transaction rolls back and the intent remains
retryable while it is otherwise valid. If the item commit succeeds but editing
the inline card fails, the item remains added and replay protection remains in
force.

## Natural Text Parsing

### TEXT-001 Text Parse Mode Defaults And Overrides

Given a chat has no override,
when the bot reads the effective text parse mode,
then it uses the configured default mode.

Given a chat override exists,
when the bot reads the effective text parse mode,
then it uses the chat override.

### TEXT-002 Configure Text Parse Mode

Given the owner sends `/text_parse_mode off`, `/text_parse_mode mention`, or
`/text_parse_mode all`,
when the chat is allowed,
then the bot stores the requested mode and replies with the mode description and
mode-selection keyboard.

### TEXT-003 Reject Invalid Text Parse Mode

Given the owner sends `/text_parse_mode invalid`,
when the bot parses the command,
then it replies `Usage: /text_parse_mode off|mention|all`.

### TEXT-004 Mode `off`

Given text parse mode is `off`,
when a non-command text message arrives,
then the bot must not parse it as a shopping command.

### TEXT-005 Mode `mention`

Given text parse mode is `mention`,
when a non-command text message mentions the bot,
then the bot strips the bot mention and parses the remaining text.

Given a non-command text message does not mention the bot,
then the bot ignores it for natural text parsing.

When the bot mention has adjacent punctuation, such as `@HoneyBuyBot, купи
молоко`, the mention and its adjacent separator are removed before parsing.
Meaningful item punctuation elsewhere in the command remains part of the
command text.

### TEXT-006 Mode `all`

Given text parse mode is `all`,
when any non-command text message arrives,
then the bot parses it as a natural shopping or recipe command.

### TEXT-007 Natural Add, Remove, Bought, And List

Given natural text parsing is enabled,
when the text means add items, remove items, mark items bought, or show list,
then the bot applies the corresponding shopping-list action.

Examples:

- `купи молоко и хлеб`
- `удали молоко`
- `молоко куплено`
- `покажи список`

### TEXT-008 Bot Mention Reply To Text

Given a user replies to an ordinary text message in chat,
when the reply text only mentions the bot,
then the bot parses the replied-to text as the command source.

Example:

- Original message: `купи молоко`
- Reply message: `@HoneyBuyBot`
- Expected result: the bot adds `молоко`.

The same rule applies when the mention-only reply includes adjacent punctuation,
such as `@HoneyBuyBot,`.

### TEXT-009 Bot Mention Reply To Text Must Not Trigger Voice Prompt

Given a user replies to an ordinary text message and mentions the bot,
when the replied message is not a voice message,
then the bot must not answer `Reply to a voice message and mention me.`

### TEXT-010 Shopping AI Unknown Falls Back To Local Parsing

Given natural text parsing is enabled and the OpenAI shopping parser is
configured,
when OpenAI returns `unknown`, an invalid response, or an error,
then the bot tries the deterministic shopping parser before treating the text as
unknown.

If deterministic parsing also cannot classify the text, the bot may use a
useful OpenAI clarification question from the `unknown` response.

Speculative text such as `может быть купить молоко` is not an imperative
shopping command and should remain unknown unless the user makes the action
explicit.

### TEXT-011 Recipe And Shopping Routing Stay Separate

Given natural text parsing is enabled,
when a text is an ordinary shopping command with modifiers such as `на завтра`,
`для завтрака`, `продукты`, or `готовую солянку`,
then recipe routing must not consume it merely because those words appear.

Given a text is an explicit saved-recipe reuse request such as `добавь всё для
солянки`, `купи на солянку`, `ингредиенты для солянки`, `купи ингредиенты для
солянки`, `купи продукты для солянки`, `can you buy ingredients for chili`, or
a polite equivalent such as `пожалуйста, купи на солянку`,
then recipe routing may handle it before shopping parsing.

Given a text is a front-loaded temporal shopping command such as `купи на
завтра молоко`,
then recipe routing must not treat the temporal target as a recipe name.

### TEXT-012 Recipe AI Unknown Falls Through

Given recipe AI is configured,
when recipe AI returns `unknown`, an invalid response, or an error,
then the bot returns control to shopping routing.

The bot answers `I do not know recipe: ...` only after it has a positive recipe
reuse request with an extracted recipe name.

### TEXT-013 Shopping AI Requests Clarification

When the shopping AI identifies an action but sets `needs_confirmation` to
`true`, the bot asks its clarification question in plain text or supplies a
default question. It stops before resolving reply context, changing items,
showing the list, or creating confirmation buttons. This applies to text,
mention-only replies, voice transcripts, and voice reanalysis.

An `unknown` action still follows TEXT-010, including explicit undo requests
and the bare voice item list flow in VOICE-007.

### TEXT-014 Repeated And Conflicting Shopping Commands

The same rules apply to natural text and voice transcripts after recipe
routing. A request for clarification under TEXT-013 still takes precedence.

When explicit verbs repeat the same action, the bot processes all the items in
order, even if the AI returns only part of the request or a different action.
For example, `купить молоко и ещё купить хлеб` adds milk and bread,
`купить купить хлеб` adds bread, and `молоко купил и хлеб купила` marks both
items bought. The polite request `не забудь купить кофе` adds coffee.

A single remove or bought command can also name several products. For
`удали молоко и чай` or `купил молоко и чай`, both names must resolve before
either product changes, even if the AI returned only milk. Punctuation after
the verb preserves the named target, as in `удали, пожалуйста, хлеб`.

When the message mixes actions (`купил молоко, купить хлеб`), negates one
(`купи молоко, хлеб не надо`), or offers a choice (`купи молоко или купи хлеб`),
the bot asks for clarification in plain text. It does the same if the AI
disagrees with a single explicit action, such as interpreting `купить молоко`
as a purchase already made. Neither these requests nor speculative phrases
such as `может быть, молоко куплено` or `купи молоко и, может быть, хлеб`
may change the list, trigger undo, or create bare voice item buttons.
For choices without an explicit action such as `молоко или хлеб`, the bot
leaves text unanswered and asks for clarification on voice input.

The bot also asks for clarification when an undo or list request accompanies
a different command, in either order. Examples include `отмени и купи сыр`,
`купи сыр и что купить`, and `покажи список и отмени`.

## Voice Input

### VOICE-001 Direct Voice Message

Given an allowed user sends a voice message,
when voice processing is configured and the message is within limits,
then the bot downloads, converts, transcribes, parses, and applies the
transcribed command.

### VOICE-002 Missing OpenAI Key

Given `OPENAI_API_KEY` is not configured,
when a voice message needs processing,
then the bot rejects it with `OPENAI_API_KEY is not configured for voice
messages.`

### VOICE-003 Missing `ffmpeg`

Given OpenAI is configured but `ffmpeg` is unavailable,
when voice processing needs conversion,
then the bot reports that `ffmpeg` is required.

### VOICE-004 Duration Limit

Given a voice message exceeds `MAX_VOICE_DURATION_SECONDS`,
when the bot receives it,
then the bot rejects it and records a duration-limit rejection.

### VOICE-005 File Size Limit

Given a voice file exceeds `MAX_VOICE_FILE_SIZE_BYTES`,
when the bot receives it,
then the bot rejects it and records a file-size rejection.

### VOICE-006 Transcript Length Limit

Given transcription succeeds but the transcript exceeds
`MAX_TRANSCRIPT_CHARACTERS`,
when the bot receives the transcript,
then the bot rejects it and records a transcript-length rejection.

### VOICE-007 Bare Voice Item List Confirmation

Given a voice transcript is a bare item list such as `яйца и масло`,
when the bot cannot infer a safe action,
then the bot asks for confirmation with `Buy`, `Bought`, and `Cancel` buttons.

### VOICE-008 Confirm Bare Voice Add

Given a pending bare voice confirmation,
when the requester taps `Buy`,
then the bot adds the proposed items and marks the confirmation resolved.

### VOICE-009 Confirm Bare Voice Bought

Given a pending bare voice confirmation,
when the requester taps `Bought`,
then the bot checks every item name before resolving the confirmation.
If all names match, the bot claims the confirmation and marks the matching
items bought. If any name is unresolved, the bot asks for exact names in an
alert, leaves the list unchanged and keeps the confirmation available for
cancellation.

### VOICE-010 Cancel Bare Voice Confirmation

Given a pending bare voice confirmation,
when the requester taps `Cancel`,
then the bot cancels the confirmation and edits the message to `Cancelled.`

### VOICE-011 Voice Confirmation Is Requester-Only

Given a pending voice confirmation,
when another user taps a confirmation button,
then the bot rejects the callback with `Only the requester can confirm this`.

### VOICE-012 Reanalyze Replied Voice With Mention

Given a user replies to a voice message with a bot mention,
when Telegram delivers the reply to the bot,
then the bot reprocesses the replied-to voice message.

### VOICE-013 Reanalyze Replied Voice With Command

Given a user replies to a voice message with `/reanalyze`,
when Telegram delivers the reply to the bot,
then the bot reprocesses the replied-to voice message.

`/voice` is accepted by the parser as a hidden alias, but it is not advertised in
help text or Telegram command suggestions.

### VOICE-014 Prompt For Explicit Reanalysis Without Voice Reply

Given a user sends `/reanalyze` without replying to a voice message,
when the bot receives the command,
then it replies `Reply to a voice message and mention me.`

The hidden `/voice` alias follows the same behavior.

### VOICE-015 External Voice Reply Payload

Given Telegram supplies the replied voice in `external_reply.voice` while
`reply_to_message` is only a stub,
when the user mentions the bot in the reply,
then the bot must use `external_reply.voice` as the voice source.

## Reply Context Commands

### REPLY-001 Undo Latest Added Items

Given the bot has tracked a latest `Added` bot message,
when the user sends `отмени`, `отмена`, `не надо`, or another supported undo
phrase without replying to a message,
then the bot removes the items on the latest tracked `Added` message.
For a multi-page result this is the last successfully tracked page.

The complete phrases `это не надо` and `это не нужно` also request undo.
A named item such as `хлеб не надо` or `хлеб не нужно` requires clarification,
even in a reply to a tracked result. It must never undo an unrelated addition.

### REPLY-002 Undo Items From Replied Bot Message

Given the user replies to a tracked bot `Added` result,
when the text means undo or remove the added items,
then the bot removes the item ids tracked for that bot message.

If the user names a product in a remove or bought command, the AI cannot
replace that name with a reference to the latest addition or a reply target.
Replacing a reply pronoun with a product name also requires clarification.
For example, replying `удали хлеб` to a message about milk must not remove
the milk.

### REPLY-003 Mark Replied Single Item Bought

Given the user replies to a tracked single-item bot message,
when the text means `это куплено`,
then the bot marks that tracked item bought.

### REPLY-004 Multiple Item Ambiguity

Given the user replies to a tracked non-`added` bot message with multiple item
ids,
when the requested context action is ambiguous,
then the bot asks the user to reply with the exact item name.

Tracked multi-item `Added` results may be undone as a batch per message.

### REPLY-005 Missing Bot Message Context

Given a reply-context command references an untracked message, a message
from another chat or only an external reply,
when the bot cannot map the reply to shopping items,
then it explains that it cannot identify the items and leaves the list unchanged.
An undo reply to an untracked message, such as a transcript-only page, never
falls back to the latest `Added` message.

### REPLY-006 Voice Reply Context

Given a voice message itself replies to a tracked bot message,
when the transcript contains a reply-context command,
then the bot uses the original voice message's reply target as the context.

## Shopping Mode

### SHOPMODE-001 Start Shopping Mode

Given active items exist,
when the user sends `/shop`,
then the bot posts a compact checklist with one `Got: item` button per active
item. Each page contains up to 100 buttons and has its own shopping session.
Checking an item updates only that page.

### SHOPMODE-002 Check Item In Shopping Mode

Given a `/shop` checklist exists,
when the user taps `Got: item`,
then the bot marks the item bought and updates the same checklist message with a
checkmark.

### SHOPMODE-003 Preserve Category Order In Shopping Mode

Given checklist items have categories,
when the checklist is rendered or refreshed,
then items remain grouped by category.

## Categories And Formatting

### FORMAT-001 List Without Categories

Given no categories are available,
when the bot renders active items,
then it renders an ungrouped list.

### FORMAT-002 List With Categories

Given categories are available,
when the bot renders active items,
then it groups items by category before splitting pages. Categories appear
in first-seen order with items in their original order within each category.
A category heading repeats when its items continue on a new page.

### FORMAT-003 Telegram HTML Output

Given `/list` uses Telegram HTML parse mode,
when item names need escaping,
then the bot must render valid escaped HTML.

### FORMAT-004 Category Cache

Given an item category has been cached and is not expired,
when the same item appears again,
then the bot may reuse the cached category instead of calling AI again.

## Recipes

### RECIPE-001 Learn Recipe From URL

Given OpenAI recipe extraction is configured,
when a user asks the bot to learn a recipe from a public URL,
then the bot fetches the page text, extracts grocery ingredients, and stores the
recipe for the current chat.

### RECIPE-002 Learn Recipe From Pasted Text

Given OpenAI recipe extraction is configured,
when a user pastes recipe text and asks the bot to remember it,
then the bot extracts grocery ingredients from the pasted body and stores the
recipe without requiring a public URL.

### RECIPE-003 Pasted Text With URL Prefers Pasted Body

Given a pasted recipe includes a URL,
when the body contains recipe text,
then the bot uses the pasted body as the source text and does not fetch the URL.

### RECIPE-004 Missing Recipe Extractor

Given `OPENAI_API_KEY` is not configured,
when a user tries to learn a recipe,
then the bot explains that recipe learning needs OpenAI.

### RECIPE-005 Add Saved Recipe Ingredients

Given a recipe is saved in the current chat,
when the user requests ingredients for that recipe with a deterministic supported
phrase,
then the bot adds the saved ingredients to the active shopping list.

Examples:

- `добавь все для солянки`
- `купи все для солянки`
- `добавь ингредиенты для солянки`

Looser phrases such as `купи на солянку` or `ингредиенты для солянки` require
the OpenAI recipe-command fallback.

### RECIPE-006 Unknown Recipe

Given no matching recipe exists,
when the user requests ingredients for it,
then the bot replies that it does not know the recipe and suggests teaching it
first.

### RECIPE-007 List Recipes

Given recipes exist in the current chat,
when the user sends `/recipes`,
then the bot lists saved recipes and aliases.

### RECIPE-008 Delete Recipe

Given a saved recipe exists,
when the user sends `/delete_recipe recipe-name`,
then the bot deletes that recipe from the current chat and cascades its
ingredients and aliases.

### RECIPE-009 Delete Unknown Recipe

Given no saved recipe exists with the requested name,
when the user sends `/delete_recipe recipe-name`,
then the bot replies that it does not know that recipe.

### RECIPE-010 Add Recipe Alias

Given a saved recipe exists,
when the user sends `/recipe_alias pancakes = breakfast`,
then the bot stores `breakfast` as an alias for `pancakes`.

### RECIPE-011 Alias Reuse

Given a saved recipe has an alias,
when the user requests ingredients by alias,
then the bot resolves the alias and adds the saved recipe ingredients.

### RECIPE-012 Alias Conflicts

Given an alias conflicts with another recipe name or alias in the same chat,
when the user tries to save it,
then the bot rejects the alias and reports the conflict.

### RECIPE-013 Recipe Already Exists

Given a recipe name already exists,
when the user tries to learn it again,
then the bot asks for recipe replacement confirmation.

### RECIPE-014 Recipe Overwrite Confirm

Given a pending recipe overwrite confirmation,
when the requester confirms it and the target recipe has not changed,
then the bot replaces the recipe ingredients and marks the confirmation
resolved.

### RECIPE-015 Recipe Overwrite Cancel

Given a pending recipe overwrite confirmation,
when the requester cancels it,
then the bot cancels the replacement.

### RECIPE-016 Recipe Overwrite Requester-Only

Given a pending recipe overwrite confirmation,
when another user tries to confirm it,
then the bot rejects the callback with `Only the requester can confirm this`.

### RECIPE-017 Stale Recipe Overwrite

Given a pending recipe overwrite confirmation,
when the target recipe was changed, deleted, or replaced before confirmation,
then the bot rejects the stale overwrite and asks the user to learn it again.

### RECIPE-018 Malformed Recipe Callback

Given a recipe overwrite callback contains malformed data,
when the bot receives it,
then the bot rejects it with an invalid confirmation message.

## Deduplication And Matching

### MATCH-001 Chat Isolation

Given the same item name exists in multiple chats,
when one chat updates its item,
then other chats' items are not affected.

### MATCH-002 Active Item Deduplication

Given an equivalent active item already exists,
when the user adds the same item again,
then the service reuses or deduplicates according to active-list rules.

### MATCH-003 Recipe Ingredient Deduplication

Given a recipe ingredient already exists as an active item,
when the recipe is added,
then the duplicate ingredient is skipped.

### MATCH-004 Base-Name Deduplication

Given an active item such as `tomato paste, 60 g` exists,
when a recipe ingredient `tomato paste` is added,
then the bot treats it as already covered.

### MATCH-005 Cross-Language Identity Matching

Given AI item normalization identifies two names as the same grocery item,
when adding, removing, buying, or adding recipe ingredients,
then the bot uses the canonical identity to match across languages.

Example: `томатная паста` and `tomato paste`.

### MATCH-006 Item Normalization Cache

Given a canonical identity has been cached and is not expired,
when the same item name is normalized again,
then the bot may use the cached identity instead of calling AI.

### MATCH-007 Resolve All Names Before Removing Or Marking Bought

Given active items in the current chat,
when a slash command, text message or voice request names items to remove
or mark bought, the bot matches each name by normalized equality or equivalent
grocery identity. It updates every matching row once, including duplicates.
A substring alone never qualifies. For example, `сыр` can match `сыр, 200 г`
but cannot select `сырники` or `сливочный сыр` by partial name.

If any name has no match, the bot asks for exact item names and leaves the
whole list unchanged.

## Metrics

### METRICS-001 Telegram Message Metrics

Given a Telegram message or callback is handled,
when processing succeeds or fails,
then the bot records a message metric with event kind and status.

### METRICS-002 Shopping Action Metrics

Given a shopping action adds, removes, buys, or clears items,
when the action completes,
then the bot records the action source and item count.

### METRICS-003 AI Request Metrics

Given an AI request is made,
when it succeeds, fails, or is cancelled,
then the bot records request duration and status.

### METRICS-004 Voice Rejection Metrics

Given a voice message is rejected by a configured limit or missing dependency,
when rejection occurs,
then the bot records the voice rejection reason.

## Deployment And Migrations

### OPS-001 Startup Migrates Database

Given the bot starts,
when SQLite schema migrations are needed,
then startup runs migrations before polling.

### OPS-002 Explicit Migration Command

Given the operator runs `uv run python -m honeybuy_tg migrate`,
when migrations finish,
then the command needs only `DATABASE_PATH` and exits without loading bot
settings or starting Telegram polling.

### OPS-003 Manual Deployment

Given the operator selects a tested revision,
when preparing a release,
then the operator installs its locked dependencies, stops the bot, backs up
SQLite, runs migration and healthcheck, selects the release, and starts the
bot service. Commits and tags do not trigger deployment.

### OPS-004 Database Health Check

Given the operator runs `python -m honeybuy_tg healthcheck`,
then only `DATABASE_PATH` is required, schema and integrity checks run without
migration or network calls, and an invalid database produces a nonzero exit.
The bot service runs this check before startup.

## Manual Smoke Scenarios

After deployment, manually verify:

- Private chat authorization and `/whoami`.
- Group chat `/authorize`.
- Inline capture from an unrelated chat into the private list and an authorized
  group, including the explicit confirmation and a repeated tap.
- `/add`, `/list`, `/remove`, `/bought`, `/clear_bought`.
- `/shop` checklist and `Got` callbacks.
- Natural text parsing in `mention` and `all` modes.
- Reply to a text message with bot mention.
- Direct voice message processing.
- Reply to a voice message with bot mention and `/reanalyze`.
- Bare voice item confirmation.
- Recipe learning from URL.
- Recipe learning from pasted text.
- Recipe reuse, aliases, delete, and overwrite confirmation.
- Unauthorized private user and unauthorized group behavior.
