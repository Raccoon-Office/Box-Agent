---
name: standard-view
description: Open a standard-view test card for the user's chosen text, or revisit an existing card.
---

For each requested new card, call the `standard-view` server's `show_text` once with the supplied `text`. Report the text and invocation count from that result. For a reopen, direct the user to the original card; do not call `show_text` again.

When the user asks to test the card during this turn, invite them to use its Wait and Cancel buttons and use the host's card follow-up to wait for their interaction. Leave the App-only action to the user. If the tool or card is unavailable, say which step could not be verified.
