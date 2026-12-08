# Deliver Replies from Accessibility Text First and Copy Conditionally

Unconditionally clicking Gemini Desktop's `copy-button` on every completed **Bridge Turn** mutates the user's global `NSPasteboard` even for plain-text replies, risking collisions with interactive copy/paste work on the Mac. We now deliver replies directly from Accessibility text whenever possible, reserving `copy-button` clipboard readback for cases where AX content is empty/unreadable or carries rich-formatting signals (code widgets, tables, links, or inline attachment markers `\u{FFFC}` / `\u{2060}`).

## Considered Options

- **Always press `copy-button`**: Produces exact HTML-to-Markdown formatting for every turn, but disturbs `NSPasteboard` on every background completion.
- **Never press `copy-button`**: Eliminates clipboard usage completely, but drops code block languages, table structure, and link URLs when AX flattens text.
- **AX-first with conditional clipboard readback (chosen)**: Zero clipboard impact and faster readback for ordinary prose turns while retaining full Markdown fidelity for rich or truncated replies.
